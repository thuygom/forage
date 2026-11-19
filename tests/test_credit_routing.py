from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import os
import importlib.util
from pathlib import Path
import tempfile
import threading
import time
import unittest
from news_value_fixtures import approved_batch
from unittest.mock import Mock, patch

from core import crawlers, noteapp_complete as news, resource_cache
from core.connectors.apify import ApifyLinkedInProfileSearchClient
from core.schema import CrawlResult, EvidenceRecord


class ResourceCacheTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {"WEB_SEARCH_RESOURCE_CACHE_PATH": str(Path(temp.name) / "resources.sqlite3"), "WEB_SEARCH_RESOURCE_CACHE_DISABLED": "0", "WEB_SEARCH_USAGE_DISABLED": "1"})
        env.start()
        self.addCleanup(env.stop)

    def cached(self, request, compute):
        return resource_cache.cached_resource("test", request, compute, ttl_seconds=10, encode=lambda x: x, decode=lambda x: x, cacheable=bool)

    def test_concurrent_calls_compute_once_and_expiry_refreshes(self):
        entered = threading.Event()
        release = threading.Event()

        def fetch():
            entered.set()
            self.assertTrue(release.wait(2))
            return {"items": [1, 2, 3]}

        compute = Mock(side_effect=fetch)
        with patch.object(resource_cache.time, "time", return_value=100), ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(self.cached, {"url": "https://example.com/a"}, compute) for _ in range(4)]
            self.assertTrue(entered.wait(2))
            release.set()
            values = [f.result(2) for f in futures]
        self.assertEqual(compute.call_count, 1)
        self.assertEqual(sum(hit for _, hit in values), 3)
        with patch.object(resource_cache.time, "time", return_value=110):
            _, hit = self.cached({"url": "https://example.com/a"}, compute)
        self.assertFalse(hit)
        self.assertEqual(compute.call_count, 2)
        self.assertFalse(resource_cache._FLIGHTS)

    def test_empty_and_failed_calls_do_not_poison_cache(self):
        compute = Mock(side_effect=[RuntimeError("provider down"), [], ["recovered"]])
        with self.assertRaises(RuntimeError):
            self.cached({}, compute)
        self.assertEqual(self.cached({}, compute), ([], False))
        self.assertEqual(self.cached({}, compute), (["recovered"], False))
        self.assertEqual(self.cached({}, compute), (["recovered"], True))
        self.assertEqual(compute.call_count, 3)

    def test_apify_reuses_success_but_separates_company_filter(self):
        record = EvidenceRecord.build(source="apify_linkedin_profile_search", source_type="social_profile", title="Jane Doe", url="https://www.linkedin.com/in/jane/")
        with patch("core.connectors.apify.secret_for_env", side_effect=lambda key: "test" if key == "APIFY_API_TOKEN" else None), patch.object(ApifyLinkedInProfileSearchClient, "_search_uncached", return_value=[record]) as fetch:
            client = ApifyLinkedInProfileSearchClient()
            client.search("Jane Doe", limit=3, query_intent="first")
            cached = client.search("Jane Doe", limit=3, query_intent="second")
            self.assertEqual(cached[0].query_intent, "second")
            self.assertEqual(fetch.call_count, 1)
            client.search_with_filters("Jane Doe", limit=3, filters={"currentCompanies": ["https://www.linkedin.com/company/example/"]})
            self.assertEqual(fetch.call_count, 2)


