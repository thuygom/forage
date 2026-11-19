from __future__ import annotations

import importlib.util
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import Mock, patch, AsyncMock


def load_dashboard_module():
    path = Path(__file__).resolve().parents[1] / "scripts" / "serve_crawl_dashboard.py"
    spec = importlib.util.spec_from_file_location("serve_crawl_dashboard", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class DashboardApiRoutesTest(unittest.TestCase):
    def test_brand_only_request_uses_bounded_browser_capture_and_returns_assets(self):
        dashboard=load_dashboard_module()
        handler=dashboard.DashboardHandler.__new__(dashboard.DashboardHandler);handler.send_json=Mock()
        result=SimpleNamespace(url='https://example.org/',status_code=200,error=None,raw_payload={'brand_assets':[{'method':'browser_site_icon'}]})
        crawler=Mock();crawler.crawl.return_value=result
        with patch('core.brand_assets.validate_public_url',AsyncMock()), \
             patch('core.crawlers.ObservedCrawler',return_value=crawler),patch('core.crawlers.PlaywrightStealthCrawler') as create:
            handler.handle_crawl({'url':'https://example.org/','brand_assets_only':True})
            self.assertTrue(create.call_args.kwargs['respect_robots'])
            handler.handle_crawl({'url':'https://example.org/','brand_assets_only':True,'respect_robots':False})
            self.assertFalse(create.call_args.kwargs['respect_robots'])
        self.assertTrue(create.call_args.kwargs['capture_brand_assets'])
        self.assertEqual(handler.send_json.call_args.args[0]['result']['brand_assets'],result.raw_payload['brand_assets'])

    def test_rendered_navigation_keeps_safe_absolute_links_without_raw_html(self) -> None:
        dashboard = load_dashboard_module()
        result = SimpleNamespace(url="https://company.example/", html='<a href="/products">제품 소개</a><a href="/ir.pdf">IR</a><a href="javascript:bad()">제외</a><a href="https://user:pass@example.org">제외</a>')
        self.assertEqual(dashboard.crawl_page_links(result), [
            {"url":"https://company.example/products","text":"제품 소개"},
            {"url":"https://company.example/ir.pdf","text":"IR"}])

    @classmethod
    def setUpClass(cls) -> None:
        cls.dashboard = load_dashboard_module()

    def test_metrics_without_cleanup_worker_and_live_cleanup_on_cached_ledger(self) -> None:
        dashboard = self.dashboard
        ledger = ({"providers": []}, {"providers": []})
        handler = dashboard.DashboardHandler.__new__(dashboard.DashboardHandler)
        handler.path = "/metrics"
        handler.send_text = Mock()
        with patch.object(dashboard, "ledger_metrics_snapshot", return_value=ledger) as snapshot, \
             patch.object(dashboard, "safe_provider_rows", return_value=[{"provider": "serper", "ready": True}]):
            handler.do_GET()  # __new__ without a server attribute is supported too.
            self.assertIn('web_search_agent_provider_ready{provider="serper"} 1', handler.send_text.call_args.args[0])
            for server in (None, SimpleNamespace(), SimpleNamespace(memory_cleanup=None)):
                handler.server = server
                handler.do_GET()
                self.assertIn('web_search_agent_provider_ready{provider="serper"} 1', handler.send_text.call_args.args[0])
            cleanup = Mock()
            cleanup.render_metrics.side_effect = ["cleanup-live-1\n", "cleanup-live-2\n"]
            handler.server = SimpleNamespace(memory_cleanup=cleanup)
            handler.do_GET()
            self.assertTrue(handler.send_text.call_args.args[0].endswith("cleanup-live-1\n"))
            handler.do_GET()
            self.assertTrue(handler.send_text.call_args.args[0].endswith("cleanup-live-2\n"))
            self.assertEqual(cleanup.render_metrics.call_count, 2)
            self.assertEqual(snapshot.call_count, 6)

    def test_grouped_search_provider_resolution(self) -> None:
        self.assertEqual(
            self.dashboard.search_provider_for_endpoint("naver", {"type": "web"}),
            "naver_web",
        )
        self.assertEqual(
            self.dashboard.search_provider_for_endpoint("naver", {"vertical": "news"}),
            "naver_news",
        )
        with self.assertRaisesRegex(ValueError, "unsupported naver search provider/type"):
            self.dashboard.search_provider_for_endpoint("naver", {}, "book")
        self.assertEqual(
            self.dashboard.search_provider_for_endpoint("google", {}),
            "serper",
        )
        self.assertEqual(
            self.dashboard.search_provider_for_endpoint("google", {"provider": "serper"}),
            "serper",
        )
        self.assertEqual(
            self.dashboard.search_provider_for_endpoint("youtube", {}),
            "youtube",
        )
        self.assertEqual(
            self.dashboard.search_provider_for_endpoint("watercrawl", {}),
            "watercrawl_search",
        )

    def test_crawl_endpoint_surface(self) -> None:
        self.assertEqual(self.dashboard.CRAWL_ENDPOINTS["playwright"], "playwright")
        self.assertEqual(self.dashboard.CRAWL_ENDPOINTS["firecrawl"], "firecrawl")
        self.assertEqual(self.dashboard.CRAWL_ENDPOINTS["watercrawl"], "watercrawl")
        self.assertEqual(self.dashboard.CRAWL_ENDPOINTS["stealth-browser"], "stealth_browser")
        self.assertEqual(self.dashboard.CRAWL_ENDPOINTS["playwright-stealth"], "playwright_stealth")
        self.assertEqual(self.dashboard.CRAWL_ENDPOINTS["linkedin"], "apify_linkedin")
        self.assertIn("playwright_firecrawl", self.dashboard.FALLBACK_CRAWL_ENDPOINTS)

    def test_crawl_payload_and_dashboard_expose_primary_image(self) -> None:
        class Result:
            def to_dict(self) -> dict[str, object]:
                return {
                    "text": "body",
                    "html": "<main>body</main>",
                    "screenshot_path": "/tmp/page.png",
                    "image_urls": ["https://example.com/hero.jpg", "https://example.com/other.jpg"],
                }

        payload = self.dashboard.crawl_result_payload(Result())
        self.assertEqual(payload["thumb_urls"], ["https://example.com/hero.jpg", "https://example.com/other.jpg"])
        self.assertEqual(payload["primary_thumb_url"], "https://example.com/hero.jpg")
        self.assertNotIn("image_urls", payload)
        self.assertNotIn("image_selection_method", payload)
        self.assertNotIn("image_delivery", payload)
        self.assertNotIn("html", payload)
        self.assertNotIn("screenshot_path", payload)
        self.assertIn("postJSON('/dashboard/api/crawl'", self.dashboard.INDEX_HTML)
        self.assertIn("result.primary_thumb_url", self.dashboard.INDEX_HTML)
        self.assertIn("result crawl-result", self.dashboard.INDEX_HTML)

    def test_attachment_link_response_matches_writing_attachment_shape(self) -> None:
        class Result:
            url = "https://example.com/article"
            crawler = "stealth_browser"
            error = None
            status_code = 200

            def to_dict(self) -> dict[str, object]:
                return {
                    "url": self.url,
                    "canonical_url": self.url,
                    "crawler": self.crawler,
                    "title": "Example article",
                    "text": "Crawled body",
                    "status_code": self.status_code,
                    "retrieved_at": "2026-08-05T12:00:00+00:00",
                    "raw_payload": {"auto_decision": "stealth_after_static"},
                    "html": "<main>Crawled body</main>",
                    "screenshot_path": None,
                    "error": self.error,
                    "image_urls": [],
                }

        response = self.dashboard.attachment_link_response(Result())

        self.assertEqual(response["endpoint"], "/v1/complete/attachmentLink")
        self.assertEqual(response["resolved_crawler"], "stealth_browser")
        self.assertEqual(response["auto_decision"], "stealth_after_static")
        self.assertEqual(
            response["attachments"],
            [{"file_name": "Example article.html", "mime_type": "text/html", "parsed_text": "Crawled body"}],
        )
        self.assertNotIn("html", response)
        self.assertNotIn("text", response)

    def test_scrap_endpoint_surface(self) -> None:
        self.assertIsNone(self.dashboard.SCRAP_ENDPOINT_CATEGORIES["/api/scrap/person-evidence"])
        self.assertEqual(self.dashboard.SCRAP_ENDPOINT_CATEGORIES["/api/scrap/books"], ("books",))
        self.assertEqual(self.dashboard.SCRAP_ENDPOINT_CATEGORIES["/api/scrap/publications"], ("publications",))
        self.assertEqual(self.dashboard.SCRAP_ENDPOINT_CATEGORIES["/api/scrap/honors"], ("awards",))
        self.assertEqual(self.dashboard.SCRAP_ENDPOINT_CATEGORIES["/api/scrap/awards"], ("awards", "institutions"))
        self.assertEqual(self.dashboard.SCRAP_ENDPOINT_CATEGORIES["/api/scrap/institutions"], ("institutions",))
        self.assertEqual(self.dashboard.SCRAP_ENDPOINT_CATEGORIES["/api/scrap/career"], ("career",))
        self.assertEqual(self.dashboard.SCRAP_ENDPOINT_CATEGORIES["/api/find/honors"], ("awards",))
        self.assertEqual(self.dashboard.SCRAP_ENDPOINT_CATEGORIES["/api/find/books"], ("books",))

    def test_docs_expose_honors_scrap_endpoint(self) -> None:
        self.assertIn("/api/scrap/honors", self.dashboard.DOCS_HTML)
        self.assertIn("대한민국 상훈", self.dashboard.DOCS_HTML)
        self.assertIn("훈장/포장/표창", self.dashboard.DOCS_HTML)

    def test_docs_compare_old_and_new_crawl_responses(self) -> None:
        html = self.dashboard.DOCS_HTML
        for text in (
            "변경 전 response",
            "변경 후 response (2026-07-28)",
            '"screenshot_path": null',
            '"response_mode": "api"',
            '"thumb_urls"',
            '"primary_thumb_url"',
        ):
            self.assertIn(text, html)
        self.assertNotIn('"image_delivery": "remote_url"', html)
        self.assertNotIn('"image_selection_method"', html)

    def test_root_dashboard_exposes_noteapp_complete_tester(self) -> None:
        html = self.dashboard.INDEX_HTML
        for text in (
            "tabNoteApp",
            "noteappForm",
            "completePath",
            "completePayload",
            "Run NoteApp",
            "renderComplete",
            "postJSON(path, payload)",
            "/v1/complete/news",
            "/v1/complete/publication",
            "/v1/complete/award",
            "/v1/complete/social",
            "/v1/complete/profile",
            "/v1/complete/company-homepage",
        ):
            self.assertIn(text, html)

    def test_docs_expose_endpoint_card_testers_with_search_and_evaluation_keywords(self) -> None:
        html = self.dashboard.DOCS_HTML

        for endpoint in (
            "/api/search",
            "/api/search/naver",
            "/api/search/google",
            "/api/search/youtube",
            "/api/search/watercrawl",
            "/v1/complete/news",
            "/v1/complete/publication",
            "/v1/complete/award",
            "/v1/complete/social",
            "/v1/complete/profile",
            "/v1/complete/company-homepage",
            "/api/scrap/person-evidence",
            "/api/scrap/honors",
            "/api/find/linkedin",
            "/api/crawl",
            "/api/crawl/playwright",
            "/api/crawl/playwright-stealth",
            "/api/crawl/firecrawl",
            "/api/crawl/watercrawl",
            "/api/crawl/stealth-browser",
            "/api/crawl/playwright-firecrawl",
            "/api/crawl/linkedin",
        ):
            self.assertIn(endpoint, html)

        for text in (
            "Endpoint Testers",
            "Search keywords",
            "Evaluation keywords",
            "buildPayloadFromTester",
            "buildSearchQueryFromFields",
            "endpointList",
            "endpointTester",
            "search-field-list",
            "data-search-index",
            "search-query-preview",
            "payload-json",
            "contract",
            "endpoint-line",
            "Request body",
            "Response shape",
            "이름",
            "영문명",
            "직책",
            "부서",
            "이메일",
            "전화번호",
            "회사명",
            "사업자번호",
            "법인번호",
            "대표자",
            "설립일",
            "상장여부",
            "업종",
            "특허/인증",
            "주소",
            "주요제품/서비스",
            "홈페이지",
            "Direct URL",
            "Fallback crawler",
        ):
            self.assertIn(text, html)

        for snippet in (
            "{group: 'NoteApp', title: 'News Complete', path: '/v1/complete/news', family: 'noteapp'}",
            "{group: 'NoteApp', title: 'Publication Complete', path: '/v1/complete/publication', family: 'noteapp'}",
            "{group: 'NoteApp', title: 'Award Complete', path: '/v1/complete/award', family: 'noteapp'}",
            "{group: 'NoteApp', title: 'Social Complete', path: '/v1/complete/social', family: 'noteapp'}",
            "{group: 'NoteApp', title: 'Profile Complete', path: '/v1/complete/profile', family: 'noteapp'}",
            "{group: 'NoteApp', title: 'Company Homepage Complete', path: '/v1/complete/company-homepage', family: 'noteapp'}",
            "if (config.family === 'noteapp')",
            "addIf(payload, 'fallback_crawler'",
        ):
            self.assertIn(snippet, html)

        self.assertNotIn("apiTesterEndpoint", html)
        self.assertNotIn("linkedinFinderEndpoint", html)
        self.assertNotIn("personEvidenceEndpoint", html)
        self.assertNotIn("search-keywords", html)
        self.assertNotIn("endpointCards", html)
        self.assertNotIn("buildPayloadFromCard", html)
        self.assertIn(".split(/[,\\n]/)", html)
        self.assertNotIn(".split(/[,\n]/)", html)
        self.assertIn("Search, Crawl, Scrap 워크플로를 게이트웨이 형태로 제공하는 API 문서입니다.", html)
        self.assertIn("실제 검색어 생성에 사용할 필드를 선택하는 영역입니다.", html)
        self.assertIn("생성된 query가 이곳에 표시됩니다.", html)

    def test_legacy_linkedin_search_endpoint_routes_to_finder(self) -> None:
        calls: list[dict[str, object]] = []

        class Handler:
            def handle_linkedin_profile_finder(self, payload: dict[str, object]) -> None:
                calls.append(payload)

        payload = {"query": "김철수 샘플코프"}
        self.dashboard.DashboardHandler.handle_search_endpoint(Handler(), "/api/search/linkedin", payload)
        self.assertEqual(calls, [payload])

    def test_crawl_failed_rules(self) -> None:
        ok = type("Result", (), {"error": None, "status_code": 200, "text": "body"})()
        empty = type("Result", (), {"error": None, "status_code": 200, "text": ""})()
        bad_status = type("Result", (), {"error": None, "status_code": 500, "text": "body"})()
        errored = type("Result", (), {"error": "boom", "status_code": 200, "text": "body"})()

        self.assertFalse(self.dashboard.crawl_failed(ok))
        self.assertTrue(self.dashboard.crawl_failed(empty))
        self.assertTrue(self.dashboard.crawl_failed(bad_status))
        self.assertTrue(self.dashboard.crawl_failed(errored))

    def test_apply_llm_confidence_to_search_records_preserves_base_score(self) -> None:
        records = [
            {
                "result_id": "r1",
                "confidence": 0.35,
                "confidence_reason": "provider heuristic",
                "processing_status": "raw",
            }
        ]
        annotations = {
            "r1": {
                "status": "ok",
                "confidence": 0.82,
                "confidence_reason": "query and official URL match",
                "relation": "likely",
                "matched_signals": ["title"],
                "missing_or_uncertain": [],
            }
        }

        self.dashboard.apply_llm_confidence_to_search_records(records, annotations)
        self.dashboard.append_search_scores(records)

        self.assertEqual(records[0]["base_confidence"], 0.35)
        self.assertEqual(records[0]["confidence"], 0.82)
        self.assertEqual(records[0]["confidence_reason"], "query and official URL match")
        self.assertEqual(records[0]["processing_status"], "llm_scored")
        self.assertEqual(records[0]["llm_confidence"]["status"], "ok")
        self.assertEqual(list(records[0])[-1], "scores")
        self.assertEqual(records[0]["scores"]["confidence"], 0.82)
        self.assertEqual(records[0]["scores"]["base_confidence"], 0.35)
        self.assertEqual(records[0]["scores"]["llm_confidence"]["status"], "ok")

    def test_apply_entity_match_to_search_records_is_separate_from_confidence(self) -> None:
        records = [{"result_id": "r1", "confidence": 0.35}]
        annotations = {
            "r1": {
                "score": 0.77,
                "label": "likely_match",
                "method": "identity_match_formula_v2",
                "components": {},
                "signals": ["name_or_entity_phrase_match"],
                "risk_flags": [],
            }
        }

        self.dashboard.apply_entity_match_to_search_records(records, annotations)
        self.dashboard.append_search_scores(records)

        self.assertEqual(records[0]["confidence"], 0.35)
        self.assertEqual(records[0]["identity_match_score"], 0.77)
        self.assertEqual(records[0]["identity_match"]["label"], "likely_match")
        self.assertEqual(list(records[0])[-1], "scores")
        self.assertEqual(records[0]["scores"]["identity_match_score"], 0.77)
        self.assertEqual(records[0]["scores"]["identity_match"]["label"], "likely_match")

    def test_playwright_firecrawl_endpoint_falls_back_after_playwright_error(self) -> None:
        dashboard = self.dashboard

        class FakeResult:
            def __init__(self, crawler: str, *, error: str | None, text: str) -> None:
                self.url = "https://example.com/"
                self.crawler = crawler
                self.title = crawler
                self.text = text
                self.status_code = 200
                self.error = error

            def to_dict(self) -> dict[str, object]:
                return {
                    "url": self.url,
                    "canonical_url": self.url,
                    "crawler": self.crawler,
                    "title": self.title,
                    "text": self.text,
                    "status_code": self.status_code,
                    "retrieved_at": "2026-06-22T00:00:00+00:00",
                    "raw_payload": {},
                    "markdown": None,
                    "html": None,
                    "screenshot_path": None,
                    "error": self.error,
                }

        class DummyHandler(dashboard.DashboardHandler):
            def __init__(self) -> None:
                self.calls: list[str] = []
                self.response: dict[str, object] | None = None
                self.status: int | None = None

            def crawl_request_options(self, payload: dict[str, object]) -> dict[str, object]:
                return {"url": "https://example.com/"}

            def run_crawler_result(self, crawler_name: str, options: dict[str, object]) -> FakeResult:
                self.calls.append(crawler_name)
                if crawler_name == "playwright":
                    return FakeResult("playwright", error="render failed", text="")
                return FakeResult("firecrawl", error=None, text="fallback body")

            def send_json(self, payload: object, *, status: int = 200) -> None:
                self.response = payload
                self.status = status

        handler = DummyHandler()
        def fake_confidence(reference, items, *, enabled=True, usage_context=None):
            item_id = items[0]["item_id"]
            return (
                {"enabled": True, "status": "ok", "model": "test", "item_count": 1, "items_scored": 1},
                {
                    item_id: {
                        "status": "ok",
                        "confidence": 0.91,
                        "confidence_reason": "fallback content matches target",
                        "relation": "exact",
                        "matched_signals": ["text"],
                        "missing_or_uncertain": [],
                    }
                },
            )

        with (
            patch.object(dashboard, "record_api_usage", lambda *args, **kwargs: None),
            patch.object(dashboard, "evaluate_confidence_batch", fake_confidence),
        ):
            handler.send_playwright_firecrawl_response({}, endpoint="/api/crawl/playwright-firecrawl")

        self.assertEqual(handler.calls, ["playwright", "firecrawl"])
        self.assertEqual(handler.status, 200)
        self.assertIsNotNone(handler.response)
        assert handler.response is not None
        self.assertEqual(handler.response["crawler"], "playwright_firecrawl")
        self.assertEqual(handler.response["fallback_used"], True)
        self.assertEqual(handler.response["result"]["crawler"], "firecrawl")
        self.assertIn("identity_match_score", handler.response["result"])
        self.assertEqual(handler.response["identity_match"]["status"], "ok")
        self.assertEqual(handler.response["result"]["confidence"], 0.91)
        self.assertEqual(handler.response["llm_confidence"]["status"], "ok")
        self.assertEqual(list(handler.response["result"])[-1], "scores")
        self.assertEqual(handler.response["result"]["scores"]["confidence"], 0.91)
        self.assertEqual(handler.response["result"]["scores"]["identity_match_score"], handler.response["result"]["identity_match_score"])


    def test_plain_search_endpoint_does_not_score_or_call_llm(self) -> None:
        dashboard = self.dashboard

        class FakeRecord:
            def to_dict(self) -> dict[str, object]:
                return {
                    "result_id": "r1",
                    "source": "naver_web",
                    "source_type": "search_engine_result",
                    "title": "Jane Kim",
                    "url": "https://example.com/jane",
                    "snippet": "plain result",
                    "confidence": 0.35,
                    "confidence_reason": "provider heuristic",
                }

        class FakeClient:
            def search(self, *args: object, **kwargs: object) -> list[FakeRecord]:
                return [FakeRecord()]

        class DummyHandler(dashboard.DashboardHandler):
            def __init__(self) -> None:
                self.response: dict[str, object] | None = None

            def send_json(self, payload: object, *, status: int = 200) -> None:
                self.response = payload

        def fail_llm(*args: object, **kwargs: object) -> tuple[dict[str, object], dict[str, dict[str, object]]]:
            raise AssertionError("plain /api/search must not call LLM scoring")

        handler = DummyHandler()
        with (
            patch.object(dashboard, "create_search_client", return_value=FakeClient()),
            patch.object(dashboard, "evaluate_confidence_batch", fail_llm),
            patch.object(dashboard, "usage_snapshot_for_provider", return_value={}),
        ):
            handler.send_search_response("naver_web", {"query": "Jane Kim"})

        self.assertIsNotNone(handler.response)
        assert handler.response is not None
        self.assertNotIn("llm_confidence", handler.response)
        self.assertNotIn("identity_match", handler.response)
        self.assertNotIn("scores", handler.response["records"][0])


    def test_linkedin_search_endpoint_passes_school_filter(self) -> None:
        dashboard = self.dashboard
        captured: dict[str, object] = {}

        class FakeRecord:
            def to_dict(self) -> dict[str, object]:
                return {
                    "result_id": "r1",
                    "source": "apify_linkedin_profile_search",
                    "source_type": "social_profile_result",
                    "title": "Gildong Hong",
                    "url": "https://www.linkedin.com/in/example",
                    "snippet": "candidate",
                    "confidence": 0.25,
                    "confidence_reason": "test",
                }

        class FakeClient:
            def search_with_filters(self, *args: object, **kwargs: object) -> list[FakeRecord]:
                captured["args"] = args
                captured["kwargs"] = kwargs
                return [FakeRecord()]

            def search(self, *args: object, **kwargs: object) -> list[FakeRecord]:
                raise AssertionError("school-filtered linkedin search should call search_with_filters")

        class DummyHandler(dashboard.DashboardHandler):
            def __init__(self) -> None:
                self.response: dict[str, object] | None = None

            def send_json(self, payload: object, *, status: int = 200) -> None:
                self.response = payload

        handler = DummyHandler()
        payload = {
            "query": "한성대 홍길동",
            "limit": 1,
            "company": {"학교": "한성대"},
        }
        with (
            patch.object(dashboard, "create_search_client", return_value=FakeClient()),
            patch.object(dashboard, "usage_snapshot_for_provider", return_value={}),
        ):
            handler.send_search_response("apify_linkedin_profile_search", payload)

        self.assertEqual(captured["args"], ("한성대 홍길동",))
        self.assertEqual(captured["kwargs"]["filters"], {"schools": ["Hansung University"]})
        self.assertEqual(captured["kwargs"]["limit"], 1)
        self.assertIsNotNone(handler.response)
        assert handler.response is not None
        self.assertEqual(handler.response["count"], 1)


    def test_linkedin_finder_endpoint_returns_workflow_payload(self) -> None:
        dashboard = self.dashboard

        class DummyHandler(dashboard.DashboardHandler):
            def __init__(self) -> None:
                self.response: dict[str, object] | None = None
                self.status: int | None = None

            def send_json(self, payload: object, *, status: int = 200) -> None:
                self.response = payload
                self.status = status

        fake_result = {
            "schema_version": "linkedin_profile_finder/v1",
            "best_match": {"url": "https://www.linkedin.com/in/example", "workflow_score": 0.91},
            "candidates": [{"url": "https://www.linkedin.com/in/example"}],
        }
        handler = DummyHandler()
        with (
            patch.object(dashboard, "find_linkedin_profiles", return_value=fake_result),
            patch.object(dashboard, "record_api_usage", lambda *args, **kwargs: None),
        ):
            handler.handle_linkedin_profile_finder({"query": "한성대 홍길동"})

        self.assertEqual(handler.status, 200)
        self.assertIsNotNone(handler.response)
        assert handler.response is not None
        self.assertEqual(handler.response["schema_version"], "linkedin_profile_finder/v1")
        self.assertEqual(handler.response["endpoint"], "/api/find/linkedin")
        self.assertIn("gateway_elapsed_seconds", handler.response)

    def test_scrap_endpoint_returns_workflow_payload(self) -> None:
        dashboard = self.dashboard

        class DummyHandler(dashboard.DashboardHandler):
            def __init__(self) -> None:
                self.response: dict[str, object] | None = None
                self.status: int | None = None

            def send_json(self, payload: object, *, status: int = 200) -> None:
                self.response = payload
                self.status = status

        fake_result = {
            "schema_version": "person_evidence_finder/v1",
            "categories": ["books"],
            "candidates": [{"url": "https://book.example"}],
        }
        captured: dict[str, object] = {}

        def fake_find(payload: dict[str, object], *, forced_categories: tuple[str, ...] | None = None) -> dict[str, object]:
            captured["payload"] = payload
            captured["forced_categories"] = forced_categories
            return dict(fake_result)

        handler = DummyHandler()
        with (
            patch.object(dashboard, "find_person_evidence", fake_find),
            patch.object(dashboard, "record_api_usage", lambda *args, **kwargs: None),
        ):
            handler.handle_person_evidence_finder("/api/scrap/books", {"query": "한성대 홍길동"})

        self.assertEqual(handler.status, 200)
        self.assertEqual(captured["forced_categories"], ("books",))
        self.assertIsNotNone(handler.response)
        assert handler.response is not None
        self.assertEqual(handler.response["schema_version"], "person_evidence_finder/v1")
        self.assertEqual(handler.response["api_family"], "scrap")
        self.assertFalse(handler.response["legacy_alias"])
        self.assertEqual(handler.response["endpoint"], "/api/scrap/books")
        self.assertIn("gateway_elapsed_seconds", handler.response)

    def test_legacy_find_endpoint_still_returns_workflow_payload(self) -> None:
        dashboard = self.dashboard

        class DummyHandler(dashboard.DashboardHandler):
            def __init__(self) -> None:
                self.response: dict[str, object] | None = None
                self.status: int | None = None

            def send_json(self, payload: object, *, status: int = 200) -> None:
                self.response = payload
                self.status = status

        fake_result = {
            "schema_version": "person_evidence_finder/v1",
            "categories": ["publications"],
            "candidates": [{"url": "https://paper.example"}],
        }

        def fake_find(payload: dict[str, object], *, forced_categories: tuple[str, ...] | None = None) -> dict[str, object]:
            self.assertEqual(forced_categories, ("publications",))
            return dict(fake_result)

        handler = DummyHandler()
        with (
            patch.object(dashboard, "find_person_evidence", fake_find),
            patch.object(dashboard, "record_api_usage", lambda *args, **kwargs: None),
        ):
            handler.handle_person_evidence_finder("/api/find/publications", {"query": "한성대 홍길동"})

        self.assertEqual(handler.status, 200)
        self.assertIsNotNone(handler.response)
        assert handler.response is not None
        self.assertTrue(handler.response["legacy_alias"])
        self.assertEqual(handler.response["endpoint"], "/api/find/publications")


    def test_plain_crawl_endpoint_does_not_score_or_call_llm(self) -> None:
        dashboard = self.dashboard

        class FakeResult:
            url = "https://example.com/"
            crawler = "static"
            title = "Example"
            text = "plain crawl body"
            status_code = 200
            error = None

            def to_dict(self) -> dict[str, object]:
                return {
                    "url": self.url,
                    "canonical_url": self.url,
                    "crawler": self.crawler,
                    "title": self.title,
                    "text": self.text,
                    "status_code": self.status_code,
                    "error": self.error,
                    "html": "<html></html>",
                }

        class DummyHandler(dashboard.DashboardHandler):
            def __init__(self) -> None:
                self.response: dict[str, object] | None = None
                self.status: int | None = None

            def crawl_request_options(self, payload: dict[str, object]) -> dict[str, object]:
                return {"url": "https://example.com/"}

            def run_crawler_result(self, crawler_name: str, options: dict[str, object]) -> FakeResult:
                return FakeResult()

            def send_json(self, payload: object, *, status: int = 200) -> None:
                self.response = payload
                self.status = status

        def fail_llm(*args: object, **kwargs: object) -> tuple[dict[str, object], dict[str, dict[str, object]]]:
            raise AssertionError("plain /api/crawl must not call LLM scoring")

        handler = DummyHandler()
        with (
            patch.object(dashboard, "record_api_usage", lambda *args, **kwargs: None),
            patch.object(dashboard, "evaluate_confidence_batch", fail_llm),
        ):
            handler.send_crawl_response("static", {"url": "https://example.com/"})

        self.assertEqual(handler.status, 200)
        self.assertIsNotNone(handler.response)
        assert handler.response is not None
        self.assertNotIn("llm_confidence", handler.response)
        self.assertNotIn("identity_match", handler.response)
        self.assertNotIn("scores", handler.response["result"])
        self.assertEqual(handler.response["response_mode"], "api")


if __name__ == "__main__":
    unittest.main()
