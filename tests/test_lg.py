"""Company logo store: candidate order, light SVGs, browser fallback, none-vs-retry outcomes, keys and the worker step."""
import asyncio
import base64
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from bs4 import BeautifulSoup

from core import logo

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
HTML = """<html><head>
<link rel="icon" href="/favicon.ico">
<script type="application/ld+json">{"@type": "Organization", "logo": "https://www.example.co.kr/schema-logo.png"}</script>
</head><body><header><h1><img src="/img/logo.png" alt="예시 로고"></h1></header>
<section class="partner"><img src="/img/partner-logo.png" alt="logo"></section></body></html>"""


class CandidateTest(unittest.TestCase):
    def test_schema_and_header_are_ranked_favicon_and_partner_logos_skipped(self):
        found = sorted(logo.candidates(BeautifulSoup(HTML, "html.parser"), "https://www.example.co.kr/"), reverse=True)
        self.assertEqual([(100, "organization_schema"), (80, "official_brand_image")],
                         [(score, method) for score, _, method in found])
        self.assertNotIn("partner-logo", " ".join(url for _, url, _ in found))

    def test_white_svg_is_a_dark_header_logo(self):
        self.assertTrue(logo.light_svg(b'<svg><path fill="#ffffff"/><path fill="#fff"/></svg>'))
        self.assertFalse(logo.light_svg(b'<svg><path fill="#003366"/></svg>'))


class FindTest(unittest.TestCase):
    def run_find(self, pages, browser=None):
        async def fetch(client, url, *, limit):
            if url not in pages:
                raise ValueError("missing")
            status, mime, body = pages[url]
            if isinstance(status, Exception):
                raise status
            return url, status, {"content-type": mime}, body
        kwargs = {"side_effect": browser} if isinstance(browser, Exception) else {"return_value": browser}
        with patch.object(logo, "fetch", side_effect=fetch), patch.object(logo, "browser_capture", **kwargs) as capture:
            return asyncio.run(logo.find("https://www.example.co.kr/")), capture

    def test_homepage_logo_is_used_before_the_browser(self):
        result, capture = self.run_find({
            "https://www.example.co.kr/": (200, "text/html", HTML.encode()),
            "https://www.example.co.kr/schema-logo.png": (200, "image/png", PNG)})
        self.assertEqual(("ready", "organization_schema"), (result["status"], result["logo"]["method"]))
        self.assertTrue(result["logo"]["data_url"].startswith("data:image/png;base64,"))
        capture.assert_not_called()

    def test_browser_found_logo_is_replaced_by_its_original_file(self):
        shot = {"image_url": "https://www.example.co.kr/img/logo.png", "source_url": "https://www.example.co.kr/",
                "method": "browser_brand_capture", "data_url": "data:image/png;base64," + base64.b64encode(PNG).decode()}
        result, _ = self.run_find({"https://www.example.co.kr/": (200, "text/html", b"<html><body>no logo</body></html>"),
                                   "https://www.example.co.kr/img/logo.png": (200, "image/png", PNG)}, shot)
        self.assertEqual(("browser_brand_image", "https://www.example.co.kr/img/logo.png"),
                         (result["logo"]["method"], result["logo"]["image_url"]))

    def test_browser_capture_is_the_fallback(self):
        shot = {"image_url": None, "method": "browser_brand_capture", "data_url": "data:image/png;base64," + base64.b64encode(PNG).decode()}
        result, capture = self.run_find({"https://www.example.co.kr/": (200, "text/html", b"<html><body>no logo</body></html>")}, shot)
        self.assertEqual(("ready", "browser_brand_capture"), (result["status"], result["logo"]["method"]))
        capture.assert_called_once()

    def test_meta_refresh_shell_is_followed(self):
        shell = b'<html><head><meta http-equiv="refresh" content="0; url=/main" /></head><body></body></html>'
        result, capture = self.run_find({"https://www.example.co.kr/": (200, "text/html", shell),
                                         "https://www.example.co.kr/main": (200, "text/html", HTML.encode()),
                                         "https://www.example.co.kr/schema-logo.png": (200, "image/png", PNG)})
        self.assertEqual(("ready", "organization_schema"), (result["status"], result["logo"]["method"]))
        capture.assert_not_called()

    def test_forbidden_site_is_none_not_an_error(self):
        result, capture = self.run_find({"https://www.example.co.kr/": (403, "text/html", b"")})
        self.assertEqual(("none", "blocked"), (result["status"], result["reason"]))
        capture.assert_not_called()

    def test_page_without_logo_is_none(self):
        result, _ = self.run_find({"https://www.example.co.kr/": (200, "text/html", b"<html><body>no logo</body></html>")})
        self.assertEqual(("none", "not_found"), (result["status"], result["reason"]))

    def test_crawler_failures_are_retried_not_reported_as_none(self):
        with self.assertRaises(logo.CrawlerFailure):
            self.run_find({"https://www.example.co.kr/": (503, "text/html", b"")})
        with self.assertRaises(logo.CrawlerFailure):
            self.run_find({"https://www.example.co.kr/": (200, "text/html", b"<html></html>")}, logo.CrawlerFailure("browser Timeout"))
        with self.assertRaises(logo.CrawlerFailure):
            self.run_find({"https://www.example.co.kr/": (logo.httpx.ConnectError("reset"), "", b"")})


