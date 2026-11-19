from __future__ import annotations

import unittest

from scripts.evaluate_article_cluster import b_cubed_metrics, evaluate_payload, pairwise_metrics


def item(title: str, index: int, gold: str) -> dict[str, object]:
    return {
        "title": title,
        "article_url": f"https://news.example/article-{index}",
        "published_at": "2026-09-01T00:00:00Z",
        "gold_event_id": gold,
    }


class ArticleClusterEvaluationTest(unittest.TestCase):
    def test_pairwise_and_b_cubed_perfect_partition(self) -> None:
        labels = ["a", "a", "b", "b"]

        pairwise = pairwise_metrics(labels, labels)
        b_cubed = b_cubed_metrics(labels, labels)

        self.assertEqual(pairwise["pair_count"], 6)
        self.assertEqual(pairwise["f1"], 1.0)
        self.assertEqual(b_cubed["f1"], 1.0)

    def test_evaluation_strips_gold_label_before_prediction_and_reports_metrics(self) -> None:
        result = evaluate_payload(
            {
                "query": "테스트 기업 뉴스",
                "identity_terms": ["테스트 기업"],
                "items": [
                    item("HBM6 개발 양산 계획 발표", 1, "hbm6"),
                    item("HBM6 개발 양산 계획 공개", 2, "hbm6"),
                    item("배터리 재활용 공장 착공", 3, "battery"),
                    item("배터리 재활용 공장 준공", 4, "battery"),
                ],
            }
        )

        self.assertEqual(result["schema_version"], "article_cluster_eval/v1")
        self.assertEqual(result["gold"]["item_count"], 4)
        self.assertGreaterEqual(result["metrics"]["pairwise"]["f1"], 0.5)
        self.assertEqual(result["result"]["items"][0]["gold_event_id"], "hbm6")

    def test_unclustered_articles_are_evaluated_as_singletons(self) -> None:
        result = evaluate_payload(
            {
                "items": [
                    item("테스트 기업", 1, "event-a"),
                    item("테스트 기업", 2, "event-a"),
                ]
            },
            identity_terms=["테스트 기업"],
        )

        self.assertEqual(result["prediction"]["unclustered_count"], 2)
        self.assertEqual(result["prediction"]["effective_cluster_count"], 2)
        self.assertEqual(result["metrics"]["pairwise"]["recall"], 0.0)

    def test_fixture_cannot_silently_exceed_cluster_limit(self) -> None:
        with self.assertRaisesRegex(ValueError, "at most 2"):
            evaluate_payload(
                {"items": [item("기사", index, str(index)) for index in range(3)]},
                max_articles=2,
            )


if __name__ == "__main__":
    unittest.main()
