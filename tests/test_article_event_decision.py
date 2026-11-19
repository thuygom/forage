"""Event relation contracts; no external inference or corpus accuracy claims."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from core import article_event_decision as event
from core.article_cluster import cluster_news_items


class EventRelationTest(unittest.TestCase):
    def call(self, answers, articles=None, pairs=None):
        client = SimpleNamespace(available=True, provider="openai", operation="decisions", model="fixture",
                                 last_usage={}, ask=Mock(return_value=answers))
        with patch.object(event, "create_client", return_value=client), patch.object(event, "_enabled", return_value=True), \
                patch.object(event, "_FAILED_UNTIL", 0):
            result = event.adjudicate_same_event_pairs(articles or [{"title": "a"}, {"title": "b"}],
                                                      pairs or [(0, 1)])
        return result, client

    def test_only_same_event_allows_merge_and_uncertainty_is_explicit(self):
        for relation in event.EVENT_RELATIONS:
            with self.subTest(relation=relation):
                (decisions, metadata), client = self.call({"q0": {
                    "type": "choice", "choice": relation, "confidence": .95}})
                self.assertEqual(decisions, {(0, 1): relation == "same_event"})
                self.assertEqual(metadata["pair_relations"][0]["relation"], relation)
                self.assertEqual(metadata["fallback_pair_count"], 0)
                client.ask.assert_called_once()

    def test_low_confidence_same_event_is_withheld_not_lexically_rescued(self):
        (decisions, metadata), _ = self.call({"q0": {"type": "choice", "choice": "same_event", "confidence": .4}})
        self.assertEqual(decisions, {(0, 1): False})
        self.assertEqual(metadata["uncertain_count"], 1)

    def test_low_confidence_same_event_needs_named_object_and_no_conflict(self):
        left = {"title": "카카오, 통합 구독 서비스 '카카오멤버십' 출시",
                "published_at": "2026-10-01T08:00:00+00:00"}
        right = {"title": "카카오, 통합 멤버십 선착순 가입",
                 "snippet": "카카오가 '카카오멤버십'을 출시한다.",
                 "published_at": "2026-10-01T09:00:00+00:00"}
        answer = {"type": "choice", "choice": "same_event", "confidence": .52,
                  "probabilities": {"same_event": .64, "related_update": .03,
                                    "different_event": .03, "uncertain": .30}}
        self.assertTrue(event._corroborated_same_event(left, right, answer, ['카카오']))
        for changed in (
            {**right, 'published_at': '2026-11-01T09:00:00+00:00'},
            {**right, 'title': "카카오, '카카오멤버십' 리콜 소송"},
            {**right, 'title': "카카오, '다른 서비스' 선착순 가입", 'snippet': ''},
            {**right, 'published_at': ''},
        ):
            self.assertFalse(event._corroborated_same_event(left, changed, answer, ['카카오']))
        self.assertFalse(event._corroborated_same_event(left, right, answer, []))
        risky = {**answer, 'probabilities': {'same_event': .64, 'related_update': .2,
                                            'different_event': .03, 'uncertain': .13}}
        self.assertFalse(event._corroborated_same_event(left, right, risky, ['카카오']))

    def test_low_confidence_same_event_cannot_merge_different_counterparties_or_quarters(self):
        answer = {"type": "choice", "choice": "same_event", "confidence": .6,
                  "probabilities": {"same_event": .7, "related_update": .02,
                                    "different_event": .03, "uncertain": .25}}
        base = {"published_at": "2026-10-01T00:00:00Z"}
        for left, right in (("기업, 알파와 '로보틱스' 공급 계약", "기업, 베타와 '로보틱스' 공급 계약"),
                            ("기업, '로보틱스' 1분기 실적 발표", "기업, '로보틱스' 2분기 실적 발표")):
            self.assertFalse(event._corroborated_same_event({**base, 'title': left}, {**base, 'title': right}, answer, ['기업']))

    def test_corroborated_duplicate_is_grouped_without_discarding_articles(self):
        items = [{"title": "카카오 통합 구독 '카카오멤버십' 출시", "url": "https://news.example/a",
                  "snippet": "카카오멤버십을 출시하고 가입을 시작했다.", "published_at": "2026-10-01T08:00:00Z"},
                 {"title": "카카오 통합 멤버십 선착순 가입", "url": "https://news.example/b",
                  "snippet": "카카오가 '카카오멤버십'을 출시했다.", "published_at": "2026-10-01T09:00:00Z"}]
        answer = {"type": "choice", "choice": "same_event", "confidence": .52,
                  "probabilities": {"same_event": .64, "related_update": .03,
                                    "different_event": .03, "uncertain": .30}}
        client = SimpleNamespace(available=True, provider="openai", operation="decisions", model="fixture",
                                 last_usage={}, ask=Mock(return_value={"q0": answer}))
        with patch.object(event, "create_client", return_value=client), patch.object(event, "_enabled", return_value=True), \
                patch.object(event, "_FAILED_UNTIL", 0):
            result = cluster_news_items(items, identity_terms=['카카오'])
        self.assertEqual(result['cluster_count'], 1)
        self.assertEqual(result['count'], 2)
        self.assertEqual(result['decision_adjudication']['pair_relations'][0]['decision_basis'],
                         'model_probability_and_named_object')

    def test_untyped_nonfinite_or_out_of_range_answers_never_approve(self):
        invalid = [{"type": "choice", "choice": "same_event", "confidence": value}
                   for value in (float("nan"), float("inf"), True, "0.99", -1, 1.2)]
        invalid += [{"type": "choice", "choice": "No match", "confidence": .99},
                    {"type": "noul", "noul": .99}, {}]
        for answer in invalid:
            with self.subTest(answer=answer):
                (decisions, metadata), _ = self.call({"q0": answer})
                self.assertEqual(decisions, {})
                self.assertEqual(metadata["decided_pair_count"], 0)
                self.assertEqual(metadata["fallback_reason"], "low_confidence_or_incomplete_answers")

    def test_body_and_target_context_survive_present_but_uninformative_snippet(self):
        articles = [{"title": "계약 관련 기사", "snippet": "사업 협력 소식",
                     "article_text_preview": "기존 계약과 별도로 새 소송이 제기됐다.",
                     "target_mention_contexts": ["대상 회사는 새로운 판결의 당사자다."]}, {"title": "두 번째 기사"}]
        _, client = self.call({}, articles)
        state, questions = client.ask.call_args.args
        self.assertIn("새 소송", state["articles"][0]["body"])
        self.assertIn("새로운 판결", state["articles"][0]["mention_contexts"][0])
        self.assertEqual(questions["q0"]["type"], "choice")
        self.assertEqual(set(questions["q0"]["criteria"]), set(event.EVENT_RELATIONS))

    def test_pair_budget_is_one_call_and_reports_unreviewed_pairs(self):
        pairs = [(i, i + 1) for i in range(60)]
        replies = {f"q{i}": {"type": "choice", "choice": "same_event", "confidence": .9} for i in range(50)}
        (decisions, metadata), client = self.call(replies, [{"title": str(i)} for i in range(61)], pairs)
        client.ask.assert_called_once()
        self.assertEqual(len(client.ask.call_args.args[1]), 50)
        self.assertEqual(len(decisions), 50)
        self.assertEqual(metadata["total_candidate_pair_count"], 60)
        self.assertEqual(metadata["fallback_pair_count"], 10)

    def test_explicit_uncertainty_keeps_high_similarity_articles_separate(self):
        client = SimpleNamespace(available=True, provider="openai", operation="decisions", model="fixture",
                                 last_usage={}, ask=Mock(return_value={"q0": {
                                     "type": "choice", "choice": "uncertain", "confidence": .99}}))
        with patch.object(event, "create_client", return_value=client), patch.object(event, "_enabled", return_value=True), \
                patch.object(event, "_FAILED_UNTIL", 0):
            result = cluster_news_items([{"title": "신제품 출시 계약 발표", "url": f"https://example.org/{i}"} for i in range(2)])
        self.assertEqual(result["cluster_count"], 2)
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["event_relations"][0]["relation"], "uncertain")


if __name__ == "__main__":
    unittest.main()
