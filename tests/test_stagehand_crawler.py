from __future__ import annotations

import asyncio
import importlib.util
import os
import shlex
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core.crawlers import (
    AutoCrawler,
    PlaywrightStealthCrawler,
    RobotsDeniedError,
    StagehandCrawler,
    StaticSoupCrawler,
    StealthBrowserCrawler,
    create_crawler,
)
from core.politeness import PoliteRequestGate, RobotsInfo
from core.registry import available_crawlers
from core.search import MissingCredentialError
from core.tools import available_crawler_tools


def load_dashboard_module():
    path = Path(__file__).resolve().parents[1] / "scripts" / "serve_crawl_dashboard.py"
    spec = importlib.util.spec_from_file_location("serve_crawl_dashboard", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def fake_stagehand_module(calls: list[tuple[str, object]], *, final_url: str = "https://example.com/final",
                          status: int = 200) -> types.ModuleType:
    module = types.ModuleType("stagehand")

    class FakeUsage:
        input_tokens = 11
        output_tokens = 7
        reasoning_tokens = 0
        cached_input_tokens = 0
        inference_time_ms = 3

    class FakePage:
        async def goto(self, url: str, **kwargs: object) -> SimpleNamespace:
            calls.append(("page.goto", url))
            return SimpleNamespace(status=status, headers={"Retry-After": "120"})

        async def title(self) -> str:
            return "Fake Stagehand Title"

        async def content(self) -> str:
            return "<html><body>stagehand raw body</body></html>"

        async def url(self) -> str:
            calls.append(("page.url", None))
            return final_url

        async def screenshot(self, path: str | None = None) -> None:
            calls.append(("page.screenshot", path))
            Path(path).write_bytes(b"fakepng")

    class FakeContext:
        async def active_page(self) -> FakePage:
            calls.append(("context.active_page", None))
            return FakePage()

        async def pages(self) -> list[FakePage]:
            return [FakePage()]

    class FakeBrowser:
        def __init__(self) -> None:
            self.context = FakeContext()

        async def close(self) -> None:
            calls.append(("browser.close", None))

    class FakeStagehand:
        @classmethod
        async def create(cls, **kwargs: object) -> "FakeStagehand":
            calls.append(("Stagehand.create", kwargs))
            return cls()

        async def extract(self, instruction: str, schema: object = None, **kwargs: object) -> SimpleNamespace:
            calls.append(("stagehand.extract", instruction))

            class FakeExtractionData:
                extraction = "extracted stagehand body"

                def model_dump(self) -> dict[str, object]:
                    return {"extraction": self.extraction}

            return SimpleNamespace(
                data=FakeExtractionData(),
                metadata=SimpleNamespace(usage=FakeUsage()),
            )

        async def close(self) -> None:
            calls.append(("stagehand.close", None))

    async def fake_local_launch(headless: bool = True, **kwargs: object) -> FakeBrowser:
        calls.append(("local_browser.launch", headless))
        return FakeBrowser()

    async def fake_browserbase_launch(api_key: str | None = None, **kwargs: object) -> FakeBrowser:
        calls.append(("browserbase.launch", api_key))
        return FakeBrowser()

    module.Stagehand = FakeStagehand
    module.local_browser = SimpleNamespace(launch=fake_local_launch)
    module.browserbase = SimpleNamespace(launch=fake_browserbase_launch)
    return module


async def _string_extract(self: object, instruction: str, schema: object = None, **kwargs: object) -> SimpleNamespace:
    return SimpleNamespace(data="plain extracted text", metadata=None)


class StagehandCrawlerTest(unittest.TestCase):
    def setUp(self) -> None:
        env = patch.dict(os.environ, {"STAGEHAND_PYTHON": "", "STAGEHAND_DOM_ONLY": "false"})
        env.start()
        self.addCleanup(env.stop)

    def test_browser_error_page_fails_before_model_extraction(self) -> None:
        calls: list[tuple[str, object]] = []
        fake = fake_stagehand_module(calls, final_url="chrome-error://chromewebdata/")
        with patch.dict(sys.modules, {"stagehand": fake}), patch("core.crawlers.record_api_usage"):
            result = StagehandCrawler(instruction="extract", model_api_key="test", respect_robots=False).crawl(
                "https://example.com/article"
            )
        self.assertTrue(result.error)
        self.assertFalse(any(name == "stagehand.extract" for name, _ in calls))

    def test_http_error_does_not_call_the_model(self) -> None:
        calls: list[tuple[str, object]] = []
        fake = fake_stagehand_module(calls, status=429)
        with patch.dict(sys.modules, {"stagehand": fake}), patch("core.crawlers.record_api_usage") as usage:
            result = StagehandCrawler(instruction="extract", model_api_key="test", respect_robots=False).crawl(
                "https://example.com/article"
            )
        self.assertEqual(result.status_code, 429)
        self.assertEqual(result.raw_payload["llm_calls"], 0)
        self.assertFalse(any(name == "stagehand.extract" for name, _ in calls))
        self.assertFalse(usage.call_args.kwargs["ok"])
        self.assertEqual(usage.call_args.kwargs["result_count"], 0)

    def test_worker_passes_retry_after_to_parent_gate(self) -> None:
        # A real child process uses a fake SDK; no network or model is involved.
        with tempfile.TemporaryDirectory() as tmp:
            module = Path(tmp) / "stagehand.py"
            module.write_text('''from types import SimpleNamespace
class Page:
    async def goto(self, url, **kwargs):
        return SimpleNamespace(status=429, headers={"Retry-After": "120", "Set-Cookie": "private"})
    async def title(self): return "rate limited"
    async def content(self): return "<html><body>rate limited</body></html>"
    async def url(self): return "https://example.com/final"
class Browser:
    context = SimpleNamespace(active_page=lambda: page())
    async def close(self): pass
async def page(): return Page()
async def launch(**kwargs): return Browser()
local_browser = SimpleNamespace(launch=launch)
class Stagehand:
    @classmethod
    async def create(cls, **kwargs): return cls()
    async def close(self): pass
''')
            python = Path(tmp) / "python-wrapper"
            python.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n")
            python.chmod(0o755)
            gate = MagicMock(spec=PoliteRequestGate)
            gate.assert_allowed.return_value = RobotsInfo(allowed=True)
            gate.latest_event_for.return_value = {}
            env = {"STAGEHAND_PYTHON": str(python), "PYTHONPATH": tmp, "WEB_SEARCH_USAGE_DISABLED": "1"}
            with patch.dict(os.environ, env), patch("core.crawlers.record_api_usage"):
                result = StagehandCrawler(dom_only=True, polite_gate=gate, timeout_seconds=10).crawl(
                    "https://example.com/article"
                )
        self.assertIsNone(result.error)
        self.assertEqual(result.status_code, 429)
        gate.record_response.assert_called_once_with("https://example.com/final", 429, {"Retry-After": "120"})
        self.assertNotIn("private", str(result.raw_payload))

    def test_dom_mode_never_extracts_or_requires_model_credentials(self) -> None:
        calls = []
        module = fake_stagehand_module(calls)
        with patch.dict("sys.modules", {"stagehand": module}), patch("core.crawlers.secret_for_env", return_value=None), patch("core.crawlers.record_api_usage"):
            result = StagehandCrawler(dom_only=True, respect_robots=False).crawl("https://example.com/article")
        self.assertIsNone(result.error)
        self.assertEqual(result.raw_payload["llm_calls"], 0)
        self.assertIn("stagehand raw body", result.text)
        self.assertFalse(any(name == "stagehand.extract" for name, _ in calls))

    def test_stagehand_html_falls_back_to_navigation_response(self) -> None:
        async def response_text() -> str:
            return "<html><body>response body</body></html>"

        html = asyncio.run(
            StagehandCrawler._page_html(
                SimpleNamespace(),
                SimpleNamespace(text=response_text),
            )
        )
        self.assertEqual(html, "<html><body>response body</body></html>")

    def test_stagehand_is_explicit_opt_in_crawler(self) -> None:
        crawler = create_crawler("stagehand", respect_robots=False)
        self.assertEqual(crawler.name, "stagehand")
        crawlers = {item["crawler"]: item for item in available_crawlers()}
        self.assertEqual(crawlers["stagehand"]["engine_type"], "local_direct_stagehand")
        self.assertTrue(crawlers["stagehand"]["obeys_robots"])
        tools = {item["name"] for item in available_crawler_tools("browser")}
        self.assertIn("web_search_stagehand_crawl", tools)

    def test_stagehand_crawl_uses_fake_module_and_instruction(self) -> None:
        calls: list[tuple[str, object]] = []
        fake = fake_stagehand_module(calls)
        env = {
            "STAGEHAND_MODEL_API_KEY": "test-model-key",
            "WEB_SEARCH_USAGE_DISABLED": "1",
        }
        with tempfile.TemporaryDirectory() as tmp:
            env["WEB_SEARCH_BOT_DETECTION_DIR"] = str(Path(tmp) / "bot")
            with patch.dict("os.environ", env), patch.dict(sys.modules, {"stagehand": fake}):
                crawler = create_crawler(
                    "stagehand",
                    respect_robots=False,
                    stagehand_instruction="extract the main article text",
                )
                result = crawler.crawl("https://example.com/article")

        self.assertIsNone(result.error)
        self.assertEqual(result.crawler, "stagehand")
        self.assertEqual(result.url, "https://example.com/final")
        self.assertEqual(result.title, "Fake Stagehand Title")
        self.assertEqual(result.text, "extracted stagehand body")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.raw_payload["instruction"], "extract the main article text")
        self.assertEqual(result.raw_payload["requested_url"], "https://example.com/article")
        self.assertEqual(result.raw_payload["engine"], "local")
        self.assertEqual(result.raw_payload["extraction"], {"extraction": "extracted stagehand body"})
        self.assertEqual(result.raw_payload["llm_total_tokens"], 18)
        self.assertIn("politeness", result.raw_payload)

        call_names = [name for name, _ in calls]
        self.assertEqual(
            call_names,
            [
                "local_browser.launch",
                "Stagehand.create",
                "context.active_page",
                "page.goto",
                "page.url",
                "stagehand.extract",
                "stagehand.close",
                "browser.close",
            ],
        )
        create_kwargs = dict(calls)["Stagehand.create"]
        self.assertEqual(create_kwargs["model"], "openai/gpt-4o-mini")
        self.assertEqual(create_kwargs["model_api_key"], "test-model-key")
        self.assertEqual(dict(calls)["stagehand.extract"], "extract the main article text")

    def test_stagehand_records_final_response_headers_for_politeness(self) -> None:
        calls: list[tuple[str, object]] = []
        fake = fake_stagehand_module(calls)
        gate = MagicMock(spec=PoliteRequestGate)
        gate.assert_allowed.return_value = RobotsInfo(allowed=True)
        gate.latest_event_for.return_value = {}
        env = {
            "STAGEHAND_MODEL_API_KEY": "test-model-key",
            "WEB_SEARCH_USAGE_DISABLED": "1",
        }
        with tempfile.TemporaryDirectory() as tmp:
            env["WEB_SEARCH_BOT_DETECTION_DIR"] = str(Path(tmp) / "bot")
            with patch.dict("os.environ", env), patch.dict(sys.modules, {"stagehand": fake}):
                StagehandCrawler(respect_robots=True, polite_gate=gate).crawl("https://example.com/article")

        gate.record_response.assert_called_once_with(
            "https://example.com/final",
            200,
            {"Retry-After": "120"},
        )

    def test_stagehand_uses_default_instruction_when_omitted(self) -> None:
        calls: list[tuple[str, object]] = []
        fake = fake_stagehand_module(calls)
        env = {
            "STAGEHAND_MODEL_API_KEY": "test-model-key",
            "WEB_SEARCH_USAGE_DISABLED": "1",
        }
        with tempfile.TemporaryDirectory() as tmp:
            env["WEB_SEARCH_BOT_DETECTION_DIR"] = str(Path(tmp) / "bot")
            with patch.dict("os.environ", env), patch.dict(sys.modules, {"stagehand": fake}):
                result = create_crawler("stagehand", respect_robots=False).crawl("https://example.com/")

        self.assertIsNone(result.error)
        self.assertEqual(dict(calls)["stagehand.extract"], StagehandCrawler.default_instruction)
        self.assertEqual(result.raw_payload["instruction"], StagehandCrawler.default_instruction)

    def test_stagehand_extract_plain_string_data(self) -> None:
        calls: list[tuple[str, object]] = []
        fake = fake_stagehand_module(calls)
        env = {
            "STAGEHAND_MODEL_API_KEY": "test-model-key",
            "WEB_SEARCH_USAGE_DISABLED": "1",
        }
        with tempfile.TemporaryDirectory() as tmp:
            env["WEB_SEARCH_BOT_DETECTION_DIR"] = str(Path(tmp) / "bot")
            with patch.dict("os.environ", env), patch.dict(sys.modules, {"stagehand": fake}):
                with patch.object(fake.Stagehand, "extract", _string_extract):
                    result = create_crawler("stagehand", respect_robots=False).crawl("https://example.com/")

        self.assertIsNone(result.error)
        self.assertEqual(result.text, "plain extracted text")
        self.assertEqual(result.raw_payload["extraction"], {"extraction": "plain extracted text"})

    def test_stagehand_missing_package_returns_error_result(self) -> None:
        env = {
            "STAGEHAND_MODEL_API_KEY": "test-model-key",
            "WEB_SEARCH_USAGE_DISABLED": "1",
        }
        with tempfile.TemporaryDirectory() as tmp:
            env["WEB_SEARCH_BOT_DETECTION_DIR"] = str(Path(tmp) / "bot")
            with patch.dict("os.environ", env), patch.dict(sys.modules, {"stagehand": None}):
                result = StagehandCrawler(respect_robots=False).crawl("https://example.com/")

        self.assertIsNotNone(result.error)
        self.assertIn("stagehand", result.error or "")
        self.assertIn("[stagehand]", result.error or "")
        self.assertEqual(result.crawler, "stagehand")

    def test_stagehand_missing_model_key_raises_missing_credential(self) -> None:
        with patch("core.crawlers.secret_for_env", return_value=None):
            crawler = StagehandCrawler(respect_robots=False)
            with self.assertRaises(MissingCredentialError):
                crawler.crawl("https://example.com/")

    def test_stagehand_browserbase_mode_uses_browserbase_launch(self) -> None:
        calls: list[tuple[str, object]] = []
        fake = fake_stagehand_module(calls)

        def secret(name: str) -> str | None:
            return {"BROWSERBASE_API_KEY": "bb-key"}.get(name)

        env = {"WEB_SEARCH_USAGE_DISABLED": "1"}
        with tempfile.TemporaryDirectory() as tmp:
            env["WEB_SEARCH_BOT_DETECTION_DIR"] = str(Path(tmp) / "bot")
            with (
                patch.dict("os.environ", env),
                patch.dict(sys.modules, {"stagehand": fake}),
                patch("core.crawlers.secret_for_env", side_effect=secret),
            ):
                result = StagehandCrawler(respect_robots=False, use_browserbase=True).crawl("https://example.com/")

        self.assertIsNone(result.error)
        call_names = [name for name, _ in calls]
        self.assertIn("browserbase.launch", call_names)
        self.assertNotIn("local_browser.launch", call_names)
        self.assertEqual(dict(calls)["browserbase.launch"], "bb-key")
        create_kwargs = dict(calls)["Stagehand.create"]
        self.assertEqual(create_kwargs["api_key"], "bb-key")
        self.assertNotIn("model_api_key", create_kwargs)
        self.assertEqual(result.raw_payload["engine"], "browserbase")
        self.assertEqual(result.raw_payload["model"], "browserbase:auto")

    def test_stagehand_browserbase_honors_explicit_model(self) -> None:
        calls: list[tuple[str, object]] = []
        fake = fake_stagehand_module(calls)

        def secret(name: str) -> str | None:
            return {"BROWSERBASE_API_KEY": "bb-key", "OPENAI_API_KEY": "model-key"}.get(name)

        env = {"WEB_SEARCH_USAGE_DISABLED": "1", "STAGEHAND_MODEL": "openai/gpt-5.4-mini"}
        with tempfile.TemporaryDirectory() as tmp:
            env["WEB_SEARCH_BOT_DETECTION_DIR"] = str(Path(tmp) / "bot")
            with (
                patch.dict("os.environ", env),
                patch.dict(sys.modules, {"stagehand": fake}),
                patch("core.crawlers.secret_for_env", side_effect=secret),
            ):
                result = StagehandCrawler(respect_robots=False, use_browserbase=True).crawl("https://example.com/")

        create_kwargs = dict(calls)["Stagehand.create"]
        self.assertEqual(create_kwargs["model"], "openai/gpt-5.4-mini")
        self.assertEqual(create_kwargs["model_api_key"], "model-key")
        self.assertEqual(result.raw_payload["model"], "openai/gpt-5.4-mini")

    def test_stagehand_respects_robots_gate(self) -> None:
        with patch(
            "core.politeness.fetch_robots_info",
            return_value=RobotsInfo(allowed=False, error="robots.txt disallows"),
        ):
            with self.assertRaises(RobotsDeniedError):
                StagehandCrawler(respect_robots=True, model_api_key="k").crawl("https://example.com/")

    def test_stagehand_refuses_login_shaped_url(self) -> None:
        with self.assertRaises(RobotsDeniedError):
            StagehandCrawler(respect_robots=False, model_api_key="k").crawl("https://example.com/login")

    def test_stagehand_factory_ignores_instruction_for_other_crawlers(self) -> None:
        crawler = create_crawler("static", respect_robots=False, stagehand_instruction="unused")
        self.assertEqual(crawler.name, "static")
        auto = create_crawler("auto", respect_robots=False, stagehand_instruction="unused")
        self.assertEqual(auto.name, "auto")

    def test_auto_stops_before_stagehand_when_playwright_suffices(self) -> None:
        auto = AutoCrawler(respect_robots=False)
        usable_text = (
            "Example Domain presents a public reference page with a clear purpose and enough readable context. "
            "The article contains several distinct factual sentences for downstream extraction and evaluation. "
            "Its wording avoids repeated navigation labels, placeholder fragments, and empty JavaScript shells. "
            "A crawler can therefore preserve the title, main ideas, and supporting details without guessing."
        )
        static_result = SimpleNamespace(
            error=None,
            title="ok",
            text=usable_text,
            raw_payload={},
            status_code=200,
            html=None,
            markdown=None,
            crawler="static",
            url="https://example.com/",
        )
        with (
            patch("core.crawlers.StagehandCrawler") as stagehand_cls,
            patch.object(PlaywrightStealthCrawler, "crawl", return_value=static_result),
            patch.object(StealthBrowserCrawler, "crawl") as stealth,
        ):
            auto.crawl("https://example.com/")
        stagehand_cls.assert_not_called()
        stealth.assert_not_called()

    def test_cli_accepts_stagehand_and_instruction(self) -> None:
        from core.cli import build_parser

        parser = build_parser()
        args = parser.parse_args(
            [
                "crawl",
                "https://example.com/",
                "--crawler",
                "stagehand",
                "--instruction",
                "extract the main article text",
                "--local",
            ]
        )
        self.assertEqual(args.crawler, "stagehand")
        self.assertEqual(args.instruction, "extract the main article text")

        enrich_args = parser.parse_args(["enrich", "query", "--crawler", "stagehand"])
        self.assertEqual(enrich_args.crawler, "stagehand")

    def test_gateway_crawl_forwards_instruction(self) -> None:
        from core.gateway import gateway_crawl

        payloads: list[dict[str, object]] = []
        with patch("core.gateway.post_gateway", side_effect=lambda path, payload, **kw: payloads.append(payload) or {}):
            gateway_crawl(
                "https://example.com/",
                crawler="stagehand",
                instruction="extract the main article text",
            )
        self.assertEqual(payloads[0]["crawler"], "stagehand")
        self.assertEqual(payloads[0]["instruction"], "extract the main article text")

    def test_dashboard_accepts_stagehand_and_forwards_instruction(self) -> None:
        dashboard = load_dashboard_module()
        self.assertEqual(dashboard.CRAWL_ENDPOINTS["stagehand"], "stagehand")

        captured: list[str] = []

        class DummyHandler(dashboard.DashboardHandler):
            def __init__(self) -> None:
                pass

            def send_crawl_response(self, crawler_name: str, payload: dict[str, object], **kwargs: object) -> None:
                captured.append(crawler_name)

        DummyHandler().handle_crawl({"url": "https://example.com/", "crawler": "stagehand"})
        self.assertEqual(captured, ["stagehand"])

        options = DummyHandler().crawl_request_options(
            {"url": "https://example.com/", "instruction": "extract the main article text"}
        )
        self.assertEqual(options["instruction"], "extract the main article text")

        recorded: list[dict[str, object]] = []

        class FakeCrawler:
            def crawl(self, url: str) -> SimpleNamespace:
                return SimpleNamespace(url=url)

        def fake_create(name: str, **kwargs: object) -> FakeCrawler:
            recorded.append({"name": name, **kwargs})
            return FakeCrawler()

        with patch.object(dashboard, "create_crawler", side_effect=fake_create):
            DummyHandler().run_crawler_result("stagehand", options)
        self.assertEqual(recorded[0]["name"], "stagehand")
        self.assertEqual(recorded[0]["stagehand_instruction"], "extract the main article text")


if __name__ == "__main__":
    unittest.main()
