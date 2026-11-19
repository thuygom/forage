"""No paid calls. Optional real PostgreSQL test DSN must target a scratch database."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import partial
import json
import os
from pathlib import Path
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx
import psycopg

from core import firecrawl_budget as budget, search_manager as manager
from core.tool_runtime import Tool, execute, trace, instrument, submit

EVIDENCE = ("Example develops manufacturing analytics software for industrial customers. "
            "Its products connect factory equipment, monitor energy consumption, and identify production bottlenecks. "
            "The engineering team provides implementation support, integration services, and training across regional offices. "
            "Recent product documentation describes deployment options, supported protocols, customer requirements, and maintenance responsibilities.")


class ToolRuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def test_dependency_child_does_not_wait_for_an_unrelated_slow_peer(self):
        child = asyncio.Event()
        async def quick():
            return "identity"
        async def slow():
            await asyncio.wait_for(child.wait(), 1)
            return "website"
        async def dependent():
            child.set()
            return "financial"
        with trace() as recorded:
            result = await execute([Tool("identity", quick), Tool("website", slow),
                                    Tool("financial", dependent, ("identity",))], concurrency=2)
        self.assertEqual(result, {"identity": "identity", "financial": "financial", "website": "website"})
        self.assertEqual(len(recorded["spans"]), 3)

    async def test_missing_or_cyclic_dependencies_have_no_side_effects(self):
        callback = Mock()
        for tools in ([Tool("a", callback, ("missing",))],
                      [Tool("a", callback, ("b",)), Tool("b", callback, ("a",))]):
            with self.assertRaises(ValueError):
                await execute(tools)
        callback.assert_not_called()

    async def test_failure_cancels_and_drains_peers_before_returning(self):
        started, drained = asyncio.Event(), asyncio.Event()
        async def failed():
            await started.wait()
            raise ValueError("fixture")
        async def pending():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                drained.set()
        with self.assertRaises(ValueError):
            await execute([Tool("failed", failed), Tool("pending", pending)])
        self.assertTrue(drained.is_set())


class SearchPlanTest(unittest.TestCase):
    def test_existing_thread_pools_keep_request_tool_spans(self):
        @instrument("provider.fixture")
        def provider(*, callback):
            return callback()
        with trace() as run, ThreadPoolExecutor(max_workers=1) as pool:
            self.assertEqual(submit(pool, provider, callback=lambda: "done").result(), "done")
        self.assertEqual([entry["name"] for entry in run["spans"]], ["provider.fixture"])

    def test_single_page_firecrawl_uses_api_and_cannot_enable_unreserved_pdf_costs(self):
        from core.crawlers import FirecrawlCrawler
        calls = []
        def handle(request):
            calls.append(request)
            return httpx.Response(200, json={"success": True, "data": {"markdown": EVIDENCE,
                "metadata": {"sourceURL": "https://example.com/", "title": "Example", "statusCode": 200}}})
        real_client = httpx.Client
        with patch("core.crawlers.secret_for_env", return_value="fixture"), \
             patch("core.crawlers.resolve_binary", return_value=None), \
             patch.dict(os.environ, {"WEB_SEARCH_RESOURCE_CACHE_DISABLED": "1"}), \
             patch.object(budget, "reserve_credits") as reserve, \
             patch.object(manager.httpx, "Client", side_effect=lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw)):
            result = FirecrawlCrawler().crawl("https://example.com/")
        self.assertEqual(result.markdown, EVIDENCE)
        self.assertEqual(str(calls[0].url), "https://api.firecrawl.dev/v2/scrape")
        self.assertEqual(json.loads(calls[0].content)["parsers"], [])
        reserve.assert_called_once_with(1, "scrape")

    def test_public_evidence_excludes_account_and_person_context(self):
        result = manager.evidence({"name": "Example", "accountId": "private", "contact": "private"},
                                  {"milestones": ["new factory"], "accountId": "private"})
        self.assertEqual(result, {"name": "Example", "milestones": ["new factory"]})

    def test_forced_model_preserves_typed_choice_without_an_uncalibrated_threshold(self):
        client = Mock()
        client.ask.return_value = {"site_scope": {"type": "choice", "choice": "deep", "confidence": .55}}
        with patch.object(manager, "create_client", return_value=client) as factory:
            self.assertEqual(manager.choose_plan({}), ("deep", .55))
        factory.assert_called_once_with(model="gpt-6-luna", timeout=3)

    def test_external_pages_and_error_pages_cannot_become_official_evidence(self):
        items = [{"markdown": EVIDENCE, "metadata": {"sourceURL": url, "statusCode": status}}
                 for url, status in [("https://example.com/about", 200), ("https://evil.example/about", 200),
                                     ("https://example.com/error", 403)]]
        pages = manager._pages(items, "example.com", 5)
        self.assertEqual([page["url"] for page in pages], ["https://example.com/about"])

    def test_storage_failure_denies_spend_and_never_calls_the_model(self):
        with patch.object(budget, "connect", side_effect=budget.BudgetUnavailable("fixture")), \
             patch.object(manager, "choose_plan") as choose:
            result = manager.collect_company_site("https://example.com")
        self.assertEqual(result["status"], "unavailable")
        choose.assert_not_called()


@unittest.skipUnless(os.getenv("SEARCH_MANAGER_TEST_DSN"), "scratch PostgreSQL DSN required")
class SharedBudgetPostgresTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = os.environ["SEARCH_MANAGER_TEST_DSN"]
        # Never initialize the production schema from a unit test.
        if "55439" not in cls.dsn or "127.0.0.1" not in cls.dsn:
            raise ValueError("Only the documented scratch PostgreSQL port is allowed")
        with psycopg.connect(cls.dsn, autocommit=True) as conn:
            conn.execute("DO $$ BEGIN CREATE ROLE websearch_app; EXCEPTION WHEN duplicate_object THEN NULL; END $$")
            conn.execute((Path(__file__).parents[1] / "scripts/sql/search_manager.sql").read_text())

    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.usage = {"start": self.now - timedelta(days=1), "end": self.now + timedelta(days=29),
                      "remaining": 5000, "used": 0}
        self.env = patch.dict(os.environ, {"WEB_SEARCH_CACHE_DATABASE_URL": self.dsn,
                                        "WEB_SEARCH_SITE_MANAGER_ENABLED": "1", "FIRECRAWL_API_KEY": "fixture"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.account = patch.object(budget, "account_usage", side_effect=lambda: dict(self.usage))
        self.account.start()
        self.addCleanup(self.account.stop)
        with budget.connect() as conn:
            conn.execute("TRUNCATE websearchagent.company_site_runs,websearchagent.firecrawl_reservations,websearchagent.firecrawl_budget")

    def test_parallel_reservations_restart_and_unknown_outcomes_respect_5000(self):
        self.usage.update(remaining=4000, used=1000)
        def attempt(_):
            try:
                return budget.reserve_credits(500, "test")
            except budget.BudgetUnavailable:
                return None
        with ThreadPoolExecutor(max_workers=12) as pool:
            tokens = [token for token in pool.map(attempt, range(20)) if token]
        self.assertEqual(len(tokens), 8)
        self.assertEqual(budget.status()["committed"], 5000)
        # New connections see the same committed budget; failure/timeout never refunds it.
        with self.assertRaises(budget.BudgetUnavailable):
            budget.reserve_credits(1, "after_restart")
        budget.settle(tokens[0], 200)
        budget.settle(tokens[0], 200)
        self.assertEqual(budget.status()["committed"], 4700)
        self.assertIsInstance(budget.reserve_credits(300, "refill"), str)

    def test_provider_period_rollover_and_app_ceiling(self):
        budget.reserve_credits(5000, "first")
        self.usage.update(start=self.now, end=self.now + timedelta(days=30))
        self.assertIsInstance(budget.reserve_credits(1, "next_period"), str)
        self.assertEqual(budget.status()["committed"], 1)
        with patch.dict(os.environ, {"WEB_SEARCH_FIRECRAWL_MONTHLY_CREDITS": "5001"}):
            with self.assertRaises(budget.BudgetUnavailable):
                budget.reserve_credits(1, "invalid_cap")

    def test_proactive_crawl_is_shared_and_uses_a_bounded_no_extra_cost_payload(self):
        calls = []
        def transport(request):
            calls.append(request)
            if request.method == "POST":
                payload = json.loads(request.content)
                self.assertEqual(payload["limit"], 15)
                self.assertEqual(payload["scrapeOptions"]["formats"], ["markdown", "links"])
                self.assertEqual(payload["scrapeOptions"]["parsers"], [])
                self.assertFalse(payload["allowExternalLinks"])
                return httpx.Response(200, json={"success": True, "id": "fixture-job"})
            return httpx.Response(200, json={"status": "completed", "creditsUsed": 1, "data": [
                {"markdown": EVIDENCE,
                 "metadata": {"sourceURL": "https://example.com/products", "title": "Products", "statusCode": 200}}]})
        real_client = httpx.Client
        with patch.object(manager, "validate_public_url", AsyncMock()), \
             patch.object(manager, "choose_plan", return_value=("standard", .9)) as choose, \
             patch.object(manager.httpx, "Client", side_effect=lambda **kw: real_client(transport=httpx.MockTransport(transport), **kw)):
            first = manager.collect_company_site("https://example.com", {"name": "Example"})
            second = manager.collect_company_site("https://www.example.com/", {"name": "Example"})
        self.assertEqual(first["status"], "completed")
        self.assertTrue(second["cache_hit"])
        self.assertEqual(len(second["pages"]), 1)
        self.assertEqual(len(calls), 2)
        choose.assert_called_once()
        self.assertEqual(budget.status()["committed"], 1)

    def test_lost_submit_response_is_not_retried_or_refunded(self):
        with patch.object(manager, "validate_public_url", AsyncMock()), \
             patch.object(manager, "choose_plan", return_value=("focused", .9)), \
             patch.object(manager, "_request", side_effect=TimeoutError) as request:
            first = manager.collect_company_site("https://example.com", {})
            second = manager.collect_company_site("https://example.com", {})
        self.assertEqual(first["status"], "unavailable")
        self.assertEqual(second["status"], "submission_unknown")
        self.assertEqual(request.call_count, 1)
        self.assertEqual(budget.status()["committed"], 5)

    def test_background_manager_reaps_existing_job_without_a_new_paid_request(self):
        token = budget.reserve_credits(5, "company_site")
        with budget.connect() as conn:
            manager._save(conn, "example.com", "fixture", "running", "focused", .9, 5,
                          {"status": "running", "pages": []}, token=token, job="existing-job")
        payload = {"status": "completed", "creditsUsed": 1, "data": [{"markdown": EVIDENCE,
                   "metadata": {"sourceURL": "https://example.com/products", "title": "Products"}}]}
        with patch.object(manager, "_request", return_value=payload) as request, \
             patch.object(manager, "choose_plan") as choose, patch.object(budget, "reserve_credits") as reserve:
            result = manager.advance_pending()
        self.assertEqual(result, {"status": "completed", "new_crawls": 0, "model_calls": 0})
        self.assertEqual(request.call_args.args[1:3], ("GET", "/crawl/existing-job"))
        choose.assert_not_called()
        reserve.assert_not_called()
        self.assertEqual(budget.status()["committed"], 1)


if __name__ == "__main__":
    unittest.main()
