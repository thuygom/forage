import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from uuid import uuid4

from core import postgres_cache as cache, resource_cache
from core import payload_projection as projection
from core.connectors import serper
from core.workspace_usage import usage_context, UsageContextThreadPoolExecutor
from scripts.migrate_websearch_caches_postgres import migrate


class CacheRoutingTests(unittest.TestCase):
    def test_scoped_news_keeps_exact_payload_without_company_lookup_projection_or_history(self):
        payload = {'scope': 'academic_research', 'person': {'이름': '김민준', '부서': '양자연구실'},
                   'company_identity': {'회사명': '서울대학교'},
                   'items': [{'article_url': 'https://news.example/research', 'title': '양자연구실 연구'}],
                   'search_metadata': {'quality': {'analysis_version': 'test'}}}
        conn = MagicMock()
        conn.execute.return_value.rowcount = 1
        with patch.object(projection, 'project_payload') as project, patch('core.company_news_history.store') as history:
            cache.put(conn, 'news', 'result', 'scoped', payload, 1000, 2000)
        self.assertEqual(cache.load_document(conn.execute.call_args_list[0].args[1][2], None), payload)
        self.assertIsNone(conn.execute.call_args_list[1].args[1][0])
        project.assert_not_called()
        history.assert_not_called()

    def test_api_route_overrides_shared_provider_intent_and_survives_workers(self):
        for purpose in ("news", "publication", "award", "social", "profile", "company-homepage"):
            with usage_context(route_path="/v1/complete/" + purpose):
                with UsageContextThreadPoolExecutor(max_workers=1) as pool:
                    self.assertEqual(purpose.replace("-", "_"), pool.submit(cache.category, intent="linkedin_profile_finder").result())
        self.assertEqual("award", cache.category(intent="person_evidence:awards:web"))
        self.assertEqual("publication", cache.category(intent="person_evidence:books:web"))

    def test_projection_rules_preserve_nested_types_and_identifier_boundaries(self):
        values = dict(projection.fields({"authors": [{"name": "가"}, {"name": "나"}], "nested": {"score": 1}}))
        self.assertEqual(["가", "나"], values[("authors", "name")])
        self.assertEqual(1, values[("nested", "score")])
        self.assertNotEqual(projection.column_name(("a__b",)), projection.column_name(("a", "b")))
        self.assertLessEqual(len(projection.column_name(("한글" * 100,)).encode()), 63)


