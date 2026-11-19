from __future__ import annotations

import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch


def load_dashboard_module():
    path = Path(__file__).resolve().parents[1] / "scripts" / "serve_crawl_dashboard.py"
    spec = importlib.util.spec_from_file_location("serve_crawl_dashboard_article_cluster", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class ArticleClusterRouteTest(unittest.TestCase):
    def test_article_cluster_page_keeps_live_run_above_offline_example(self):
        dashboard = load_dashboard_module()

        self.assertLess(
            dashboard.ARTICLUSTER_HTML.index("실시간 군집화 실행"),
            dashboard.ARTICLUSTER_HTML.index("2. 저장 데이터 예시"),
        )
        self.assertIn("fetch('/articluster/example'", dashboard.ARTICLUSTER_HTML)
        self.assertIn("fetch('/articluster'", dashboard.ARTICLUSTER_HTML)
        self.assertIn("document.getElementById('articles').value", dashboard.ARTICLUSTER_HTML)
        self.assertNotIn("검색을 실행합니다", dashboard.ARTICLUSTER_HTML)
        self.assertIn("sentiment-positive", dashboard.ARTICLUSTER_HTML)
        self.assertIn("sentiment-negative", dashboard.ARTICLUSTER_HTML)
        self.assertIn("sentiment-neutral", dashboard.ARTICLUSTER_HTML)

    def test_article_cluster_example_route_reads_static_offline_fixture(self):
        dashboard = load_dashboard_module()

        class DummyHandler(dashboard.DashboardHandler):
            def __init__(self):
                self.path = "/articluster/example"
                self.response = None
                self.status = None

            def send_json(self, payload, *, status=200):
                self.response = payload
                self.status = status

        handler = DummyHandler()
        handler.do_GET()

        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.response["mode"], "offline_saved_fixture")
        self.assertFalse(handler.response["source"]["live_search_called"])
        self.assertEqual(handler.response["cluster_count"], 2)
        self.assertEqual(handler.response["article_sentiment"]["items_scored"], 3)
        self.assertEqual(handler.response["clusters"][0]["articles"][0]["article_sentiment"]["label"], "positive")
        self.assertEqual(handler.response["clusters"][1]["articles"][0]["article_sentiment"]["label"], "neutral")

    def test_article_cluster_handler_keeps_news_contract_separate(self):
        dashboard = load_dashboard_module()

        class DummyHandler(dashboard.DashboardHandler):
            def __init__(self):
                self.response = None
                self.status = None

            def send_json(self, payload, *, status=200):
                self.response = payload
                self.status = status

        news_result = {
            "schema_version": "noteapp_complete/v1",
            "purpose": "news",
            "query": "SK하이닉스",
            "request": {"company": {"회사명": "SK하이닉스"}, "person": {}},
            "count": 2,
            "subtasks": [{"name": "naver_news_search", "status": "completed"}],
            "items": [
                {"title": "HBM6 개발 양산 계획", "article_url": "https://news.example/a"},
                {"title": "HBM6 개발 양산 계획 공개", "article_url": "https://news.example/b"},
            ],
        }
        handler = DummyHandler()
        with (
            patch.object(dashboard, "complete_for_purpose", side_effect=AssertionError("must not search")) as search,
            patch.object(dashboard, "record_api_usage", lambda *args, **kwargs: None),
        ):
            handler.handle_article_cluster({"target": "SK하이닉스", "items": news_result["items"], "similarity_threshold": 0.3})

        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.response["endpoint"], "/articluster")
        self.assertEqual(handler.response["source"], {"mode": "supplied_items", "live_search_called": False})
        self.assertNotIn("news", handler.response)
        search.assert_not_called()
        self.assertEqual(handler.response["cluster_count"], 1)
        self.assertEqual(handler.response["items"][0]["cluster_id"], handler.response["items"][1]["cluster_id"])

    def test_article_cluster_can_attach_sentiment_to_cluster_items(self):
        dashboard = load_dashboard_module()

        class DummyHandler(dashboard.DashboardHandler):
            def __init__(self):
                self.response = None
                self.status = None

            def send_json(self, payload, *, status=200):
                self.response = payload
                self.status = status

        news_result = {
            "schema_version": "noteapp_complete/v1",
            "purpose": "news",
            "query": "SK하이닉스",
            "request": {"company": {"회사명": "SK하이닉스"}, "person": {}},
            "count": 2,
            "subtasks": [],
            "items": [
                {"title": "HBM6 개발 양산 계획", "article_url": "https://news.example/a"},
                {"title": "HBM6 개발 양산 계획 공개", "article_url": "https://news.example/b"},
            ],
        }
        annotation = {
            "status": "ok",
            "method": "local_target_sentiment_onnx/v1",
            "model": "test-model",
            "target": "SK하이닉스",
            "label": "positive",
            "score": 0.81,
        }
        handler = DummyHandler()
        with (
            patch.object(dashboard, "complete_for_purpose", side_effect=AssertionError("must not search")) as search,
            patch.object(
                dashboard,
                "evaluate_article_sentiment_batch",
                return_value=(
                    {"status": "ok", "target": "SK하이닉스", "items_scored": 2},
                    {
                        "https://news.example/a": annotation,
                        "https://news.example/b": {**annotation, "label": "neutral"},
                    },
                ),
            ) as classify,
            patch.object(dashboard, "record_api_usage", lambda *args, **kwargs: None),
        ):
            handler.handle_article_cluster(
                {"target": "SK하이닉스", "items": news_result["items"], "article_sentiment": True, "similarity_threshold": 0.3}
            )

        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.response["article_sentiment"]["items_scored"], 2)
        self.assertEqual(handler.response["items"][0]["article_sentiment"], annotation)
        self.assertEqual(handler.response["target"], "SK하이닉스")
        self.assertNotIn("article_sentiment", news_result["items"][0])
        search.assert_not_called()
        classify.assert_called_once()
        self.assertEqual(classify.call_args.args[0], "SK하이닉스")

    def test_article_list_validation_precedes_any_search_or_analysis(self):
        dashboard = load_dashboard_module()
        handler = object.__new__(dashboard.DashboardHandler)
        with patch.object(dashboard, "complete_for_purpose") as search, patch.object(dashboard, "evaluate_article_sentiment_batch") as classify:
            for payload in [{}, {"items": []}, {"items": ["bad"]}, {"items": [{}] * 51},
                            {"items": [{}], "article_sentiment": True},
                            {"items": [{}], "article_sentiment": "false"},
                            {"items": [{}], "target": {}},
                            {"items": [{}], "news_request": {"query": "company"}}]:
                with self.subTest(payload=payload), self.assertRaises(ValueError):
                    handler.handle_article_cluster(payload)
            search.assert_not_called()
            classify.assert_not_called()

    def test_clustering_only_preserves_list_without_reusing_old_target_sentiment(self):
        dashboard = load_dashboard_module()
        handler = object.__new__(dashboard.DashboardHandler)
        payload = {"items": [
            {"title": "새 서비스 출시", "result_id": "stored-1", "published_at": None, "search_keyword": "김도현 샘플코프",
             "article_sentiment": {"target": "다른 인물", "label": "negative"}},
            {"title": "신규 서비스 출시", "result_id": "stored-2"},
        ]}
        with patch.object(handler, "send_json") as send, patch.object(dashboard, "record_api_usage"), patch.object(dashboard, "complete_for_purpose") as search, patch.object(dashboard, "evaluate_article_sentiment_batch") as classify:
            handler.handle_article_cluster(payload)
        result = send.call_args.args[0]
        self.assertEqual(result["count"], 2)
        self.assertEqual([item["result_id"] for item in result["items"]], ["stored-1", "stored-2"])
        self.assertIsNone(result["items"][0]["published_at"])
        self.assertEqual(result["items"][0]["search_keyword"], "김도현 샘플코프")
        self.assertNotIn("article_sentiment", result["items"][0])
        self.assertIn("article_sentiment", payload["items"][0])
        search.assert_not_called()
        classify.assert_not_called()
