import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from core import news_result_cache as cache
from scripts.migrate_news_cache_postgres import migrate


@unittest.skipUnless(os.getenv("TEST_NEWS_DATABASE_URL_FILE"), "explicit PostgreSQL test configuration")
class NewsPostgresTests(unittest.TestCase):
    def setUp(self):
        self.dsn = Path(os.environ["TEST_NEWS_DATABASE_URL_FILE"]).read_text().strip()
        self.prefix = "feature-test-" + uuid4().hex
        self.now = 1000.0
        patcher = patch.object(cache, "_news_database_url", return_value=self.dsn)
        patcher.start(); self.addCleanup(patcher.stop)
        patcher = patch.object(cache, "_cache_now", side_effect=lambda: self.now)
        patcher.start(); self.addCleanup(patcher.stop)

    def tearDown(self):
        import psycopg
        with psycopg.connect(self.dsn) as conn:
            conn.execute("DELETE FROM websearchagent.news_cache WHERE cache_key LIKE %s", (self.prefix + "%",))

    def test_exact_ttl_boundary_and_no_mutable_result_alias(self):
        key = self.prefix + "ttl"
        cache._cache_write(key, {"items": [{"title": "original"}]})
        self.now = 1000.0 + 86399
        result = cache._cache_read(key)
        self.assertEqual("original", result["items"][0]["title"])
        result["items"][0]["title"] = "changed"
        self.assertEqual("original", cache._cache_read(key)["items"][0]["title"])
        self.now += 1
        self.assertIsNone(cache._cache_read(key))
        cache._cache_write(self.prefix + "next", {})
        import psycopg
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(1, conn.execute("SELECT count(*) FROM websearchagent.news_cache WHERE cache_key=%s", (key,)).fetchone()[0])

    def test_database_failure_is_a_miss_and_never_reuses_sqlite(self):
        with patch.object(cache, "_postgres_read", side_effect=RuntimeError("private connection string")), \
                patch.object(cache.sqlite3, "connect") as sqlite, self.assertLogs(cache.logger, level="WARNING") as logs:
            self.assertIsNone(cache._cache_read(self.prefix))
            sqlite.assert_not_called()
        self.assertNotIn("private connection string", str(logs.output))

    def test_migration_preserves_ttl_skips_expired_and_does_not_overwrite_newer_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "legacy.sqlite3"
            with sqlite3.connect(source) as conn:
                conn.execute("CREATE TABLE responses(cache_key TEXT PRIMARY KEY,stored_at REAL,payload_json TEXT)")
                conn.executemany("INSERT INTO responses VALUES (?,?,?)", [
                    (self.prefix + "fresh", 1000.0, '{"generation":1}'),
                    (self.prefix + "expired", 1.0, '{}'),
                ])
            with patch("scripts.migrate_news_cache_postgres.time.time", return_value=100000.0):
                self.assertEqual(2, migrate(source, self.dsn)["expired"])
            with patch("scripts.migrate_news_cache_postgres.time.time", return_value=86500.0):
                first = migrate(source, self.dsn)
                self.assertEqual((1, 1), (first["copied"], first["expired"]))
                self.now = 87399.0
                self.assertEqual({"generation": 1}, cache._cache_read(self.prefix + "fresh"))
                self.now = 87400.0
                self.assertIsNone(cache._cache_read(self.prefix + "fresh"))
                self.now = 2000.0
                cache._cache_write(self.prefix + "fresh", {"generation": 2})
                self.assertEqual(0, migrate(source, self.dsn)["copied"])
                self.assertEqual({"generation": 2}, cache._cache_read(self.prefix + "fresh"))