@unittest.skipUnless(os.getenv("TEST_NEWS_DATABASE_URL_FILE"), "explicit PostgreSQL test configuration")
class ApiCacheDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.dsn = Path(os.environ["TEST_NEWS_DATABASE_URL_FILE"]).read_text().strip()
        self.key = "feature-test-" + uuid4().hex
        self.keys = [self.key]
        self.links = []
        patcher = patch.object(cache, "database_url", return_value=self.dsn)
        patcher.start(); self.addCleanup(patcher.stop)

    def tearDown(self):
        import psycopg
        from psycopg import sql
        with psycopg.connect(self.dsn) as conn:
            for api in cache.CACHE_TABLES:
                conn.execute(sql.SQL("DELETE FROM {} WHERE cache_key=ANY(%s)").format(cache._table(api)), (self.keys,))
                conn.execute(sql.SQL("DELETE FROM {} WHERE link=ANY(%s)").format(sql.Identifier("websearchagent", api + "_items")), (self.links,))

    def test_link_dedup_keeps_original_payload_columns_and_only_updates_timestamp(self):
        import psycopg
        link = "https://example.com/" + self.key
        self.links.append(link)
        first = {"url": link + "?utm_source=first", "title": "original", "metric": {"score": 7}}
        with psycopg.connect(self.dsn) as conn:
            projection.project_payload(conn, "news", {"items": [first]})
            stored = conn.execute("SELECT payload_toon,payload_json,created_at,updated_at FROM websearchagent.news_items WHERE link=%s", (link,)).fetchone()
            projection.project_payload(conn, "news", {"items": [{"url": link, "title": "changed", "new_field": True}]})
            updated = conn.execute("SELECT payload_toon,payload_json,created_at,updated_at FROM websearchagent.news_items WHERE link=%s", (link,)).fetchone()
            self.assertEqual(first, cache.load_document(updated[0],updated[1]))
            self.assertIsNone(updated[1])
            self.assertEqual(stored[2], updated[2])
            self.assertGreater(updated[3], stored[3])
            self.assertEqual(1, conn.execute("SELECT count(*) FROM websearchagent.news_items WHERE link=%s", (link,)).fetchone()[0])
            column = conn.execute("SELECT column_name FROM websearchagent.payload_fields WHERE api='news' AND field_path=ARRAY['metric','score']").fetchone()[0]
            from psycopg import sql
            from core.storage import load_value
            self.assertEqual(7, load_value(conn.execute(sql.SQL("SELECT {} FROM websearchagent.news_items WHERE link=%s").format(sql.Identifier(column)), (link,)).fetchone()[0]))
            conn.rollback()  # This check must not leave synthetic dataset columns behind.

    def test_api_tables_isolate_identical_keys_and_legacy_promotion_preserves_clocks(self):
        import psycopg
        with psycopg.connect(self.dsn) as conn:
            cache.put(conn, "publication", "serper", self.key, {"kind": "book"}, 1000, 73000)
            cache.put(conn, "award", "serper", self.key, {"kind": "award"}, 1000, 73000)
        self.assertEqual("book", cache.read(self.dsn, "publication", "serper", self.key)[0]["kind"])
        self.assertEqual("award", cache.read(self.dsn, "award", "serper", self.key)[0]["kind"])
        self.assertIsNone(cache.read(self.dsn, "social", "serper", self.key))
        with psycopg.connect(self.dsn) as conn:
            cache.put(conn, "legacy", "serper", self.key, {"kind": "unknown"}, 1000, 73000)
        self.assertEqual(({"kind": "unknown"}, 1000, 73000), cache.read(self.dsn, "social", "serper", self.key))
        with patch.object(serper, "_cache_now", return_value=73000):
            self.assertFalse(serper._cache_read(self.key, ttl_seconds=72000, api="social")[2])
        with psycopg.connect(self.dsn) as conn:
            cache.put(conn, "profile", "resource", self.key, {"generation": 2}, 2000, 90000)
            copied = cache.put(conn, "profile", "resource", self.key, {"generation": 1}, None, 100000, preserve_newer=True)
            self.assertEqual(0, copied)
        self.assertEqual({"generation": 2}, cache.read(self.dsn, "profile", "resource", self.key)[0])

    def test_resource_array_roundtrip_and_no_sqlite_fallback(self):
        request = {"marker": self.key}
        namespace = "test-profile"
        self.keys.append(hashlib.sha256(json.dumps([namespace, request], sort_keys=True, ensure_ascii=False).encode()).hexdigest())
        calls = []
        def compute():
            calls.append(1)
            return [{"value": "original"}]
        kwargs = dict(ttl_seconds=3600, encode=lambda v: v, decode=lambda v: v, cacheable=bool)
        with usage_context(route_path="/v1/complete/profile"), patch.object(resource_cache.sqlite3, "connect") as sqlite, \
                patch.object(resource_cache, "record_api_usage"):
            first, hit = resource_cache.cached_resource(namespace, request, compute, **kwargs)
            first[0]["value"] = "changed"
            second, cached = resource_cache.cached_resource(namespace, request, compute, **kwargs)
            self.assertFalse(hit); self.assertTrue(cached)
            self.assertEqual([{"value": "original"}], second)
            self.assertEqual([1], calls)
            sqlite.assert_not_called()

    def test_database_failure_keeps_service_running_without_sqlite_or_secret_logging(self):
        with patch.object(cache, "read", side_effect=RuntimeError("private DSN")), \
                patch.object(cache, "write", side_effect=RuntimeError("private DSN")), \
                patch.object(sqlite3, "connect") as sqlite, self.assertLogs(level="WARNING") as logs:
            self.assertIsNone(serper._cache_read(self.key, ttl_seconds=72000))
            result, hit = resource_cache.cached_resource("test", {"marker": self.key}, lambda: [1],
                ttl_seconds=60, encode=lambda v: v, decode=lambda v: v, cacheable=bool)
        self.assertEqual(([1], False), (result, hit))
        sqlite.assert_not_called()
        self.assertNotIn("private DSN", str(logs.output))

    def test_full_migration_keeps_expired_and_unclassified_data_and_verifies_json(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with sqlite3.connect(root / "complete_news.sqlite3") as db:
                db.execute("CREATE TABLE responses(cache_key TEXT,stored_at REAL,payload_json TEXT)")
                db.execute("INSERT INTO responses VALUES (?,?,?)", (self.key, 1000, '{"kind":"expired"}'))
            with sqlite3.connect(root / "resources.sqlite3") as db:
                db.execute("CREATE TABLE resources(key TEXT,expires REAL,payload TEXT)")
                db.execute("INSERT INTO resources VALUES (?,?,?)", (self.key, 2000, '[{"source":"apify_linkedin_profile_search"}]'))
            with sqlite3.connect(root / "serper.sqlite3") as db:
                db.execute("CREATE TABLE responses(cache_key TEXT,stored_at REAL,payload_json TEXT)")
                db.execute("INSERT INTO responses VALUES (?,?,?)", (self.key, 1000, '{"organic":[]}'))
            first = migrate(root, root / "audits", self.dsn)
            self.assertEqual(3, first["source_rows"])
            self.assertEqual(3, first["verified_source_rows"])
            self.assertEqual(4, first["copied"])
            self.assertEqual(0, migrate(root, root / "audits", self.dsn)["copied"])
            self.assertEqual(({"kind": "expired"}, 1000, 87400), cache.read(self.dsn, "news", "result", self.key))
            self.assertEqual(({"organic": []}, 1000, None), cache.read(self.dsn, "legacy", "serper", self.key))
            self.assertEqual(3, migrate(root, root / "audits", self.dsn, verify_only=True)["verified_source_rows"])