class ImageTypeTest(unittest.TestCase):
    def test_mislabelled_image_is_recognised_from_its_bytes(self):
        self.assertEqual("image/png", logo.image_type("text/plain", PNG))
        self.assertEqual("image/svg+xml", logo.image_type("application/octet-stream", b"<?xml version='1.0'?><svg/>"))
        self.assertEqual("text/html", logo.image_type("text/html", b"<html></html>"))

    def test_png_logo_sent_as_text_is_acquired(self):
        async def fetch(client, url, *, limit):
            return url, 200, {"content-type": "text/plain; charset=UTF-8"}, PNG
        with patch.object(logo, "fetch", side_effect=fetch):
            found = asyncio.run(logo.acquire(None, [(80, "https://www.example.co.kr/img/logo", "official_brand_image")],
                                             "https://www.example.co.kr/", {}))
        self.assertEqual(("image/png", "official_brand_image"), (found["media_type"], found["method"]))


class KeyTest(unittest.TestCase):
    def test_business_number_then_host_then_name(self):
        self.assertEqual("biz:1234567890", logo.logo_key(logo.company_of({"company_name": "예시", "bizNo": "123-45-67890",
                                                                           "homepage": "www.example.co.kr"})))
        self.assertEqual("host:example.co.kr", logo.logo_key(logo.company_of({"homepage": "https://www.example.co.kr/about"})))
        self.assertEqual("name:예시상사", logo.logo_key(logo.company_of({"company": {"회사명": "(주) 예시 상사"}})))
        with self.assertRaises(ValueError):
            logo.company_of({})


class WorkerTest(unittest.TestCase):
    row = {"logo_key": "name:예시", "company_name": "예시", "biz_no": None, "homepage": None, "attempts": 2}

    def run_process(self, homepage, found):
        calls = []
        async def fake_find(site):
            if isinstance(found, Exception):
                raise found
            return found
        with patch.object(logo, "resolve_homepage", return_value=homepage), patch.object(logo, "find", side_effect=fake_find), \
                patch.object(logo, "finish", side_effect=lambda conn, key, **kw: calls.append(("finish", kw))), \
                patch.object(logo, "retry_later", side_effect=lambda conn, key, attempts, error, **kw: calls.append(("retry", attempts, kw.get("homepage_url")))):
            return logo.process(self.row, MagicMock()), calls

    def test_no_homepage_is_none(self):
        outcome, calls = self.run_process((None, None), None)
        self.assertEqual(("none", "no_homepage"), (outcome, calls[0][1]["reason"]))

    def test_found_logo_is_stored_with_its_homepage(self):
        outcome, calls = self.run_process(("https://www.example.co.kr/", "dart"), {"status": "ready", "logo": {"method": "website_icon"}})
        self.assertEqual("ready", outcome)
        self.assertEqual(("https://www.example.co.kr/", "dart"), (calls[0][1]["homepage_url"], calls[0][1]["basis"]))

    def test_crawler_failure_goes_back_to_the_queue(self):
        outcome, calls = self.run_process(("https://www.example.co.kr/", "search"), logo.CrawlerFailure("browser Timeout"))
        self.assertEqual(("retry", [("retry", 2, "https://www.example.co.kr/")]), (outcome, calls))

    def test_found_homepage_is_reused_on_retry(self):
        row = {**self.row, "homepage": "https://www.example.co.kr/", "homepage_basis": "dart"}
        with patch.object(logo, "resolve_homepage") as resolve, patch.object(logo, "finish"), \
                patch.object(logo, "find", return_value={"status": "none", "reason": "not_found"}):
            logo.process(row, MagicMock())
        resolve.assert_not_called()

    def test_worker_runs_only_when_websearch_is_idle(self):
        gate = lambda active: SimpleNamespace(snapshot=lambda: {"active": active, "limit": 4})
        self.assertTrue(logo.idle(SimpleNamespace(mode="normal", requests=gate(1), browsers=gate(0))))
        self.assertFalse(logo.idle(SimpleNamespace(mode="normal", requests=gate(2), browsers=gate(0))))
        self.assertFalse(logo.idle(SimpleNamespace(mode="normal", requests=gate(0), browsers=gate(1))))
        self.assertFalse(logo.idle(SimpleNamespace(mode="guarded", requests=gate(0), browsers=gate(0))))


if __name__ == "__main__":
    unittest.main()
