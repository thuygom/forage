from __future__ import annotations

import os
import unittest
from unittest.mock import Mock, patch

from core.crawlers import (
    AutoCrawler,
    FirecrawlCrawler,
    PlaywrightStealthCrawler,
    StagehandCrawler,
    StealthBrowserCrawler,
    _StealthRequestCoordinator,
)
from core.schema import CrawlResult
from scripts.serve_crawl_dashboard import DashboardHandler


VALID_TEXT = (
    "Example Domain provides a complete public page with distinct factual sentences, a clear title, "
    "and enough readable context for downstream extraction. The response includes useful details "
    "without repeated navigation labels, placeholder fragments, or an empty JavaScript shell."
)


class StealthRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        stagehand = patch.object(StagehandCrawler, "crawl", return_value=CrawlResult.build(
            url="https://example.com", crawler="stagehand", error="empty capture"))
        stagehand.start()
        self.addCleanup(stagehand.stop)

    def test_auto_uses_firecrawl_after_stealth_backpressure(self) -> None:
        static = CrawlResult.build(url="https://example.com", crawler="playwright_stealth", text="usable")
        saturated = CrawlResult.build(
            url="https://example.com",
            crawler="stealth_browser",
            error="stealth-browser queue is full after 10s (max pending: 16)",
        )
        managed = CrawlResult.build(
            url="https://example.com",
            crawler="firecrawl",
            title="Example Domain",
            text=VALID_TEXT,
        )
        with (
            patch.object(PlaywrightStealthCrawler, "crawl", return_value=static),
            patch.object(StealthBrowserCrawler, "crawl", return_value=saturated),
            patch.object(FirecrawlCrawler, "crawl", return_value=managed),
        ):
            result = AutoCrawler(min_text_chars=700).crawl("https://example.com")

        self.assertIs(result, managed)
        self.assertEqual(result.raw_payload["auto_decision"], "local_first:firecrawl")

    def test_auto_stops_at_the_first_usable_layer(self) -> None:
        static = CrawlResult.build(
            url="https://example.com",
            crawler="playwright_stealth",
            title="Example Domain",
            text=VALID_TEXT,
        )
        with (
            patch.object(PlaywrightStealthCrawler, "crawl", return_value=static),
            patch.object(StealthBrowserCrawler, "crawl") as stealth,
            patch.object(FirecrawlCrawler, "crawl") as firecrawl,
        ):
            result = AutoCrawler(min_text_chars=700).crawl("https://example.com")
        self.assertIs(result, static)
        stealth.assert_not_called()
        firecrawl.assert_not_called()

        short = CrawlResult.build(
            url="https://example.com",
            crawler="playwright_stealth",
            text="Loading application",
            raw_payload={"js_heavy_hint": True},
        )
        rendered = CrawlResult.build(
            url="https://example.com",
            crawler="stealth_browser",
            title="Example Domain",
            text=VALID_TEXT,
        )
        with (
            patch.object(PlaywrightStealthCrawler, "crawl", return_value=short),
            patch.object(StealthBrowserCrawler, "crawl", return_value=rendered),
            patch.object(FirecrawlCrawler, "crawl") as firecrawl,
        ):
            result = AutoCrawler(min_text_chars=700).crawl("https://example.com")
        self.assertIs(result, rendered)
        firecrawl.assert_not_called()

    def test_auto_rejects_long_article_boilerplate(self) -> None:
        links = " ".join(f'<a href="/{index}">navigation item {index}</a>' for index in range(100))
        static = CrawlResult.build(
            url="https://example.com/article",
            crawler="playwright_stealth",
            title="Article",
            text=" ".join(f"navigation item {index}" for index in range(100)),
            html=f"<html><body><article>{links}</article></body></html>",
        )
        rendered = CrawlResult.build(
            url="https://example.com/article",
            crawler="stealth_browser",
            title="Article",
            text=VALID_TEXT,
        )
        with (
            patch.object(PlaywrightStealthCrawler, "crawl", return_value=static),
            patch.object(StealthBrowserCrawler, "crawl", return_value=rendered),
            patch.object(FirecrawlCrawler, "crawl") as firecrawl,
        ):
            result = AutoCrawler(min_text_chars=700).crawl("https://example.com/article")
        self.assertIs(result, rendered)
        self.assertIn("high_article_link_density", static.raw_payload["quality"]["reasons"])
        firecrawl.assert_not_called()

    def test_auto_does_not_use_managed_fallback_for_a_block_page(self) -> None:
        static = CrawlResult.build(url="https://example.com", crawler="playwright_stealth", text="short")
        blocked = CrawlResult.build(
            url="https://example.com",
            crawler="stealth_browser",
            text="Access denied",
            status_code=403,
        )
        with (
            patch.object(PlaywrightStealthCrawler, "crawl", return_value=static),
            patch.object(StealthBrowserCrawler, "crawl", return_value=blocked),
            patch.object(FirecrawlCrawler, "crawl") as firecrawl,
        ):
            result = AutoCrawler(min_text_chars=700).crawl("https://example.com")
        self.assertIs(result, blocked)
        self.assertEqual(result.raw_payload["auto_decision"], "local_first:best_effort")
        firecrawl.assert_not_called()

    def test_auto_keeps_primary_result_when_firecrawl_is_unavailable(self) -> None:
        static = CrawlResult.build(url="https://example.com", crawler="playwright_stealth", text="short")
        failed = CrawlResult.build(url="https://example.com", crawler="stealth_browser", error="timeout")
        with (
            patch.object(PlaywrightStealthCrawler, "crawl", return_value=static),
            patch.object(StealthBrowserCrawler, "crawl", return_value=failed),
            patch.object(FirecrawlCrawler, "crawl", side_effect=RuntimeError("not configured")),
        ):
            result = AutoCrawler(min_text_chars=700).crawl("https://example.com")
        self.assertIs(result, static)
        self.assertEqual(result.raw_payload["auto_decision"], "local_first:best_effort")
        self.assertIn("not configured", result.raw_payload["attempts"][-1]["error"])

    def test_default_browser_pool_recycles_after_eight_requests(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("STEALTH_BROWSER_RECYCLE_AFTER_REQUESTS", None)
            coordinator = _StealthRequestCoordinator(max_pending=1)
        self.assertEqual(coordinator.recycle_after_requests, 8)

    def test_json_client_disconnect_is_not_raised_as_server_error(self) -> None:
        handler = object.__new__(DashboardHandler)
        handler.close_connection = False
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        handler.wfile = Mock()
        handler.wfile.write.side_effect = BrokenPipeError

        handler.send_json({"ok": True})

        self.assertTrue(handler.close_connection)


if __name__ == "__main__":
    unittest.main()
