import copy
import importlib.util
import io
import json
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


class AccountIdentityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = Path(__file__).resolve().parents[1] / "scripts" / "serve_crawl_dashboard.py"
        spec = importlib.util.spec_from_file_location("dashboard_account_test", path)
        cls.dashboard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.dashboard)

    def handler(self, path, payload):
        handler = self.dashboard.DashboardHandler.__new__(self.dashboard.DashboardHandler)
        handler.path = path
        handler.headers = {}
        handler.wfile = io.BytesIO()
        handler.read_json = Mock(return_value=copy.deepcopy(payload))
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        return handler

    def test_all_post_routes_receive_and_return_application_account(self):
        routes = {
            "/v1/complete/news": "handle_noteapp_complete",
            "/v1/complete/linkClassification": "handle_link_classification",
            self.dashboard.ATTACHMENT_LINK_ENDPOINT: "handle_attachment_link",
            self.dashboard.ENTERPRISE_DB_ENDPOINT: "handle_enterprise_db",
            self.dashboard.BIZ_NO_FINDER_ENDPOINT: "handle_biz_no_finder",
            self.dashboard.ARTICLE_CLUSTER_ENDPOINT: "handle_article_cluster",
            "/api/search": "handle_search",
            "/api/search/naver": "handle_search_endpoint",
            "/api/find/linkedin": "handle_linkedin_profile_finder",
            "/api/crawl": "handle_crawl",
            "/api/crawl/static": "handle_crawl_endpoint",
        }
        for path, method in routes.items():
            with self.subTest(path=path):
                payload = {"user_id": "owner-a", "inputs": {"accountId": "account-a"}, "query": "example"}
                handler = self.handler(path, payload)
                with patch.object(handler, method, side_effect=lambda *args, **kwargs: handler.send_json({"ok": True})) as downstream:
                    handler.do_POST()
                forwarded = next(arg for arg in downstream.call_args.args if isinstance(arg, dict))
                self.assertEqual(forwarded["accountId"], "account-a")
                self.assertEqual(forwarded["user_id"], "owner-a")
                self.assertEqual(json.loads(handler.wfile.getvalue())["accountId"], "account-a")
                handler.send_response.assert_called_once_with(200)

    def test_explicit_account_priority_and_owner_is_not_an_account(self):
        cases = [
            ({"accountId": "account-a", "account_id": "old-account", "user_id": "owner-a"}, "account-a"),
            ({"user_id": "owner-a", "inputs": {"account_id": "account-a"}}, "account-a"),
            ({"user_id": "owner-a", "params": {"accountId": "account-a"}}, "account-a"),
            ({"payload": {"inputs": {"accountId": "account-a"}}}, "account-a"),
            ({"accountId": " ", "account_id": " account-a "}, "account-a"),
            ({"user_id": "owner-a"}, None),
            ({"orch_user_id": "owner-a"}, None),
            ({}, None),
        ]
        for payload, expected in cases:
            with self.subTest(payload=payload):
                self.assertEqual(self.dashboard.normalize_account_id(payload), expected)
                self.assertEqual(payload.get("accountId"), expected)

    def test_invalid_account_is_rejected_before_business_logic(self):
        for value in (123, {}, ["account-a"], "a" * 201):
            with self.subTest(value_type=type(value).__name__):
                handler = self.handler("/v1/complete/news", {"inputs": {"accountId": value}})
                with patch.object(handler, "handle_noteapp_complete") as downstream:
                    handler.do_POST()
                downstream.assert_not_called()
                handler.send_response.assert_called_once_with(400)
                self.assertIn("accountId", json.loads(handler.wfile.getvalue())["error"])

    def test_usage_uses_canonical_account_and_keeps_owner(self):
        result = self.dashboard.usage_context_from_request(
            {"X-Account-ID": "header-account"},
            {"accountId": "account-a", "account_id": "stale", "user_id": "owner-a"},
            "/v1/complete/news", "note_app",
        )
        self.assertEqual(result["accountId"], "account-a")
        self.assertEqual(result["account_id"], "account-a")
        self.assertEqual(result["user_id"], "owner-a")

    def test_next_request_does_not_reuse_previous_account(self):
        handler = self.handler("/not-found", {})
        handler.request_account_id = "previous-account"
        handler.do_POST()
        self.assertNotIn("accountId", json.loads(handler.wfile.getvalue()))
        handler.wfile = io.BytesIO()
        handler.request_account_id = "previous-account"
        handler.do_GET()
        self.assertNotIn("accountId", json.loads(handler.wfile.getvalue()))


if __name__ == "__main__":
    unittest.main()
