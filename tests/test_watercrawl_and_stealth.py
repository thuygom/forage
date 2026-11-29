from __future__ import annotations

import asyncio
import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from core.connectors.watercrawl import WatercrawlApiClient, WatercrawlSearchClient
from core.crawlers import (
    AutoCrawler,
    PlaywrightStealthCrawler,
    StagehandCrawler,
    StaticSoupCrawler,
    StealthBrowserCrawler,
    WatercrawlCrawler,
    _StealthAsyncRuntime,
    _StealthRequestCoordinator,
    _stealth_chrome_process_ids,
    create_crawler,
)
from core.politeness import PoliteRequestGate, PolitenessPolicy
from core.schema import CrawlResult, EvidenceRecord
from core.search import SearchAgentError


USABLE_CAPTURE_TEXT = (
    "Example Domain presents a public reference page with a clear purpose and enough readable context. "
    "The article contains several distinct factual sentences for downstream extraction and evaluation. "
    "Its wording avoids repeated navigation labels, placeholder fragments, and empty JavaScript shells. "
    "A crawler can therefore preserve the title, main ideas, and supporting details without guessing."
)


class FakeDiscoveryClient:
    def __init__(self, records: list[EvidenceRecord]) -> None:
        self.records = records
        self.calls: list[tuple[str, int, int]] = []

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        start: int = 1,
        query_intent: str | None = None,
    ) -> list[EvidenceRecord]:
        del query_intent
        self.calls.append((query, limit, start))
        return self.records[:limit]


