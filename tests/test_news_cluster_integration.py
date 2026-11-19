from __future__ import annotations

from copy import deepcopy
import unittest
from unittest.mock import patch

from core import article_sentiment
from core.article_cluster import cluster_news_items
from scripts import serve_crawl_dashboard as dashboard


class FakeRuntime:
    model = "test-local-sentiment"

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[list[str]] = []

    def predict(self, masked_texts: list[str]) -> list[list[float]]:
        self.calls.append(list(masked_texts))
        if self.fail:
            raise RuntimeError("fixture model unavailable")
        return [[0.04, 0.06, 0.9] for _ in masked_texts]


class DummyHandler(dashboard.DashboardHandler):
    headers: dict[str, str] = {}

    def __init__(self) -> None:
        self.response: dict[str, object] | None = None
        self.status: int | None = None

    def send_json(self, payload: object, *, status: int = 200) -> None:
        self.response = payload
        self.status = status


def article(index: int, title: str) -> dict[str, object]:
    return {
        "title": title,
        "article_url": f"https://news.example/article-{index}",
        "published_at": f"2026-09-07T{23 - index % 20:02d}:00:00Z",
        "source": "뉴스 예시",
        "search_keyword": "샘플코프",
        "identity_label": "A",
        "scores": {"identity_match_score": 0.9},
        "raw_payload_json": {"originallink": f"https://publisher.example/{index}"},
        "thumb_urls": [f"https://images.example/{index}.jpg"],
        "primary_thumb_url": f"https://images.example/{index}.jpg",
    }


def news_result(items: list[dict[str, object]]) -> dict[str, object]:
    return {
        "schema_version": "noteapp_complete/v1",
        "purpose": "news",
        "endpoint": "/v1/complete/news",
        "response_mode": "synchronous",
        "completion_status": "completed",
        "query": "샘플코프 홍길동 대표 뉴스",
        "search_keyword": "샘플코프",
        "request": {"company": {"회사명": "샘플코프"}, "limit": 10},
        "count": len(items),
        "items": items,
        "search_metadata": {"searched_at": "2026-09-07T23:00:00Z", "queries": []},
        "raw": {"news_search": {"records": []}},
    }


DECISION_SENTIMENT = {"status": "ok", "method": "openai_decisions_target_sentiment/v1", "decision_policy": "target_sentiment/v1",
            "model": "gpt-test", "target": "샘플코프", "label": "positive", "model_label": "positive", "score": .8,
            "intensity": 4, "confidence": .85, "confidence_margin": .75,
            "probabilities": {"negative": .05, "neutral": .1, "positive": .85}, "evidence_scope": "decision_input"}


