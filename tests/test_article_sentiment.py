from __future__ import annotations

import hashlib
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from core import article_sentiment
from scripts import serve_crawl_dashboard as dashboard


class FakeRuntime:
    model = "test-koelectra-int8"

    def __init__(self, probabilities: list[list[float]] | None = None) -> None:
        self.probabilities = probabilities or [[0.04, 0.06, 0.9]]
        self.masked_texts: list[str] = []

    def predict(self, masked_texts: list[str]) -> list[list[float]]:
        self.masked_texts = masked_texts
        return self.probabilities


class ArticleSentimentTest(unittest.TestCase):
    def setUp(self) -> None:
        # The local model is retired by default; these tests exercise its opt-in path.
        patcher = patch.dict("os.environ", {"WEB_SEARCH_ARTICLE_SENTIMENT_DISABLED": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_local_model_is_disabled_by_default(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            self.assertTrue(article_sentiment.article_sentiment_disabled())


    @unittest.skipUnless(article_sentiment.article_sentiment_readiness()["ready"], "sentiment runtime not installed")
    def test_bundled_model_smoke_handles_direction_and_multiple_targets(self) -> None:
        article_sentiment.reset_article_sentiment_runtime()
        clear_items = [
            {"item_id": "positive", "title": "삼성전자, 역대 최대 실적 달성하며 신규 공급계약 체결"},
            {"item_id": "negative", "title": "삼성전자, 대규모 리콜과 영업손실 발생"},
        ]
        _summary, clear = article_sentiment.evaluate_article_sentiment_batch("삼성전자", clear_items)
        self.assertEqual(clear["positive"]["label"], "positive")
        self.assertEqual(clear["negative"]["label"], "negative")

        sentence = "삼성물산은 삼성전자의 설비투자에 힘입어 1.4조원의 그룹공사를 수주했다."
        material = article_sentiment.evaluate_article_sentiment_batch(
            "삼성물산", [{"item_id": "same", "title": sentence}]
        )[1]["same"]
        electronics = article_sentiment.evaluate_article_sentiment_batch(
            "삼성전자", [{"item_id": "same", "title": sentence}]
        )[1]["same"]
        self.assertEqual(material["label"], "positive")
        self.assertEqual(electronics["label"], "neutral")

    def test_target_masking_marks_only_the_requested_entity(self) -> None:
        sentence = "삼성물산은 성장했고 삼성전자는 보합이었다."
        self.assertEqual(
            article_sentiment.mask_sentiment_target(sentence, "삼성전자"),
            "삼성물산은 성장했고 [TGT]는 보합이었다.",
        )

    def test_target_absence_is_insufficient_without_running_the_model(self) -> None:
        with patch.object(article_sentiment, "get_article_sentiment_runtime") as load_runtime:
            summary, annotations = article_sentiment.evaluate_article_sentiment_batch(
                "Example Corp",
                [{"item_id": "r1", "title": "Another company wins contract"}],
            )

        self.assertEqual(summary["status"], "insufficient")
        self.assertEqual(annotations["r1"]["status"], "insufficient")
        self.assertIsNone(annotations["r1"]["label"])
        load_runtime.assert_not_called()

    def test_local_batch_returns_probabilities_score_and_intensity(self) -> None:
        runtime = FakeRuntime([[0.04, 0.06, 0.9]])
        with patch.object(article_sentiment, "get_article_sentiment_runtime", return_value=runtime):
            summary, annotations = article_sentiment.evaluate_article_sentiment_batch(
                "Example Corp",
                [{"item_id": "r1", "title": "Example Corp wins a new contract"}],
            )

        self.assertEqual(summary["items_scored"], 1)
        self.assertEqual(annotations["r1"]["label"], "positive")
        self.assertEqual(annotations["r1"]["score"], 0.86)
        self.assertEqual(annotations["r1"]["intensity"], 5)
        self.assertEqual(annotations["r1"]["probabilities"]["positive"], 0.9)
        self.assertIn("[TGT]", runtime.masked_texts[0])
        self.assertNotIn("Example Corp", runtime.masked_texts[0])

    def test_neutral_prediction_has_zero_intensity(self) -> None:
        runtime = FakeRuntime([[0.1, 0.8, 0.1]])
        with patch.object(article_sentiment, "get_article_sentiment_runtime", return_value=runtime):
            _summary, annotations = article_sentiment.evaluate_article_sentiment_batch(
                "Example Corp",
                [{"item_id": "r1", "title": "Example Corp holds annual meeting"}],
            )

        self.assertEqual(annotations["r1"]["label"], "neutral")
        self.assertEqual(annotations["r1"]["intensity"], 0)

    def test_low_confidence_direction_is_abstained_without_extra_model_call(self) -> None:
        runtime = FakeRuntime([[0.42, 0.35, 0.23]])
        with patch.object(article_sentiment, "get_article_sentiment_runtime", return_value=runtime):
            summary, annotations = article_sentiment.evaluate_article_sentiment_batch(
                "Example Corp",
                [{"item_id": "r1", "title": "Example Corp faces a difficult quarter"}],
            )

        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["items_inferred"], 1)
        self.assertEqual(summary["items_scored"], 0)
        self.assertEqual(summary["items_uncertain"], 1)
        self.assertEqual(annotations["r1"]["status"], "uncertain")
        self.assertIsNone(annotations["r1"]["label"])
        self.assertEqual(annotations["r1"]["model_label"], "negative")
        self.assertEqual(len(runtime.masked_texts), 1)

    def test_close_directional_prediction_is_abstained_by_margin(self) -> None:
        runtime = FakeRuntime([[0.01, 0.44, 0.55]])
        with patch.object(article_sentiment, "get_article_sentiment_runtime", return_value=runtime):
            _summary, annotations = article_sentiment.evaluate_article_sentiment_batch(
                "Example Corp",
                [{"item_id": "r1", "title": "Example Corp reports a mixed update"}],
            )

        self.assertEqual(annotations["r1"]["status"], "uncertain")
        self.assertIsNone(annotations["r1"]["label"])
        self.assertEqual(annotations["r1"]["model_label"], "positive")
        self.assertIn("directional margin", annotations["r1"]["reason"])

    def test_runtime_failure_is_fail_soft(self) -> None:
        with patch.object(
            article_sentiment,
            "get_article_sentiment_runtime",
            side_effect=RuntimeError("model unavailable"),
        ):
            summary, annotations = article_sentiment.evaluate_article_sentiment_batch(
                "Example Corp",
                [{"item_id": "r1", "title": "Example Corp wins contract"}],
            )

        self.assertEqual(summary["status"], "error")
        self.assertEqual(annotations["r1"]["status"], "error")
        self.assertIsNone(annotations["r1"]["confidence"])

    def test_plain_search_never_runs_article_sentiment(self) -> None:
        class FakeRecord:
            def to_dict(self) -> dict[str, object]:
                return {
                    "result_id": "r1",
                    "source": "naver_news",
                    "title": "Example Corp wins contract",
                    "url": "https://news.example/r1",
                    "snippet": "New customer deal",
                }

        class FakeSearchClient:
            def search(self, *args: object, **kwargs: object) -> list[FakeRecord]:
                return [FakeRecord()]

        class Handler(dashboard.DashboardHandler):
            headers: dict[str, str] = {}

            def __init__(self) -> None:
                self.response: dict[str, object] | None = None

            def send_json(self, payload: object, *, status: int = 200) -> None:
                self.response = payload

        handler = Handler()
        with (
            patch.object(dashboard, "create_search_client", return_value=FakeSearchClient()),
            patch.object(dashboard, "usage_snapshot_for_provider", return_value={}),
            patch.object(dashboard, "evaluate_article_sentiment_batch") as classify,
        ):
            handler.send_search_response(
                "naver_news",
                {"query": "Example Corp", "article_sentiment": True},
            )

        assert handler.response is not None
        self.assertNotIn("article_sentiment", handler.response)
        self.assertNotIn("article_sentiment", handler.response["records"][0])
        classify.assert_not_called()

    def test_complete_news_uses_company_search_keyword_not_person_context_as_target(self) -> None:
        class Handler(dashboard.DashboardHandler):
            headers: dict[str, str] = {}

            def __init__(self) -> None:
                self.response: dict[str, object] | None = None

            def send_json(self, payload: object, *, status: int = 200) -> None:
                self.response = payload

        result = {
            "purpose": "news",
            "query": "Example Corp Jane CEO",
            "search_keyword": "Example Corp",
            "request": {"company": {"회사명": "Example Corp"}},
            "items": [
                {
                    "title": "Example Corp faces investigation",
                    "article_url": "https://news.example/n1",
                    "snippet": "Regulator opens a case",
                }
            ],
        }
        annotation = {"status": "ok", "label": "negative", "intensity": 4, "target": "Example Corp",
                      "method": article_sentiment.DECISION_SENTIMENT_METHOD}
        result["items"][0]["article_sentiment"] = dict(annotation)
        handler = Handler()
        with (
            patch.object(dashboard, "complete_for_purpose", return_value=result),
            patch.object(dashboard, "cached_news_result", side_effect=lambda key, compute: (compute(), False)),
            patch.object(dashboard, "record_api_usage", lambda *args, **kwargs: None),
            patch.object(dashboard, "decision_sentiment_summary",
                         wraps=article_sentiment.decision_sentiment_summary) as classify,
        ):
            handler.handle_noteapp_complete(
                "/v1/complete/news",
                {
                    "company": {"회사명": "Example Corp"},
                },
            )

        assert handler.response is not None
        self.assertEqual(handler.response["items"][0]["article_sentiment"], annotation)
        self.assertEqual(handler.response["article_sentiment"]["target"], "Example Corp")
        self.assertNotIn("sentiment_target", handler.response["request"])
        classify.assert_called_once()
        self.assertEqual(classify.call_args.args[0], "Example Corp")


if __name__ == "__main__":
    unittest.main()
