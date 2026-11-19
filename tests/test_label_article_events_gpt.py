from __future__ import annotations

import json as jsonlib
import unittest
from unittest.mock import patch

from scripts import label_article_events_gpt as labeler


class FakeResponse:
    status_code = 200
    headers = {}

    def __init__(self, payload: dict[str, object]) -> None:
        self.payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, object]:
        return self.payload


class FakeClient:
    calls: list[dict[str, object]] = []

    def __init__(self, *, timeout: float) -> None:
        self.timeout = timeout

    def __enter__(self) -> "FakeClient":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def post(self, url: str, *, headers: dict[str, str], json: dict[str, object]) -> FakeResponse:
        self.calls.append({"url": url, "headers": headers, "json": json})
        content = {
            "groups": [
                {
                    "group_id": "g1",
                    "event_summary": "HBM6 개발 계획 발표",
                    "confidence": 0.91,
                    "evidence": ["title: HBM6 개발 계획"],
                    "ambiguous": False,
                    "ambiguity_reason": "",
                    "item_ids": ["item-001", "item-002"],
                }
            ]
        }
        return FakeResponse(
            {
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": jsonlib.dumps(content, ensure_ascii=False)}],
                    }
                ],
                "usage": {"input_tokens": 100, "output_tokens": 80, "total_tokens": 180},
            }
        )


class LabelArticleEventsGptTest(unittest.TestCase):
    def setUp(self) -> None:
        FakeClient.calls = []

    def test_payload_contains_structured_schema_and_not_gold_fields(self) -> None:
        payload = labeler.build_event_label_payload(
            "gpt-5.6-luna",
            query="테스트 기업 뉴스",
            identity_terms=["테스트 기업"],
            items=[
                {
                    "item_id": "item-001",
                    "title": "기사",
                    "snippet": "요약",
                    "article_text_preview": "",
                    "source": "언론",
                    "url_host": "example.test",
                    "published_at": "2026-09-01",
                    "search_query": "테스트 기업 뉴스",
                    "identity_context": "테스트 기업",
                }
            ],
        )

        user_data = jsonlib.loads(payload["input"][0]["content"])
        self.assertEqual(payload["text"]["format"]["type"], "json_schema")
        self.assertTrue(payload["store"] is False)
        self.assertEqual(user_data["items"][0]["item_id"], "item-001")
        self.assertNotIn("gold_event_id", user_data["items"][0])

    def test_parser_requires_exact_item_partition(self) -> None:
        valid = jsonlib.dumps(
            {
                "groups": [
                    {
                        "group_id": "g1",
                        "event_summary": "사건",
                        "confidence": 0.5,
                        "evidence": [],
                        "ambiguous": True,
                        "ambiguity_reason": "snippet only",
                        "item_ids": ["item-001"],
                    },
                    {
                        "group_id": "g2",
                        "event_summary": "다른 사건",
                        "confidence": 0.8,
                        "evidence": ["title"],
                        "ambiguous": False,
                        "ambiguity_reason": "",
                        "item_ids": ["item-002"],
                    },
                ]
            },
            ensure_ascii=False,
        )
        groups = labeler.parse_event_groups(valid, ["item-001", "item-002"])
        self.assertEqual(len(groups), 2)

        missing = jsonlib.dumps({"groups": jsonlib.loads(valid)["groups"][:1]}, ensure_ascii=False)
        with self.assertRaisesRegex(ValueError, "omitted item_ids"):
            labeler.parse_event_groups(missing, ["item-001", "item-002"])

    def test_label_fixture_keeps_proposals_separate_from_gold(self) -> None:
        payload = {
            "query": "테스트 기업 뉴스",
            "items": [
                {
                    "source_item_id": "db-id-1",
                    "title": "HBM6 개발 계획 발표",
                    "snippet": "첫 기사",
                    "article_url": "https://example.test/1",
                    "published_at": "2026-09-01",
                    "gold_event_id": "human-event-1",
                },
                {
                    "source_item_id": "db-id-2",
                    "title": "HBM6 개발 계획 공개",
                    "snippet": "둘째 기사",
                    "article_url": "https://example.test/2",
                    "published_at": "2026-09-01",
                },
            ],
        }
        with (
            patch.object(labeler, "secret_for_env", return_value="sk-test"),
            patch.object(labeler.httpx, "Client", FakeClient),
        ):
            result = labeler.label_fixture(payload, endpoint="http://test/responses")

        self.assertEqual(len(FakeClient.calls), 1)
        sent_items = jsonlib.loads(FakeClient.calls[0]["json"]["input"][0]["content"])["items"]
        self.assertEqual([item["item_id"] for item in sent_items], ["item-001", "item-002"])
        self.assertEqual(result["items"][0]["gold_event_id"], "human-event-1")
        self.assertEqual(result["items"][0]["proposed_event_id"], "batch-001-event-001")
        self.assertEqual(result["items"][1]["proposed_event_id"], "batch-001-event-001")
        self.assertTrue(result["labeling"]["human_review_required"])
        self.assertFalse(result["labeling"]["gold_labels_written"])
        self.assertEqual(result["labeling"]["batches"][0]["usage"]["total_tokens"], 180)

    def test_default_safety_limit_rejects_large_candidate_pool(self) -> None:
        with self.assertRaisesRegex(ValueError, "safety limit"):
            labeler.label_fixture(
                {"items": [{"title": "기사"} for _ in range(51)]},
                api_key="sk-test",
            )


if __name__ == "__main__":
    unittest.main()