class NewsClusterIntegrationTest(unittest.TestCase):
    def invoke(
        self,
        result: dict[str, object],
        *,
        purpose: str = "news",
        payload: dict[str, object] | None = None,
        runtime: FakeRuntime | None = None,
    ) -> dict[str, object]:
        handler = DummyHandler()
        request = {"user_id": "user-001", "company": {"회사명": "샘플코프"}}
        request.update(payload or {})
        with (
            patch.object(dashboard, "complete_for_purpose", return_value=deepcopy(result)),
            patch.object(dashboard, "cached_news_result", side_effect=lambda key, compute: (compute(), False)),
            patch.object(dashboard, "record_api_usage", return_value=None),
            patch.object(article_sentiment, "article_sentiment_disabled", return_value=False),
            patch.object(article_sentiment, "get_article_sentiment_runtime", return_value=runtime or FakeRuntime()),
        ):
            handler.handle_noteapp_complete(f"/v1/complete/{purpose}", request)
        self.assertEqual(handler.status, 200)
        self.assertIsInstance(handler.response, dict)
        assert handler.response is not None
        return handler.response

    def test_news_groups_current_items_without_reordering_or_losing_fields(self) -> None:
        items = [
            article(1, "샘플코프 HBM6 개발 양산 로드맵 발표"),
            article(2, "샘플코프 HBM6 개발 양산 로드맵 공개"),
            article(3, "샘플코프 전기차 충전소 전국 구축 사업"),
        ]
        original = news_result(items)
        with patch.object(dashboard, "cluster_news_items", wraps=cluster_news_items) as cluster:
            result = self.invoke(original)

        cluster.assert_called_once()
        self.assertEqual(cluster.call_args.kwargs["embedding_model"], "")
        self.assertEqual(cluster.call_args.kwargs["identity_terms"], ["샘플코프"])
        self.assertEqual(cluster.call_args.kwargs["max_articles"], 3)
        self.assertEqual(result["schema_version"], "noteapp_complete/v1")
        self.assertEqual(result["count"], len(items))
        self.assertEqual(result["search_metadata"], original["search_metadata"])
        annotated = result["items"]
        self.assertEqual([item["article_url"] for item in annotated], [item["article_url"] for item in items])
        for before, after in zip(items, annotated):
            for key, value in before.items():
                self.assertEqual(after[key], value, key)
        self.assertEqual(annotated[0]["cluster_id"], annotated[1]["cluster_id"])
        self.assertNotEqual(annotated[0]["cluster_id"], annotated[2]["cluster_id"])
        summary = result["article_cluster"]
        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["scope"], "response_items")
        self.assertEqual(summary["cluster_count"], 2)
        self.assertEqual(sorted(item["article_count"] for item in summary["clusters"]), [1, 2])
        self.assertNotIn("items", summary)
        by_article_id = {item["article_id"]: item for item in annotated}
        for group in summary["clusters"]:
            for article_id in group["article_ids"]:
                self.assertEqual(by_article_id[article_id]["cluster_id"], group["cluster_id"])
            self.assertEqual(group["representative_article"]["cluster_id"], group["cluster_id"])

    def test_response_clusters_keep_the_candidate_groups_used_for_diversity(self) -> None:
        items = [
            article(1, "샘플코프 HBM6 개발 양산 로드맵 발표"),
            article(2, "샘플코프 전기차 충전소 전국 구축 사업"),
            article(3, "샘플코프 HBM6 개발 양산 로드맵 공개"),
        ]
        original = news_result(items)
        original["search_metadata"]["quality"] = {
            "diversity_selection": {
                "_selected_group_ids": ["candidate-a", "candidate-b", "candidate-a"],
                "selected_group_count": 2,
                "repeated_group_count": 1,
            }
        }

        with patch.object(dashboard, "cluster_news_items", wraps=cluster_news_items) as cluster:
            result = self.invoke(original)

        cluster.assert_called_once()
        self.assertEqual(cluster.call_args.kwargs["group_assignments"], ["candidate-a", "candidate-b", "candidate-a"])
        annotated = result["items"]
        self.assertNotEqual(annotated[0]["cluster_id"], annotated[1]["cluster_id"])
        self.assertNotEqual(annotated[1]["cluster_id"], annotated[2]["cluster_id"])
        self.assertEqual(annotated[0]["cluster_id"], annotated[2]["cluster_id"])
        quality = result["search_metadata"]["quality"]["diversity_selection"]
        self.assertNotIn("_selected_group_ids", quality)

    def test_same_user_requests_have_separate_ids_and_only_current_ten_articles(self) -> None:
        first_items = [article(index, f"샘플코프 반도체 양산 로드맵 계획 {index}") for index in range(10)]
        second_items = [article(index, f"샘플코프 반도체 양산 로드맵 계획 {index}") for index in range(20, 30)]
        with patch.object(dashboard, "cluster_news_items", wraps=cluster_news_items) as cluster:
            first = self.invoke(news_result(first_items))
            second = self.invoke(news_result(second_items))

        self.assertEqual(cluster.call_count, 2)
        for call, expected in zip(cluster.call_args_list, [first_items, second_items]):
            self.assertEqual([item["article_url"] for item in call.args[0]], [item["article_url"] for item in expected])
            self.assertEqual(call.kwargs["max_articles"], 10)
            self.assertEqual(call.kwargs["embedding_model"], "")
        first_ids = {item["cluster_id"] for item in first["items"]}
        second_ids = {item["cluster_id"] for item in second["items"]}
        self.assertNotIn(None, first_ids | second_ids)
        self.assertTrue(first_ids.isdisjoint(second_ids))
        self.assertEqual(first["count"], 10)
        self.assertEqual(second["count"], 10)

    def test_final_approval_can_split_candidate_group_and_keeps_its_own_metadata(self):
        original = news_result([article(1, "샘플코프 반도체 공급 계약 발표"),
                                article(2, "샘플코프 반도체 공급 계약 발표")])
        original["search_metadata"]["quality"] = {"diversity_selection": {
            "_selected_group_ids": ["candidate-a", "candidate-a"],
            "decision_adjudication": {"status": "candidate_ranking_only", "provider": "tfidf"}}}
        metadata = {"status": "applied", "provider": "openai", "pair_relations": [
            {"left": 1, "right": 0, "relation": "related_update", "confidence": .95}]}
        with patch("core.article_cluster.adjudicate_same_event_pairs", return_value=({(1, 0): False}, metadata)):
            result = self.invoke(original)
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["article_cluster"]["cluster_count"], 2)
        self.assertEqual(result["article_cluster"]["decision_adjudication"]["status"], "applied")
        self.assertEqual(result["article_cluster"]["event_relations"][0]["relation"], "related_update")
        self.assertNotEqual(result["items"][0]["cluster_id"], result["items"][1]["cluster_id"])

    def test_empty_news_returns_empty_cluster_summary(self) -> None:
        runtime = FakeRuntime()
        result = self.invoke(news_result([]), runtime=runtime)

        self.assertEqual(runtime.calls, [])
        self.assertEqual(result["article_sentiment"]["status"], "skipped")
        self.assertEqual(result["items"], [])
        self.assertEqual(result["count"], 0)
        summary = result["article_cluster"]
        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["scope"], "response_items")
        self.assertEqual(summary["count"], 0)
        self.assertEqual(summary["clusters"], [])
        self.assertEqual(summary["cluster_count"], 0)

    def test_cluster_failure_preserves_search_result(self) -> None:
        original = news_result([{**article(1, "샘플코프 HBM6 양산 로드맵 발표"), "article_sentiment": DECISION_SENTIMENT}])
        with patch.object(dashboard, "cluster_news_items", side_effect=RuntimeError("fixture cluster failure")):
            result = self.invoke(original)

        for key, value in original.items():
            if key not in {"items", "request"}:
                self.assertEqual(result[key], value, key)
        for key, value in original["request"].items():
            self.assertEqual(result["request"][key], value, key)
        self.assertEqual(len(result["items"]), len(original["items"]))
        for before, after in zip(original["items"], result["items"]):
            for key, value in before.items():
                self.assertEqual(after[key], value, key)
            self.assertNotIn("cluster_id", after)
        self.assertEqual(result["article_sentiment"]["status"], "ok")
        summary = result["article_cluster"]
        self.assertEqual(summary["status"], "failed")
        self.assertEqual(summary["scope"], "response_items")
        self.assertEqual(summary["error"]["code"], "ARTICLE_CLUSTER_FAILED")
        self.assertIn("fixture cluster failure", summary["error"]["message"])

    def test_decision_sentiment_is_kept_and_local_model_never_runs(self) -> None:
        item = {**article(1, "샘플코프 반도체 양산 계획 발표"), "article_sentiment": DECISION_SENTIMENT}
        for payload in ({}, {"article_sentiment": False}, {"article_sentiment": True}):
            with self.subTest(payload=payload):
                runtime = FakeRuntime()
                with patch.object(dashboard, "cluster_news_items", wraps=cluster_news_items) as cluster:
                    result = self.invoke(news_result([item]), payload=payload, runtime=runtime)

                self.assertEqual(runtime.calls, [])
                cluster.assert_called_once()
                annotation = result["items"][0]["article_sentiment"]
                self.assertEqual(annotation, DECISION_SENTIMENT)
                self.assertEqual(cluster.call_args.args[0][0]["article_sentiment"], annotation)
                self.assertEqual(result["article_sentiment"]["target"], "샘플코프")
                self.assertEqual(result["article_sentiment"]["method"], "openai_decisions_target_sentiment/v1")
                self.assertEqual(result["article_sentiment"]["items_scored"], 1)
                self.assertEqual(result["article_cluster"]["status"], "ok")
                self.assertNotIn("article_sentiment", result["request"])

    def test_missing_decision_sentiment_is_unavailable_not_neutral(self) -> None:
        original = news_result([article(1, "샘플코프 반도체 양산 계획 발표")])
        with patch.object(dashboard, "cluster_news_items", wraps=cluster_news_items) as cluster:
            result = self.invoke(original)

        cluster.assert_called_once()
        self.assertEqual(result["completion_status"], "completed")
        self.assertEqual(result["count"], original["count"])
        annotation = result["items"][0]["article_sentiment"]
        self.assertEqual((annotation["status"], annotation["label"]), ("unavailable", None))
        self.assertEqual(result["article_sentiment"]["status"], "insufficient")
        self.assertEqual(result["article_cluster"]["status"], "ok")
        self.assertIsNotNone(result["items"][0]["cluster_id"])

    def test_other_purposes_do_not_run_news_clustering(self) -> None:
        original = {
            "schema_version": "noteapp_complete/v1",
            "purpose": "social",
            "endpoint": "/v1/complete/social",
            "items": [{"platform": "LinkedIn", "url": "https://www.linkedin.com/in/example"}],
        }
        with (
            patch.object(dashboard, "cluster_news_items") as cluster,
            patch.object(dashboard, "decision_sentiment_summary") as sentiment,
        ):
            result = self.invoke(original, purpose="social")

        cluster.assert_not_called()
        sentiment.assert_not_called()
        self.assertNotIn("article_cluster", result)
        self.assertEqual(result["items"], original["items"])


if __name__ == "__main__":
    unittest.main()