class WatercrawlAndStealthTest(unittest.TestCase):
    def test_watercrawl_search_posts_job_and_normalizes_results(self) -> None:
        calls: list[tuple[str, str, dict[str, str], dict[str, object] | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8")) if request.content else None
            calls.append((request.method, request.url.path, dict(request.headers), payload))
            if request.method == "POST" and request.url.path == "/api/v1/core/search/":
                return httpx.Response(201, json={"uuid": "search-uuid", "status": "new"}, request=request)
            if request.method == "GET" and request.url.path == "/api/v1/core/search/search-uuid/":
                return httpx.Response(
                    200,
                    json={
                        "uuid": "search-uuid",
                        "status": "finished",
                        "result": [
                            {
                                "url": "https://example.com/a",
                                "title": "Example A",
                                "description": "<b>snippet</b>",
                                "order": 0,
                                "depth": "basic",
                            }
                        ],
                    },
                    request=request,
                )
            return httpx.Response(404, json={"detail": "missing"}, request=request)

        client = WatercrawlApiClient(
            api_url="https://water.test",
            api_key="secret",
            poll_interval_seconds=0.01,
            max_wait_seconds=1,
            transport=httpx.MockTransport(handler),
        )
        with patch.dict("os.environ", {"WEB_SEARCH_USAGE_DISABLED": "1"}):
            records = WatercrawlSearchClient(client=client, mode="native").search("example", limit=3)

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].source, "watercrawl_search")
        self.assertEqual(records[0].url, "https://example.com/a")
        self.assertEqual(records[0].snippet, "snippet")
        self.assertEqual(calls[0][2]["x-api-key"], "secret")
        self.assertEqual(calls[0][3]["query"], "example")
        self.assertEqual(calls[0][3]["result_limit"], 3)

    def test_watercrawl_search_defaults_to_serper_discovery_then_watercrawl_crawl(self) -> None:
        calls: list[tuple[str, str]] = []

        discovery = FakeDiscoveryClient(
            [
                EvidenceRecord.build(
                    source="serper",
                    source_type="search_engine_result",
                    title="Seed Title",
                    url="https://example.com/a",
                    snippet="seed snippet",
                    raw_payload_json={"position": 1},
                    query="example",
                )
            ]
        )

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append((request.method, request.url.path))
            if request.method == "POST" and request.url.path == "/api/v1/core/crawl-requests/":
                payload = json.loads(request.content.decode("utf-8"))
                self.assertEqual(payload["url"], "https://example.com/a")
                return httpx.Response(201, json={"uuid": "crawl-uuid", "status": "new"}, request=request)
            if request.method == "GET" and request.url.path == "/api/v1/core/crawl-requests/crawl-uuid/":
                return httpx.Response(200, json={"uuid": "crawl-uuid", "status": "finished"}, request=request)
            if request.method == "GET" and request.url.path == "/api/v1/core/crawl-requests/crawl-uuid/results/":
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {
                                "url": "https://example.com/a",
                                "result": {
                                    "metadata": {"title": "Crawled Title"},
                                    "markdown": "# Crawled Title\n\nCrawled body",
                                    "html": "<main>Crawled body</main>",
                                },
                            }
                        ]
                    },
                    request=request,
                )
            return httpx.Response(404, json={"detail": "missing"}, request=request)

        client = WatercrawlApiClient(
            api_url="https://water.test",
            api_key="secret",
            poll_interval_seconds=0.01,
            max_wait_seconds=1,
            transport=httpx.MockTransport(handler),
        )

        with patch.dict("os.environ", {"WEB_SEARCH_USAGE_DISABLED": "1"}):
            records = WatercrawlSearchClient(client=client, discovery_client=discovery, crawl_limit=1).search("example", limit=3)

        self.assertEqual(discovery.calls, [("example", 3, 1)])
        self.assertEqual(calls[0], ("POST", "/api/v1/core/crawl-requests/"))
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].source, "watercrawl_search")
        self.assertEqual(records[0].source_type, "search_then_crawl")
        self.assertEqual(records[0].title, "Crawled Title")
        self.assertIn("Crawled body", records[0].snippet)
        self.assertEqual(records[0].raw_payload_json["discovery_provider"], "serper")
        self.assertEqual(records[0].raw_payload_json["crawl"]["crawler"], "watercrawl")

    def test_watercrawl_crawler_polls_and_builds_crawl_result(self) -> None:
        paths: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            paths.append(request.url.path)
            if request.method == "POST" and request.url.path == "/api/v1/core/crawl-requests/":
                payload = json.loads(request.content.decode("utf-8"))
                self.assertEqual(payload["url"], "https://example.com/")
                self.assertEqual(payload["options"]["spider_options"]["page_limit"], 1)
                return httpx.Response(201, json={"uuid": "crawl-uuid", "status": "new"}, request=request)
            if request.method == "GET" and request.url.path == "/api/v1/core/crawl-requests/crawl-uuid/":
                return httpx.Response(200, json={"uuid": "crawl-uuid", "status": "finished"}, request=request)
            if request.method == "GET" and request.url.path == "/api/v1/core/crawl-requests/crawl-uuid/results/":
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {
                                "url": "https://example.com/",
                                "result": {
                                    "metadata": {"title": "Example Domain"},
                                    "markdown": "# Example Domain\n\nBody text",
                                    "html": "<main>Body text</main>",
                                },
                            }
                        ]
                    },
                    request=request,
                )
            return httpx.Response(404, json={"detail": "missing"}, request=request)

        api_client = WatercrawlApiClient(
            api_url="https://water.test",
            api_key="secret",
            poll_interval_seconds=0.01,
            max_wait_seconds=1,
            transport=httpx.MockTransport(handler),
        )
        with patch.dict("os.environ", {"WEB_SEARCH_USAGE_DISABLED": "1"}):
            result = WatercrawlCrawler(client=api_client).crawl("https://example.com/")

        self.assertIsNone(result.error)
        self.assertEqual(result.crawler, "watercrawl")
        self.assertEqual(result.title, "Example Domain")
        self.assertIn("Body text", result.text)
        self.assertEqual(
            paths,
            [
                "/api/v1/core/crawl-requests/",
                "/api/v1/core/crawl-requests/crawl-uuid/",
                "/api/v1/core/crawl-requests/crawl-uuid/results/",
            ],
        )

    def test_stealth_browser_crawler_factory_alias(self) -> None:
        crawler = create_crawler("stealth-browser", respect_robots=False)
        self.assertEqual(crawler.name, "stealth_browser")

    def test_playwright_stealth_crawler_factory_alias(self) -> None:
        crawler = create_crawler("playwright-stealth", respect_robots=False)
        self.assertEqual(crawler.name, "playwright_stealth")

    def test_stealth_chrome_process_filter_excludes_other_browsers(self) -> None:
        process_list = """\
101 chrome /usr/bin/google-chrome --user-data-dir=/tmp/uc_abcd --headless=new
102 chrome /ms-playwright/chromium/chrome --user-data-dir=/tmp/playwright_chromiumdev_profile-x
103 chrome /usr/bin/google-chrome --user-data-dir=/home/app/profile
104 python python scripts/serve_crawl_dashboard.py
"""
        with patch("core.crawlers.subprocess.run", return_value=SimpleNamespace(stdout=process_list)):
            self.assertEqual(_stealth_chrome_process_ids(), [101])

    def test_auto_uses_playwright_when_body_is_sufficient(self) -> None:
        rendered = CrawlResult.build(url="https://example.com/", crawler="playwright_stealth",
                                     title="Example Domain", text=USABLE_CAPTURE_TEXT)
        with (
            patch.object(StaticSoupCrawler, "crawl") as static,
            patch.object(PlaywrightStealthCrawler, "crawl", return_value=rendered) as primary,
            patch.object(StagehandCrawler, "crawl") as stagehand,
            patch.object(StealthBrowserCrawler, "crawl") as stealth,
        ):
            result = AutoCrawler(respect_robots=False).crawl(rendered.url)
        primary.assert_called_once_with(rendered.url)
        static.assert_not_called()
        stagehand.assert_not_called()
        stealth.assert_not_called()
        self.assertEqual(result.raw_payload["auto_decision"], "local_first:playwright_stealth")

    def test_auto_applies_max_latency_to_playwright_request(self) -> None:
        rendered = CrawlResult.build(url="https://example.com/", crawler="playwright_stealth",
                                     title="Example Domain", text=USABLE_CAPTURE_TEXT)
        with patch("core.crawlers.PlaywrightStealthCrawler") as primary_cls:
            primary_cls.return_value.crawl.return_value = rendered
            AutoCrawler(respect_robots=False, max_latency_seconds=1.5).crawl(rendered.url)
        self.assertLessEqual(primary_cls.call_args.kwargs["timeout_ms"], 1500)
        self.assertGreater(primary_cls.call_args.kwargs["timeout_ms"], 1400)

    def test_auto_uses_stealth_after_thin_local_browser_captures(self) -> None:
        thin = CrawlResult.build(url="https://example.com/", crawler="playwright_stealth", text="thin")
        rendered = CrawlResult.build(url=thin.url, crawler="stealth_browser",
                                     title="Example Domain", text=USABLE_CAPTURE_TEXT)
        with (
            patch.object(StaticSoupCrawler, "crawl") as static,
            patch.object(PlaywrightStealthCrawler, "crawl", return_value=thin) as primary,
            patch.object(StagehandCrawler, "crawl", return_value=thin) as stagehand,
            patch.object(StealthBrowserCrawler, "crawl", return_value=rendered) as stealth,
        ):
            result = AutoCrawler(respect_robots=False).crawl(thin.url)
        static.assert_not_called()
        primary.assert_called_once_with(thin.url)
        stagehand.assert_called_once_with(thin.url)
        stealth.assert_called_once_with(thin.url)
        self.assertEqual([a["crawler"] for a in result.raw_payload["attempts"]],
                         ["playwright_stealth", "stagehand", "stealth_browser"])
        self.assertEqual(result.raw_payload["auto_decision"], "local_first:stealth_browser")

    def test_stealth_runtime_reuses_one_loop_and_serializes_cleanup(self) -> None:
        runtime = _StealthAsyncRuntime()
        active = 0
        peak = 0
        loop_ids: list[int] = []
        errors: list[Exception] = []
        cleanup_loop_id = None

        async def probe() -> None:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            loop_ids.append(id(asyncio.get_running_loop()))
            await asyncio.sleep(0.02)
            active -= 1

        def call() -> None:
            try:
                runtime.run(probe)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=call) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        async def cleanup() -> None:
            nonlocal cleanup_loop_id
            cleanup_loop_id = id(asyncio.get_running_loop())

        runtime.shutdown(cleanup)
        self.assertEqual(errors, [])
        self.assertEqual(len(set(loop_ids)), 1)
        self.assertEqual(peak, 1)
        self.assertEqual(cleanup_loop_id, loop_ids[0])

    def test_stealth_runtime_parallel_mode_overlaps_on_one_loop(self) -> None:
        runtime = _StealthAsyncRuntime()
        active = 0
        peak = 0
        loop_ids: list[int] = []

        async def probe() -> None:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            loop_ids.append(id(asyncio.get_running_loop()))
            await asyncio.sleep(0.02)
            active -= 1

        threads = [
            threading.Thread(target=lambda: runtime.run(probe, parallel=True))
            for _ in range(2)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        runtime.shutdown()

        self.assertEqual(len(set(loop_ids)), 1)
        self.assertEqual(peak, 2)

    def test_stealth_runtime_times_out_and_releases_serial_lock(self) -> None:
        runtime = _StealthAsyncRuntime()

        async def hang() -> None:
            await asyncio.Event().wait()

        async def recover() -> str:
            return "ok"

        with self.assertRaisesRegex(TimeoutError, "runtime timed out"):
            runtime.run(hang, timeout_seconds=0.05)
        self.assertEqual(runtime.run(recover, timeout_seconds=1), "ok")
        runtime.shutdown()

    def test_nodriver_skips_screenshot_when_caller_only_needs_dom(self) -> None:
        StealthBrowserCrawler._ensure_import_path()
        try:
            from stealth_browser.engines import Requirements
            from stealth_browser.engines.nodriver_engine import NodriverEngine
        except ModuleNotFoundError:
            self.skipTest("optional stealth-browser engine is not installed")

        calls: list[bool] = []

        async def fake_take_snapshot(
            url: str,
            *,
            viewport_width: int,
            viewport_height: int,
            actions: list[dict[str, object]] | None,
            capture_screenshot: bool,
        ) -> SimpleNamespace:
            self.assertIsNone(actions)
            calls.append(capture_screenshot)
            return SimpleNamespace(
                url=url,
                title="Example",
                screenshot_base64="",
                viewport={"width": viewport_width, "height": viewport_height},
                page={"width": viewport_width, "height": viewport_height},
                elements=[{"tag": "main"}],
            )

        with patch("stealth_browser.snapshot.take_snapshot", fake_take_snapshot):
            result = asyncio.run(
                NodriverEngine().snapshot(
                    "https://example.com/",
                    requirements=Requirements(needs_screenshot=False),
                )
            )

        self.assertEqual(calls, [False])
        self.assertEqual(result.screenshot_base64, "")

    def test_auto_interaction_uses_stealth_browser(self) -> None:
        actions = [{"kind": "fill", "selector": "#name", "value": "김쌍식"}]
        stealth_result = CrawlResult.build(
            url="https://example.com/results",
            crawler="stealth_browser",
            text="김쌍식",
        )
        with patch.object(
            StealthBrowserCrawler,
            "crawl_with_actions",
            return_value=stealth_result,
        ) as stealth:
            result = AutoCrawler(respect_robots=False).crawl_with_actions(
                "https://example.com/",
                actions,
            )

        stealth.assert_called_once_with("https://example.com/", actions)
        self.assertEqual(result.raw_payload["auto_decision"], "stealth_interaction")

    def test_stealth_coordinator_shares_host_cooldown(self) -> None:
        now = [0.0]
        waits: list[float] = []
        gate = PoliteRequestGate(
            PolitenessPolicy(
                base_delay_seconds=10.0,
                government_delay_seconds=15.0,
                jitter_min=1.0,
                jitter_max=1.0,
                respect_robots=False,
            ),
            clock=lambda: now[0],
            sleeper=lambda seconds: (waits.append(seconds), now.__setitem__(0, now[0] + seconds)),
            jitter=lambda _low, _high: 1.0,
        )
        coordinator = _StealthRequestCoordinator(
            max_pending=2,
            queue_wait_seconds=1,
            recycle_after_requests=0,
            max_pid_threads=0,
            max_chrome_processes=0,
            cooldown_seconds=10,
            government_cooldown_seconds=15,
            block_cooldown_seconds=300,
            gate=gate,
        )

        def operation() -> CrawlResult:
            return CrawlResult.build(
                url="https://www.sanghun.go.kr/nation/nationMain.do",
                crawler="stealth_browser",
                text="상훈 검색 결과",
            )

        with patch("core.crawlers.crawl_result_has_block_signal", return_value=False):
            coordinator.run("https://www.sanghun.go.kr/nation/nationMain.do", operation)
            coordinator.run("https://www.sanghun.go.kr/nation/nationMain.do", operation)

        self.assertEqual(waits, [15.0])

    def test_stealth_coordinator_extends_cooldown_on_block(self) -> None:
        now = [0.0]
        waits: list[float] = []
        gate = PoliteRequestGate(
            PolitenessPolicy(
                base_delay_seconds=10.0,
                government_delay_seconds=15.0,
                max_delay_seconds=300.0,
                jitter_min=1.0,
                jitter_max=1.0,
                cooldown_seconds=300.0,
                respect_robots=False,
            ),
            clock=lambda: now[0],
            sleeper=lambda seconds: (waits.append(seconds), now.__setitem__(0, now[0] + seconds)),
            jitter=lambda _low, _high: 1.0,
        )
        coordinator = _StealthRequestCoordinator(
            max_pending=2,
            queue_wait_seconds=1,
            recycle_after_requests=0,
            max_pid_threads=0,
            max_chrome_processes=0,
            cooldown_seconds=10,
            government_cooldown_seconds=15,
            block_cooldown_seconds=300,
            gate=gate,
        )

        def operation() -> CrawlResult:
            return CrawlResult.build(
                url="https://example.com/",
                crawler="stealth_browser",
                text="response",
            )

        with patch("core.crawlers.crawl_result_has_block_signal", side_effect=[True, False]):
            coordinator.run("https://example.com/", operation)
            coordinator.run("https://example.com/", operation)

        self.assertEqual(waits, [300.0])

    def test_stealth_coordinator_emits_proxy_cooldown_review_once(self) -> None:
        coordinator = _StealthRequestCoordinator(
            max_pending=2,
            queue_wait_seconds=1,
            recycle_after_requests=0,
            max_pid_threads=0,
            max_chrome_processes=0,
            cooldown_seconds=0,
            government_cooldown_seconds=0,
            block_cooldown_seconds=300,
        )
        operation = lambda: CrawlResult.build(
            url="https://example.com/",
            crawler="stealth_browser",
            text="response",
        )
        env = {
            "PROXIES_ENABLED": "true",
            "PROXIES_JSON": '{"credentials":[{"user":"u","pass":"p"}],"endpoints":[{"host":"proxy","port":8080}]}',
        }
        with (
            patch.dict("os.environ", env),
            patch("core.crawlers.crawl_result_has_block_signal", return_value=False),
            patch("core.crawlers.record_api_usage") as usage,
        ):
            coordinator.run("https://example.com/", operation)
            coordinator.run("https://example.org/", operation)

        usage.assert_called_once()
        self.assertEqual(usage.call_args.args[:2], ("crawler_stealth_browser", "proxy_cooldown_review_required"))

    def test_stealth_coordinator_waits_before_taking_a_queue_slot(self) -> None:
        pending_during_wait: list[int] = []
        coordinator = _StealthRequestCoordinator(
            max_pending=2,
            queue_wait_seconds=1,
            recycle_after_requests=0,
            max_pid_threads=0,
            max_chrome_processes=0,
            cooldown_seconds=10,
            government_cooldown_seconds=15,
            block_cooldown_seconds=300,
        )
        now = [0.0]

        def sleeper(seconds: float) -> None:
            # A slot held during the cooldown is the bug this guards against.
            pending_during_wait.append(coordinator.max_pending - coordinator._pending._value)
            now[0] += seconds

        coordinator._gate = PoliteRequestGate(
            PolitenessPolicy(
                base_delay_seconds=10.0,
                government_delay_seconds=15.0,
                jitter_min=1.0,
                jitter_max=1.0,
                respect_robots=False,
            ),
            clock=lambda: now[0],
            sleeper=sleeper,
            jitter=lambda _low, _high: 1.0,
        )
        operation = lambda: CrawlResult.build(
            url="https://www.sanghun.go.kr/honor/honorPeople.do",
            crawler="stealth_browser",
            text="ok",
        )

        with patch("core.crawlers.crawl_result_has_block_signal", return_value=False):
            coordinator.run("https://www.sanghun.go.kr/honor/honorPeople.do", operation)
            coordinator.run("https://www.sanghun.go.kr/honor/honorPeople.do", operation)

        self.assertEqual(pending_during_wait, [0])

    def test_stealth_coordinator_returns_slot_reservation_when_queue_is_full(self) -> None:
        coordinator = _StealthRequestCoordinator(
            max_pending=1,
            queue_wait_seconds=0.01,
            recycle_after_requests=0,
            max_pid_threads=0,
            max_chrome_processes=0,
            cooldown_seconds=10,
            government_cooldown_seconds=15,
            block_cooldown_seconds=300,
        )
        started = threading.Event()
        release = threading.Event()

        def slow_operation() -> CrawlResult:
            started.set()
            release.wait(timeout=1)
            return CrawlResult.build(url="https://example.com/", crawler="stealth_browser", text="ok")

        thread = threading.Thread(target=lambda: coordinator.run("https://example.com/", slow_operation))
        with (
            patch("core.crawlers.crawl_result_has_block_signal", return_value=False),
            patch("core.crawlers.record_api_usage"),
        ):
            thread.start()
            self.assertTrue(started.wait(timeout=1))
            with self.assertRaisesRegex(SearchAgentError, "queue is full"):
                coordinator.run(
                    "https://example.org/",
                    lambda: CrawlResult.build(url="https://example.org/", crawler="stealth_browser", text="ok"),
                )
            rejected_host = coordinator._gate.host_report()["example.org"]
            release.set()
            thread.join(timeout=1)

        # A rejected request never reached example.org, so it must not push that
        # host's timeline forward for the requests that follow it.
        self.assertEqual(rejected_host["next_allowed_at"], 0.0)

    def test_stealth_coordinator_skips_host_penalty_for_local_runtime_failure(self) -> None:
        now = [0.0]
        coordinator = _StealthRequestCoordinator(
            max_pending=2,
            queue_wait_seconds=1,
            recycle_after_requests=0,
            max_pid_threads=0,
            max_chrome_processes=0,
            cooldown_seconds=10,
            government_cooldown_seconds=15,
            block_cooldown_seconds=300,
        )
        coordinator._gate = PoliteRequestGate(
            PolitenessPolicy(
                base_delay_seconds=10.0,
                government_delay_seconds=15.0,
                max_delay_seconds=300.0,
                jitter_min=1.0,
                jitter_max=1.0,
                respect_robots=False,
            ),
            clock=lambda: now[0],
            sleeper=lambda seconds: now.__setitem__(0, now[0] + seconds),
            jitter=lambda _low, _high: 1.0,
        )

        def local_failure() -> CrawlResult:
            raise TimeoutError("stealth-browser runtime timed out after 90s")

        with self.assertRaises(TimeoutError):
            coordinator.run("https://www.sanghun.go.kr/honor/honorPeople.do", local_failure)

        report = coordinator._gate.host_report()["www.sanghun.go.kr"]
        # 15s host spacing, not the 30s penalty floor meant for remote failures.
        self.assertEqual(report["last_delay_seconds"], 15.0)
        self.assertTrue(report["events"][-1]["local_failure"])

    def test_stealth_coordinator_keeps_host_penalty_for_remote_failure(self) -> None:
        now = [0.0]
        coordinator = _StealthRequestCoordinator(
            max_pending=2,
            queue_wait_seconds=1,
            recycle_after_requests=0,
            max_pid_threads=0,
            max_chrome_processes=0,
            cooldown_seconds=10,
            government_cooldown_seconds=15,
            block_cooldown_seconds=300,
        )
        coordinator._gate = PoliteRequestGate(
            PolitenessPolicy(
                base_delay_seconds=10.0,
                government_delay_seconds=15.0,
                max_delay_seconds=300.0,
                jitter_min=1.0,
                jitter_max=1.0,
                respect_robots=False,
            ),
            clock=lambda: now[0],
            sleeper=lambda seconds: now.__setitem__(0, now[0] + seconds),
            jitter=lambda _low, _high: 1.0,
        )

        def remote_failure() -> CrawlResult:
            raise httpx.ConnectError("connection reset by peer")

        with self.assertRaises(httpx.ConnectError):
            coordinator.run("https://www.sanghun.go.kr/honor/honorPeople.do", remote_failure)

        report = coordinator._gate.host_report()["www.sanghun.go.kr"]
        self.assertEqual(report["last_delay_seconds"], 30.0)
        self.assertFalse(report["events"][-1]["local_failure"])

    def test_stealth_coordinator_bounds_pending_requests(self) -> None:
        coordinator = _StealthRequestCoordinator(
            max_pending=1,
            queue_wait_seconds=0.01,
            recycle_after_requests=0,
            max_pid_threads=0,
            max_chrome_processes=0,
            cooldown_seconds=0,
            government_cooldown_seconds=0,
            block_cooldown_seconds=300,
        )
        started = threading.Event()
        release = threading.Event()

        def slow_operation() -> CrawlResult:
            started.set()
            release.wait(timeout=1)
            return CrawlResult.build(url="https://example.com/", crawler="stealth_browser", text="ok")

        thread = threading.Thread(
            target=lambda: coordinator.run("https://example.com/", slow_operation),
        )
        with (
            patch("core.crawlers.crawl_result_has_block_signal", return_value=False),
            patch("core.crawlers.record_api_usage"),
        ):
            thread.start()
            self.assertTrue(started.wait(timeout=1))
            with self.assertRaisesRegex(SearchAgentError, "queue is full"):
                coordinator.run(
                    "https://example.org/",
                    lambda: CrawlResult.build(
                        url="https://example.org/",
                        crawler="stealth_browser",
                        text="ok",
                    ),
                )
            release.set()
            thread.join(timeout=1)

        self.assertFalse(thread.is_alive())

    def test_stealth_coordinator_recycles_after_request_budget(self) -> None:
        coordinator = _StealthRequestCoordinator(
            max_pending=1,
            queue_wait_seconds=1,
            recycle_after_requests=2,
            max_pid_threads=9999,
            max_chrome_processes=9999,
            cooldown_seconds=0,
            government_cooldown_seconds=0,
            block_cooldown_seconds=300,
        )
        operation = lambda: CrawlResult.build(url="https://example.com/", crawler="stealth_browser", text="ok")

        with (
            patch("core.crawlers.crawl_result_has_block_signal", return_value=False),
            patch("core.crawlers._container_pid_threads", return_value=10),
            patch("core.crawlers._chrome_process_count", return_value=0),
            patch("core.crawlers.shutdown_stealth_browser_runtime") as shutdown,
            patch("core.crawlers.record_api_usage") as usage,
        ):
            coordinator.run("https://example.com/", operation)
            coordinator.run("https://example.org/", operation)

        shutdown.assert_called_once()
        usage.assert_called_once()
        self.assertEqual(usage.call_args.args[:2], ("crawler_stealth_browser", "pid_recycle"))
        self.assertEqual(usage.call_args.kwargs["metadata"]["reason"], "request_budget_reached")

    def test_stealth_coordinator_recycles_on_pid_thread_budget(self) -> None:
        coordinator = _StealthRequestCoordinator(
            max_pending=1,
            queue_wait_seconds=1,
            recycle_after_requests=0,
            max_pid_threads=100,
            max_chrome_processes=9999,
            cooldown_seconds=0,
            government_cooldown_seconds=0,
            block_cooldown_seconds=300,
        )
        operation = lambda: CrawlResult.build(url="https://example.com/", crawler="stealth_browser", text="ok")

        with (
            patch("core.crawlers.crawl_result_has_block_signal", return_value=False),
            patch("core.crawlers._container_pid_threads", return_value=101),
            patch("core.crawlers._chrome_process_count", return_value=0),
            patch("core.crawlers.shutdown_stealth_browser_runtime") as shutdown,
            patch("core.crawlers.record_api_usage") as usage,
        ):
            coordinator.run("https://example.com/", operation)

        shutdown.assert_called_once()
        self.assertEqual(usage.call_args.kwargs["metadata"]["reason"], "pid_thread_budget_exceeded")

    def test_stealth_coordinator_kills_chrome_left_after_recycle(self) -> None:
        coordinator = _StealthRequestCoordinator(
            max_pending=1,
            queue_wait_seconds=1,
            recycle_after_requests=1,
            max_pid_threads=9999,
            max_chrome_processes=9999,
            cooldown_seconds=0,
            government_cooldown_seconds=0,
            block_cooldown_seconds=300,
        )
        operation = lambda: CrawlResult.build(
            url="https://example.com/",
            crawler="stealth_browser",
            text="ok",
        )

        with (
            patch("core.crawlers.crawl_result_has_block_signal", return_value=False),
            patch("core.crawlers._container_pid_threads", return_value=10),
            patch("core.crawlers._chrome_process_count", return_value=1),
            patch("core.crawlers._terminate_stealth_chrome_processes", return_value=0) as terminate,
            patch("core.crawlers.shutdown_stealth_browser_runtime"),
            patch("core.crawlers.record_api_usage"),
        ):
            coordinator.run("https://example.com/", operation)

        terminate.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
