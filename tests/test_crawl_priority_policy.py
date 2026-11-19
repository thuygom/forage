import os
import tempfile
import unittest
from contextlib import ExitStack
from unittest.mock import Mock, patch
from types import SimpleNamespace

from core import crawlers, resource_cache
from core.noteapp_complete import complete_profile, profile_crawl_usable
from core.schema import CrawlResult


STAGES = ["playwright_stealth", "stagehand", "stealth_browser", "firecrawl"]
CLASSES = [crawlers.PlaywrightStealthCrawler, crawlers.StagehandCrawler,
           crawlers.StealthBrowserCrawler, crawlers.FirecrawlCrawler]


class CrawlPriorityPolicyTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        cache_dir = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.calls = []
        self.results = {
            name: CrawlResult.build(url="https://search.naver.com/search.naver",
                                    crawler=name, text="No matching information")
            for name in STAGES
        }
        for name, cls in zip(STAGES, CLASSES):
            def capture(url, name=name):
                self.calls.append(name)
                return self.results[name]
            self.stack.enter_context(patch.object(cls, "crawl", side_effect=capture))
        self.static = self.stack.enter_context(patch.object(crawlers.StaticSoupCrawler, "crawl"))
        self.stack.enter_context(patch.dict(os.environ, {
            "WEB_SEARCH_LOCAL_BROWSER_FIRST": "false", "WEB_SEARCH_PROFILE_CRAWLER": "auto",
            "WEB_SEARCH_RESOURCE_CACHE_PATH": os.path.join(cache_dir, "resources.sqlite3")}))

    def test_paid_capture_follows_all_three_local_captures(self):
        self.stack.enter_context(patch.object(crawlers, "assess_crawl_quality", side_effect=lambda r, **kw: {
            "usable": r.crawler == "firecrawl", "blocked": False, "score": 1}))
        result = crawlers.AutoCrawler(respect_robots=False).crawl(self.results[STAGES[0]].url)
        self.assertEqual(self.calls, STAGES)
        self.assertEqual([a["crawler"] for a in result.raw_payload["attempts"]], STAGES)
        self.static.assert_not_called()

    def run_profile(self):
        search = Mock()
        search.return_value.search.return_value = []
        result = complete_profile({"이름": "Example Person"}, search_client_factory=search)
        return result, search

    def test_generic_usable_text_does_not_skip_profile_browser_fallbacks(self):
        self.stack.enter_context(patch.object(crawlers, "assess_crawl_quality", return_value={
            "usable": True, "blocked": False, "score": 90}))
        self.results["stealth_browser"].markdown = "학력\nExample University\n경력\nExample 연구원"
        result, search = self.run_profile()
        self.assertEqual(self.calls, STAGES[:3])
        self.assertEqual(result["items"][0]["education"], ["Example University"])
        self.assertEqual([a["crawler"] for a in result["subtasks"][0]["attempts"]], STAGES[:3])
        search.assert_not_called()
        self.static.assert_not_called()

    def test_short_rendered_profile_stops_before_paid_capture(self):
        self.results["stagehand"].html = '<div class="person_info"><div>학력</div><div>Example University</div></div>'
        self.assertFalse(crawlers.assess_crawl_quality(self.results["stagehand"])["usable"])
        result, search = self.run_profile()
        self.assertEqual(self.calls, STAGES[:2])
        self.assertEqual(result["items"][0]["education"], ["Example University"])
        search.assert_not_called()
        # A second profile request reuses this short but relevant capture.
        self.run_profile()
        self.assertEqual(self.calls, STAGES[:2])

    def test_generic_auto_cache_does_not_bypass_profile_acceptance(self):
        self.results["playwright_stealth"].title = "Example Domain"
        self.results["playwright_stealth"].text = (
            "Example Domain provides a complete public page with distinct factual sentences, a clear title, "
            "and enough readable context for downstream extraction. The response includes useful details "
            "without repeated navigation labels, placeholder fragments, or an empty JavaScript shell.")
        crawlers.create_crawler("auto", respect_robots=False).crawl(self.results[STAGES[0]].url)
        self.calls.clear()
        self.results["stealth_browser"].markdown = "학력\nExample University"
        result, _ = self.run_profile()
        self.assertEqual(self.calls, STAGES[:3])
        self.assertEqual(result["items"][0]["education"], ["Example University"])

    def test_profile_paid_fallback_is_attempted_only_once(self):
        self.results["firecrawl"].markdown = "학력\nExample University"
        result, search = self.run_profile()
        self.assertEqual(self.calls, STAGES)
        self.assertEqual(len(result["subtasks"]), 1)
        search.assert_not_called()

    def test_empty_profile_does_not_repeat_paid_fallback(self):
        result, search = self.run_profile()
        self.assertEqual(self.calls, STAGES)
        self.assertEqual(result["items"][0]["education"], [])
        self.assertEqual(len(result["subtasks"]), 1)
        search.assert_called_once_with("serper")

    def test_managed_disabled_runs_only_local_browsers(self):
        crawlers.AutoCrawler(respect_robots=False, allow_managed=False).crawl(self.results[STAGES[0]].url)
        self.assertEqual(self.calls, STAGES[:3])

    def test_deadline_prevents_skipping_directly_to_paid_capture(self):
        self.stack.enter_context(patch.object(crawlers.time, "monotonic", side_effect=[0, 0, 31]))
        result = crawlers.AutoCrawler(respect_robots=False).crawl(self.results[STAGES[0]].url)
        self.assertEqual(self.calls, STAGES[:1])
        self.assertEqual(result.raw_payload["auto_decision"], "local_first:best_effort")

    def test_blocked_capture_prevents_paid_escalation(self):
        self.results["playwright_stealth"].status_code = 403
        self.results["playwright_stealth"].text = "Access denied"
        result = crawlers.AutoCrawler(respect_robots=False, accept_result=profile_crawl_usable).crawl(
            self.results[STAGES[0]].url)
        self.assertEqual(self.calls, STAGES[:3])
        self.assertTrue(result.raw_payload["attempts"][0]["blocked"])

    def test_auto_does_not_accept_browser_error_even_with_custom_acceptance(self):
        self.results["playwright_stealth"].url = "chrome-error://chromewebdata/"
        self.results["playwright_stealth"].text = "Browser error page " * 20
        result = crawlers.AutoCrawler(
            respect_robots=False, allow_managed=False, accept_result=lambda _: True
        ).crawl("https://example.com/article")
        self.assertEqual(result.crawler, "stagehand")
        self.assertFalse(result.raw_payload["attempts"][0]["usable"])
        self.assertTrue(result.raw_payload["attempts"][0]["error"])

    def test_browser_error_cached_before_fix_is_not_reused(self):
        requested = "https://example.com/article"
        poison = CrawlResult.build(url="chrome-error://chromewebdata/", crawler="stagehand",
                                   title="Connection failed", text="Browser error page " * 20)
        fresh = CrawlResult.build(url=requested, crawler="stagehand", text="Fresh page")
        crawler = SimpleNamespace(name="auto", accept_result=lambda _: True)
        with patch("core.resource_cache.postgres_cache.database_url", return_value=None), \
                patch("core.resource_cache.record_api_usage"):
            resource_cache.cached_resource(
                "crawl:auto", {"url": requested, "version": 2}, lambda: poison,
                ttl_seconds=3600, encode=lambda value: value.to_dict(),
                decode=lambda value: CrawlResult(**value), cacheable=lambda _: True,
            )
            result = crawlers.reusable_crawl(crawler, requested, lambda: fresh)
        self.assertEqual(result.url, requested)
        self.assertFalse(result.raw_payload["resource_cache"]["hit"])

    def test_http_error_is_not_usable_capture(self):
        result = CrawlResult.build(url="https://example.com/missing", crawler="stagehand", status_code=404,
                                   title="Welcome", text=(
                                       "This page presents public information about a company and its products. "
                                       "The company serves clients in several industries with different services. "
                                       "Its business activities include research, development, and consulting. "
                                       "The available material explains the organization and its operations."))
        self.assertFalse(crawlers.assess_crawl_quality(result)["usable"])


if __name__ == "__main__":
    unittest.main()
