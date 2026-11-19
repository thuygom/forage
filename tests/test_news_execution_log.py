from __future__ import annotations

import json
import io
import tempfile
import unittest
from email.message import Message
import importlib.util
from pathlib import Path
from unittest.mock import patch

from core import news_execution_log as log


def load_dashboard():
    path = Path(__file__).resolve().parents[1] / "scripts" / "serve_crawl_dashboard.py"
    spec = importlib.util.spec_from_file_location("news_log_dashboard", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class NewsExecutionLogTest(unittest.TestCase):
    def test_redaction_preserves_usage_and_bounds_total_event(self) -> None:
        self.assertEqual(log.sanitize({"usage": {"input_tokens": 123, "total_tokens": 456}, "apiKey": "secret"}),
                         {"usage": {"input_tokens": 123, "total_tokens": 456}, "apiKey": "[redacted]"})
        with tempfile.TemporaryDirectory() as directory:
            outbox = log.NewsExecutionOutbox(Path(directory) / "outbox.sqlite3")
            outbox.enqueue({"query": "x"}, {"items": [{"body": "가" * 4000}] * 100}, 200)
            self.assertLess(len(outbox.pending()[1].encode()), log.MAX_EVENT_BYTES)

    def test_enqueue_survives_failed_send_and_retries(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.object(log, "_token", return_value="shared"):
            outbox = log.NewsExecutionOutbox(Path(directory) / "outbox.sqlite3", "http://offline")
            record_id = outbox.enqueue({"token": "secret", "q": "x"}, {"ok": False}, 422)
            outbox = log.NewsExecutionOutbox(Path(directory) / "outbox.sqlite3", "http://offline")
            self.assertEqual(outbox.pending()[0], record_id)
            with patch.object(log.urllib.request, "urlopen", side_effect=OSError("offline")):
                self.assertFalse(outbox.send_pending())
            self.assertEqual(outbox.pending()[2], 1)

            class Response:
                status = 204

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            with patch.object(log.urllib.request, "urlopen", return_value=Response()) as send:
                self.assertTrue(outbox.send_pending())
                request = send.call_args.args[0]
                event = json.loads(request.data)
                self.assertEqual(event["attempt"], 1)
                self.assertEqual(event["request"]["token"], "[redacted]")
            self.assertIsNone(outbox.pending())

    def test_forged_marker_does_not_skip(self) -> None:
        with patch.object(log, "_token", return_value="shared"):
            self.assertFalse(log.orch_news_logged({"X-Orch-News-Logged": "forged"}))
            self.assertTrue(log.orch_news_logged({"X-Orch-News-Logged": "shared"}))
            self.assertFalse(log.orch_news_logged({"X-Orch-News-Logged": "\ud800"}))

    def test_handler_captures_direct_success_error_and_malformed(self) -> None:
        dashboard = load_dashboard()
        calls = []

        def make(path, body, headers=None):
            handler = dashboard.DashboardHandler.__new__(dashboard.DashboardHandler)
            handler.path = path
            handler.headers = Message()
            for key, value in (headers or {}).items():
                handler.headers[key] = value
            handler.headers["Content-Length"] = str(len(body))
            handler.rfile = io.BytesIO(body)
            handler.wfile = io.BytesIO()
            handler.request_version = "HTTP/1.1"
            handler.command = "POST"
            handler.send_response = lambda status: None
            handler.send_header = lambda *args: None
            handler.end_headers = lambda: None
            return handler

        with patch.object(dashboard, "log_news_execution", lambda request, result, status: calls.append((request, result, status))):
            with patch.object(dashboard.DashboardHandler, "handle_noteapp_complete", lambda self, path, payload: self.send_json({"ok": True})):
                make("/v1/complete/news", b'{"query":"x"}').do_POST()
            with patch.object(dashboard.DashboardHandler, "handle_noteapp_complete", side_effect=ValueError("bad")):
                make("/v1/complete/news", b'{"query":"x"}').do_POST()
            make("/v1/complete/news", b"bad").do_POST()

        self.assertEqual([call[0] for call in calls], [{"query": "x"}, {"query": "x"}, {}])
        self.assertEqual([call[2] for call in calls], [200, 400, 400])

    def test_handler_excludes_get_and_signed_proxy(self) -> None:
        dashboard = load_dashboard()
        calls = []
        with patch.object(dashboard, "log_news_execution", lambda *args: calls.append(args)):
            handler = dashboard.DashboardHandler.__new__(dashboard.DashboardHandler)
            handler.path = "/v1/complete/news"
            handler.headers = Message()
            handler.wfile = io.BytesIO()
            handler.send_response = lambda status: None
            handler.send_header = lambda *args: None
            handler.end_headers = lambda: None
            handler.do_GET()
            self.assertEqual(calls, [])
            handler = dashboard.DashboardHandler.__new__(dashboard.DashboardHandler)
            handler.path = "/v1/complete/news"
            handler.headers = Message()
            handler.headers["X-Orch-News-Logged"] = "shared"
            handler.rfile = io.BytesIO(b'{"query":"x"}')
            handler.wfile = io.BytesIO()
            handler.request_version = "HTTP/1.1"
            handler.command = "POST"
            handler.send_response = lambda status: None
            handler.send_header = lambda *args: None
            handler.end_headers = lambda: None
            with patch.object(dashboard, "orch_news_logged", return_value=True), patch.object(
                dashboard.DashboardHandler, "handle_noteapp_complete", lambda self, path, payload: self.send_json({"ok": True})
            ):
                handler.do_POST()
            handler = dashboard.DashboardHandler.__new__(dashboard.DashboardHandler)
            handler.path = "/v1/complete/profile"
            handler.headers = Message()
            handler.headers["Content-Length"] = "2"
            handler.rfile = io.BytesIO(b"{}")
            handler.wfile = io.BytesIO()
            handler.request_version = "HTTP/1.1"
            handler.command = "POST"
            handler.send_response = lambda status: None
            handler.send_header = lambda *args: None
            handler.end_headers = lambda: None
            with patch.object(
                dashboard.DashboardHandler, "handle_noteapp_complete", lambda self, path, payload: self.send_json({"ok": True})
            ):
                handler.do_POST()
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