class CreditRoutingTest(unittest.TestCase):
    def test_local_profile_preserves_html_section_boundaries(self):
        result = CrawlResult.build(url="https://search.naver.com/search.naver?query=example", crawler="static", text="flattened text", html='<div class="cm_content_wrap"><h3>학력</h3><p>예시대학교</p><h3>경력</h3><p>예시회사 대표이사</p></div>')
        self.assertEqual(news.profile_fields_from_crawl(result), {"education": ["예시대학교"], "career_history": ["예시회사 대표이사"]})

    @unittest.skipUnless(importlib.util.find_spec("core.usage_reporting"), "optional workspace cost-hub integration")
    def test_gateway_summary_does_not_double_bill_or_charge_cache_hits(self):
        from core import usage_reporting
        with patch.object(usage_reporting, "report_api_usage") as report:
            usage_reporting.report({"provider": "crawler_firecrawl", "ok": True, "units": 1})
            usage_reporting.report({"provider": "resource_cache", "ok": True, "units": 1})
            usage_reporting.report({"provider": "stagehand", "ok": True, "metadata": {"llm_calls": 0}})
            report.assert_not_called()
            usage_reporting.report({"provider": "firecrawl", "ok": True, "units": 1})
            report.assert_called_once()

    def test_stagehand_optional_confidence_requires_an_explicit_flag(self):
        from scripts.serve_crawl_dashboard import llm_confidence_enabled_for_payload
        self.assertFalse(llm_confidence_enabled_for_payload({}, default=False))
        self.assertFalse(llm_confidence_enabled_for_payload({"llm_confidence": None}, default=False))
        self.assertTrue(llm_confidence_enabled_for_payload({"llm_confidence": True}, default=False))
        self.assertTrue(llm_confidence_enabled_for_payload({"include_llm_confidence": True}, default=False))


    def test_sparse_news_still_uses_paid_fallback(self):
        calls = []

        class Client:
            def __init__(self, provider):
                self.provider = provider

            def search(self, query, *, limit, query_intent):
                calls.append(self.provider)
                if self.provider == "naver_news":
                    return []
                return [EvidenceRecord.build(source=self.provider, source_type="search_engine_result", title="한컴 인공지능 신제품 출시", url="https://publisher.example/article", published_at=datetime.now(timezone.utc).isoformat())]

        with patch.dict(os.environ, {"WEB_SEARCH_NEWS_SEARCH_MODE": "adaptive", "WEB_SEARCH_NEWS_VALUE_LLM_DISABLED": "0"}), patch.object(news, "enrich_news_thumbnails"), patch.object(news, "classify_value_intents_llm", side_effect=approved_batch):
            result = news.complete_news({"company": {"회사명": "한컴"}, "limit": 3}, search_client_factory=Client)
        self.assertEqual(result["count"], 1)
        self.assertEqual(calls.count("serper"), 1)

    def test_auto_uses_local_browser_before_paid_crawler(self):
        thin = CrawlResult.build(url="https://example.com/article", crawler="static", text="thin")
        rendered = CrawlResult.build(url=thin.url, crawler="playwright_stealth", title="Article", text="rendered text")
        quality = lambda r, **kw: {"usable": r is rendered, "blocked": False, "score": 90 if r is rendered else 1}
        with patch.dict(os.environ, {"WEB_SEARCH_LOCAL_BROWSER_FIRST": "true"}), patch.object(crawlers.StaticSoupCrawler, "crawl", return_value=thin), patch.object(crawlers.PlaywrightStealthCrawler, "crawl", return_value=rendered), patch.object(crawlers, "assess_crawl_quality", side_effect=quality), patch.object(crawlers.FirecrawlCrawler, "crawl") as paid:
            result = crawlers.AutoCrawler(respect_robots=False).crawl(thin.url)
        self.assertIs(result, rendered)
        self.assertEqual(result.raw_payload["auto_decision"], "local_first:playwright_stealth")
        paid.assert_not_called()

    def test_cooldown_does_not_overrun_request_deadline(self):
        coordinator = crawlers._StealthRequestCoordinator(cooldown_seconds=10)
        coordinator._gate.reserve_slot("https://deadline.example/article")
        with self.assertRaisesRegex(TimeoutError, "local crawl deadline"):
            coordinator.run("https://deadline.example/article", Mock(), timeout_seconds=0.01)

    def test_static_rejection_still_allows_local_browser_capture(self):
        blocked = CrawlResult.build(url="https://example.com/article", crawler="static", status_code=403)
        rendered = CrawlResult.build(url=blocked.url, crawler="playwright_stealth", title="Article", text="rendered text")
        quality = lambda r, **kw: {"usable": r is rendered, "blocked": r is blocked, "score": 90 if r is rendered else 0}
        with patch.dict(os.environ, {"WEB_SEARCH_LOCAL_BROWSER_FIRST": "true"}), patch.object(crawlers.StaticSoupCrawler, "crawl", return_value=blocked), patch.object(crawlers.PlaywrightStealthCrawler, "crawl", return_value=rendered), patch.object(crawlers, "assess_crawl_quality", side_effect=quality), patch.object(crawlers.FirecrawlCrawler, "crawl") as paid:
            result = crawlers.AutoCrawler(respect_robots=False).crawl(blocked.url)
        self.assertIs(result, rendered)
        paid.assert_not_called()


if __name__ == "__main__":
    unittest.main()
