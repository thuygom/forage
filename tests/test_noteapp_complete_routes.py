from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path
from unittest.mock import patch


def load_dashboard_module():
    path = Path(__file__).resolve().parents[1] / "scripts" / "serve_crawl_dashboard.py"
    spec = importlib.util.spec_from_file_location("serve_crawl_dashboard", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class NoteAppCompleteRouteTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dashboard = load_dashboard_module()

    def test_complete_endpoint_surface(self) -> None:
        self.assertEqual(
            self.dashboard.NOTEAPP_COMPLETE_ENDPOINTS,
            (
                "/v1/complete/exchange-rate",
                "/v1/complete/news",
                "/v1/complete/publication",
                "/v1/complete/award",
                "/v1/complete/social",
                "/v1/complete/profile",
                "/v1/complete/company-homepage",
            ),
        )

    def test_handle_noteapp_complete_returns_payload(self) -> None:
        dashboard = self.dashboard

        class DummyHandler(dashboard.DashboardHandler):
            def __init__(self) -> None:
                self.response: dict[str, object] | None = None
                self.status: int | None = None

            def send_json(self, payload: object, *, status: int = 200) -> None:
                self.response = payload
                self.status = status

        fake_result = {
            "schema_version": "noteapp_complete/v1",
            "purpose": "social",
            "endpoint": "/v1/complete/social",
            "items": [{"platform": "LinkedIn", "url": "https://www.linkedin.com/in/example"}],
        }
        handler = DummyHandler()
        with (
            patch.object(dashboard, "complete_for_purpose", return_value=fake_result),
            patch.object(dashboard, "record_api_usage", lambda *args, **kwargs: None),
        ):
            handler.handle_noteapp_complete("/v1/complete/social", {"이름": "홍길동"})

        self.assertEqual(handler.status, 200)
        self.assertIsNotNone(handler.response)
        assert handler.response is not None
        self.assertEqual(handler.response["schema_version"], "noteapp_complete/v1")
        self.assertEqual(handler.response["endpoint"], "/v1/complete/social")
        self.assertEqual(handler.response["response_mode"], "synchronous")
        self.assertEqual(handler.response["completion_status"], "completed")
        self.assertIn("gateway_elapsed_seconds", handler.response)


if __name__ == "__main__":
    unittest.main()
