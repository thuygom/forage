import importlib
import json
import os
import subprocess
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit
from html import escape
from pathlib import Path
from unittest.mock import patch

from core.crawlers import create_crawler
from core.schema import CrawlResult


def _real_browser_ready() -> bool:
    from core import ego_lite
    launcher = Path(ego_lite.runtime_command())
    bundle = launcher.resolve().parents[1] / 'package' / 'ego-browser' / 'dist' / 'out' / 'linux.js'
    return os.access(launcher, os.X_OK) and bundle.is_file() and ego_lite.chromium_path() is not None


class EgoLiteCrawlerTests(unittest.TestCase):
    def test_default_runtime_is_checkout_local_and_executable(self):
        from core.ego_lite import runtime_command
        with patch.dict(os.environ, {}, clear=True):
            command = Path(runtime_command())
        self.assertTrue(command.is_relative_to(Path(__file__).resolve().parents[1]))
        self.assertTrue(os.access(command, os.X_OK))


    def test_explicit_sibling_is_selectable(self):
        crawler = create_crawler('ego_lite', respect_robots=False)
        self.assertEqual(crawler.name, 'ego_lite')

    def test_bounded_actions_reject_executable_or_unbounded_input(self):
        self.assertIsNotNone(importlib.util.find_spec('core.ego_lite'), 'ego_lite adapter must exist')
        from core.ego_lite import validate_actions
        valid = [{'type': 'fill', 'selector': '#search', 'value': 'a` ${process.exit()}\n한글'}, {'type': 'click', 'selector': 'button'}]
        self.assertEqual(validate_actions(valid), valid)
        for invalid in ([{'type': 'evaluate', 'script': 'process.exit()'}], [{'type': 'click', 'selector': '#x', 'script': 'x'}], [{'type': 'wait', 'milliseconds': float('nan')}], [{'type': 'click', 'selector': '@21'}], valid * 11):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_actions(invalid)

    def test_api_and_gateway_forward_actions_and_reject_unsupported_crawlers(self):
        from test_stagehand_crawler import load_dashboard_module
        from core.gateway import gateway_crawl
        dashboard = load_dashboard_module()
        actions = [{'type': 'fill', 'selector': '#q', 'value': 'Linux'}]
        class Handler(dashboard.DashboardHandler):
            def __init__(self): pass
        handler = Handler()
        options = handler.crawl_request_options({'url': 'https://example.com', 'actions': actions})
        class Capture:
            def crawl(self, url): return CrawlResult.build(url=url, crawler='ego_lite', text='no actions')
            def crawl_with_actions(self, url, received): return CrawlResult.build(url=url, crawler='ego_lite', text=received[0]['value'])
        with patch.object(dashboard, 'create_crawler', return_value=Capture()):
            self.assertEqual(handler.run_crawler_result('ego_lite', options).text, 'Linux')
            with self.assertRaises(ValueError): handler.run_crawler_result('static', options)
        with patch('core.gateway.post_gateway', side_effect=lambda path, payload, **kw: payload):
            self.assertEqual(gateway_crawl('https://example.com', crawler='ego_lite', actions=actions)['actions'], actions)

    def test_missing_runtime_is_an_error_result(self):
        self.assertIsNotNone(importlib.util.find_spec('core.ego_lite'), 'ego_lite adapter must exist')
        from core.ego_lite import EgoLiteCrawler
        with patch.dict(os.environ, {'EGO_BROWSER_COMMAND': '/does/not/exist'}):
            crawler = EgoLiteCrawler(respect_robots=False)
            result = crawler.crawl('https://example.com')
        self.assertTrue(result.error)
        self.assertEqual(result.crawler, 'ego_lite')

    def test_chromium_is_configured_or_found_in_playwright_browsers(self):
        import tempfile
        from core.ego_lite import chromium_path
        with tempfile.TemporaryDirectory() as root:
            for build in ('1200', '1248'):
                chrome = Path(root, f'chromium-{build}', 'chrome-linux64', 'chrome')
                chrome.parent.mkdir(parents=True)
                chrome.write_text('')
                chrome.chmod(0o755)
            with patch.dict(os.environ, {'PLAYWRIGHT_BROWSERS_PATH': root, 'EGO_BROWSER_CHROMIUM': '', 'HOME': root}):
                self.assertTrue(chromium_path().endswith('chromium-1248/chrome-linux64/chrome'))
            with patch.dict(os.environ, {'EGO_BROWSER_CHROMIUM': '/opt/chrome'}):
                self.assertEqual(chromium_path(), '/opt/chrome')

    def test_capture_identifies_as_this_crawler(self):
        from core import ego_lite
        from core.crawlers import USER_AGENT
        sent = {}
        class Process:
            pid, returncode = 0, 0
            def communicate(self, script, timeout):
                sent['script'] = script
                return json.dumps({'url': 'https://example.com/', 'title': 't', 'text': 'x', 'html': '<p>x</p>', 'snapshot': '', 'status_code': 200}), ''
            def poll(self): return 0
        with patch.object(ego_lite.os.path, 'isfile', return_value=True), patch.object(ego_lite.os, 'access', return_value=True), \
             patch.object(ego_lite, 'ensure_public_allowed'), patch.object(ego_lite.subprocess, 'Popen', return_value=Process()):
            result = ego_lite.EgoLiteCrawler(respect_robots=False).crawl('https://example.com/')
        self.assertIsNone(result.error, result.error)
        self.assertIn(json.dumps(USER_AGENT), sent['script'])
        self.assertIn('Network.setUserAgentOverride', sent['script'])

    @unittest.skipUnless(_real_browser_ready(), 'build external/ego-lite-linux and provide Chromium to run the real-browser test')
    def test_real_browser_search_and_article_capture_keep_input_as_data(self):
        from core.ego_lite import EgoLiteCrawler
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                parsed = urlsplit(self.path)
                body = ('<title>Fixture article</title><article>기사 수집: ' + escape(parse_qs(parsed.query).get('q', [''])[0]) + '</article>') if parsed.path == '/article' else '<title>Search</title><form action="/article"><input id="q" name="q"><button id="search">Search</button></form>'
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.end_headers()
                self.wfile.write(body.encode())
            def log_message(self, *args): pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            value = 'a` ${process.exit()} 한글'
            result = EgoLiteCrawler(respect_robots=False).crawl_with_actions(
                f'http://127.0.0.1:{server.server_port}/',
                [{'type': 'fill', 'selector': '#q', 'value': value}, {'type': 'click', 'selector': '#search'}, {'type': 'wait_for', 'selector': 'article'}])
            self.assertIsNone(result.error, result.error)
            self.assertEqual(result.title, 'Fixture article')
            self.assertEqual(result.text, '기사 수집: ' + value)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.raw_payload['action_count'], 3)
            self.assertIn('기사 수집', result.raw_payload['snapshot'])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == '__main__':
    unittest.main()
