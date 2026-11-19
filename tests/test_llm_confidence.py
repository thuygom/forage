from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

from core import llm_confidence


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
    def __init__(self, *, timeout: float) -> None:
        self.timeout = timeout

    def __enter__(self) -> "FakeClient":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def post(self, url: str, *, headers: dict[str, str], json: dict[str, object]) -> FakeResponse:
        self.last_url = url
        self.last_headers = headers
        self.last_json = json
        return FakeResponse(
            {
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": '{"items":[{"item_id":"r1","confidence":0.84,"confidence_reason":"title and snippet match","relation":"likely","matched_signals":["title"],"missing_or_uncertain":[]}]}',
                            }
                        ],
                    }
                ],
                "usage": {"input_tokens": 100, "output_tokens": 40, "total_tokens": 140},
            }
        )


class LlmConfidenceTest(unittest.TestCase):
    def test_responses_url_can_use_internal_gateway(self) -> None:
        with patch.dict(os.environ, {"WEB_SEARCH_OPENAI_RESPONSES_URL": "http://127.0.0.1:9189/llm/web-search/v1/responses"}):
            self.assertEqual(
                llm_confidence.openai_responses_url(),
                "http://127.0.0.1:9189/llm/web-search/v1/responses",
            )

    def test_missing_key_skips_without_network(self) -> None:
        with patch.object(llm_confidence, "secret_for_env", return_value=None):
            summary, annotations = llm_confidence.evaluate_confidence_batch(
                {"query": "OpenAI"},
                [{"item_id": "r1", "title": "OpenAI"}],
            )

        self.assertEqual(summary["status"], "skipped")
        self.assertEqual(annotations["r1"]["status"], "skipped")
        self.assertIn("OPENAI_API_KEY", annotations["r1"]["confidence_reason"])

    def test_success_maps_structured_output_by_item_id(self) -> None:
        with (
            patch.object(llm_confidence, "secret_for_env", return_value="sk-test"),
            patch.object(llm_confidence.httpx, "Client", FakeClient),
            patch.object(llm_confidence, "record_api_usage", lambda *args, **kwargs: None),
        ):
            summary, annotations = llm_confidence.evaluate_confidence_batch(
                {"query": "OpenAI"},
                [{"item_id": "r1", "title": "OpenAI", "snippet": "AI research company"}],
            )

        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["items_scored"], 1)
        self.assertEqual(summary["usage"]["total_tokens"], 140)
        self.assertEqual(annotations["r1"]["confidence"], 0.84)
        self.assertEqual(annotations["r1"]["relation"], "likely")

    def test_responses_payload_uses_schema_and_compacts_items(self) -> None:
        payload = llm_confidence.build_responses_payload(
            "gpt-5.4-nano",
            {"query": "OpenAI"},
            [{"item_id": "r1", "title": "T" * 400, "snippet": "S"}],
        )
        user_content = json.loads(payload["input"][0]["content"])

        self.assertEqual(payload["text"]["format"]["type"], "json_schema")
        self.assertEqual(payload["text"]["verbosity"], "low")
        self.assertEqual(payload["reasoning"]["effort"], "low")
        self.assertLessEqual(len(user_content["items"][0]["title"]), 303)

    def test_usage_context_headers_are_internal_metadata_only(self) -> None:
        headers = llm_confidence.llm_usage_headers(
            {
                "tenant_id": "tenant-a",
                "tenant_label": "Tenant A",
                "user_id": "user-a",
                "user_label": "Alice",
                "workflow": "note_app",
            }
        )

        self.assertEqual(headers["X-Tenant-ID"], "tenant-a")
        self.assertEqual(headers["X-Tenant-Label"], "Tenant A")
        self.assertEqual(headers["X-User-ID"], "user-a")
        self.assertEqual(headers["X-User-Label"], "Alice")
        self.assertEqual(headers["X-LLM-Workflow"], "note_app")
        self.assertEqual(headers["X-LLM-Source"], "web_search_agent")


if __name__ == "__main__":
    unittest.main()
