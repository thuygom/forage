from __future__ import annotations

import unittest
from unittest.mock import patch

from core.article_cluster import (
    DEFAULT_SIMILARITY_THRESHOLD,
    cluster_news_items,
    select_cluster_diverse_items,
)


def article(title: str, index: int, *, snippet: str = "") -> dict[str, object]:
    return {
        "title": title,
        "snippet": snippet,
        "article_url": f"https://news.example/article-{index}",
        "published_at": "2026-09-01T00:00:00Z",
    }


class ArticleClusterTest(unittest.TestCase):
    def test_default_is_threshold_based_and_does_not_require_k(self) -> None:
        result = cluster_news_items(
            [
                article("앱 서비스 기업 일정 관리 출시", 1),
                article("앱 서비스 기업 일정 관리 기능 공개", 2),
                article("HBM6 개발 양산 로드맵 발표", 3),
                article("HBM6 개발 양산 로드맵 공개", 4),
            ],
            identity_terms=["샘플코프", "SK하이닉스"],
        )

        self.assertEqual(result["method"], "centroid_rank_event_approval/v2")
        self.assertEqual(result["parameters"]["similarity_threshold"], DEFAULT_SIMILARITY_THRESHOLD)
        self.assertEqual(result["cluster_count"], 2)
        self.assertEqual([cluster["article_count"] for cluster in result["clusters"]], [2, 2])

    def test_company_name_is_removed_and_is_not_a_cluster_signal(self) -> None:
        result = cluster_news_items(
            [
                article("샘플코프 보도", 1),
                article("샘플코프 소식", 2),
            ],
            identity_terms=["샘플코프"],
        )

        self.assertEqual(result["cluster_count"], 0)
        self.assertEqual(result["unclustered_count"], 2)
        self.assertEqual(result["parameters"]["identity_terms_removed"], ["샘플코프"])


    def test_missing_date_does_not_disable_clustering(self) -> None:
        first = article("HBM6 개발 양산 계획", 1)
        second = article("HBM6 개발 양산 계획 공개", 2)
        second.pop("published_at")

        result = cluster_news_items([first, second], identity_terms=["SK하이닉스"])

        self.assertEqual(result["cluster_count"], 1)
        self.assertEqual(result["clustered_count"], 2)
        self.assertTrue(all(item["cluster_id"] for item in result["items"]))

    def test_cluster_diverse_selection_spreads_groups_then_round_robins(self) -> None:
        candidates = [
            article("앱 서비스 기업 일정 관리 출시", 1),
            article("앱 서비스 기업 일정 관리 기능 공개", 2),
            article("HBM6 개발 양산 로드맵 발표", 3),
            article("HBM6 개발 양산 로드맵 공개", 4),
        ]

        selected, stats = select_cluster_diverse_items(candidates, limit=3)
        first_round = cluster_news_items(selected[:2])

        self.assertEqual(len(selected), 3)
        self.assertEqual(first_round["cluster_count"], 2)
        self.assertEqual(stats["strategy"], "cluster_round_robin_v1")
        self.assertTrue(stats["applied"])
        self.assertEqual(stats["candidate_count"], 4)
        self.assertEqual(stats["group_count"], 2)
        self.assertEqual(stats["selected_group_count"], 2)
        self.assertEqual(stats["repeated_group_count"], 1)
        self.assertNotEqual(selected[0]["article_url"], selected[1]["article_url"])
        self.assertNotEqual(selected[1]["article_url"], selected[2]["article_url"])
        clustered = cluster_news_items(selected, group_assignments=stats["_selected_group_ids"])
        assigned_ids = [item["cluster_id"] for item in clustered["items"]]
        self.assertNotEqual(assigned_ids[0], assigned_ids[1])
        self.assertNotEqual(assigned_ids[1], assigned_ids[2])
        self.assertEqual(clustered["cluster_count"], 2)

        all_selected, all_stats = select_cluster_diverse_items(candidates, limit=4)
        self.assertEqual(len(all_selected), 4)
        self.assertTrue(all_stats["applied"])
        self.assertEqual(all_stats["_selected_group_ids"], ["cluster-001", "cluster-002", "cluster-001", "cluster-002"])

    def test_optional_model_failure_is_explicit_and_fails_soft(self) -> None:
        result = cluster_news_items(
            [article("HBM6 개발 양산 계획", 1), article("HBM6 개발 양산 계획 공개", 2)],
            identity_terms=["SK하이닉스"],
            embedding_model="intfloat/not-installed-in-test",
        )

        self.assertEqual(result["parameters"]["embedding_backend"], "tfidf_word_char_v1")
        self.assertTrue(result["warnings"])

    def test_window_bounds_cluster_span_and_assignments_cannot_bypass_it(self):
        items = [{**article("반도체 공급 계약 발표", i), "published_at": day} for i, day in enumerate(
            ["2026-01-01", "2026-03-22", "2026-06-10"])]
        for groups in (None, ["old-group"] * 3):
            result = cluster_news_items(items, group_assignments=groups, adjudicate=False)
            self.assertEqual([g["article_count"] for g in result["clusters"]], [2, 1])
            self.assertEqual(result["parameters"]["time_window_scope"], "entire_cluster_span")
            self.assertEqual(result["count"], 3)

    def test_high_similarity_and_existing_groups_still_require_event_approval(self):
        items = [article("반도체 공급 계약 발표", i) for i in range(2)]
        metadata = {"status": "applied", "pair_relations": [
            {"left": 1, "right": 0, "relation": "related_update", "confidence": .95}]}
        with patch("core.article_cluster.adjudicate_same_event_pairs", return_value=({(1, 0): False}, metadata)) as judge:
            result = cluster_news_items(items, group_assignments=["old-group"] * 2)
        self.assertEqual(judge.call_args.args[1], [(1, 0)])
        self.assertEqual(result["cluster_count"], 2)
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["event_relations"][0]["relation"], "related_update")
        self.assertEqual(result["event_relations"][0]["left_article_id"], result["items"][1]["article_id"])

    def test_conflict_with_any_member_prevents_transitive_merge(self):
        items = [article("반도체 공급 계약 발표", i) for i in range(3)]
        for last_pair in (False, None):
            decisions = {(1, 0): True, (2, 1): True}
            if last_pair is not None:
                decisions[(2, 0)] = last_pair
            with patch("core.article_cluster.adjudicate_same_event_pairs", return_value=(decisions, {"status": "applied"})):
                result = cluster_news_items(items)
            self.assertEqual([g["article_count"] for g in result["clusters"]], [2, 1])
            self.assertEqual(result["clusters"][0]["event_verification"], "confirmed_same_event")

    def test_non_anchor_conflict_cannot_be_overridden_by_anchor_approval(self):
        items = [article("반도체 공급 계약 발표", i) for i in range(3)]
        with patch("core.article_cluster.adjudicate_same_event_pairs", return_value=(
            {(1, 0): True, (2, 0): True, (2, 1): False}, {"status": "applied"})):
            result = cluster_news_items(items)
        self.assertEqual([g["article_count"] for g in result["clusters"]], [2, 1])

    def test_candidate_selection_is_local_and_keeps_singletons_and_noise(self):
        with patch("core.article_cluster.adjudicate_same_event_pairs") as judge:
            selected, stats = select_cluster_diverse_items(
                [article("기업명 보도", 1), article("기업명 소식", 2), article("기업명 신제품 출시", 3)],
                limit=3, identity_terms=["기업명"])
        judge.assert_not_called()
        self.assertEqual(len(selected), 3)
        self.assertEqual(len(set(stats["_selected_group_ids"])), 3)
        self.assertEqual(cluster_news_items([], adjudicate=False)["items"], [])
        one = cluster_news_items([article("신제품 출시", 1)], adjudicate=False)
        self.assertEqual(one["cluster_count"], 1)
        self.assertEqual(one["clusters"][0]["event_verification"], "singleton")
        noise = cluster_news_items([article("신제품 출시", 1), article("신제품 출시", 2)],
                                   group_assignments=[-1, -1], adjudicate=False)
        self.assertEqual(noise["cluster_count"], 2)

    def test_failed_or_disabled_semantics_are_not_claimed_as_verified(self):
        items = [article("반도체 공급 계약 발표", i) for i in range(2)]
        with patch("core.article_cluster.adjudicate_same_event_pairs", return_value=(
            {}, {"status": "baseline", "fallback_reason": "request_failed:TimeoutError"})):
            result = cluster_news_items(items)
        self.assertEqual(result["cluster_count"], 1)
        self.assertEqual(result["clusters"][0]["event_verification"], "lexical_only")
        self.assertEqual(result["decision_adjudication"]["fallback_reason"], "request_failed:TimeoutError")


if __name__ == "__main__":
    unittest.main()
