from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from core.connectors.apify import ApifyLinkedInProfileSearchClient
from core.connectors.factory import create_search_client


class ApifyLinkedInProfileSearchClientTest(unittest.TestCase):



    def test_company_url_filter_and_matched_filters_are_preserved(self) -> None:
        client = object.__new__(ApifyLinkedInProfileSearchClient)

        payload = client._request_payload(
            "Gildong Hong",
            limit=5,
            filters={"currentCompanies": ["https://www.linkedin.com/company/samplecorp"]},
        )
        safe = client._safe_payload(
            {"name": "Gildong Hong"},
            matched_filters=client._matched_filters_from_payload(payload),
        )

        self.assertEqual(payload["currentCompanies"], ["https://www.linkedin.com/company/samplecorp"])
        self.assertEqual(safe["matched_filters"]["currentCompanies"], ["https://www.linkedin.com/company/samplecorp"])

    def test_factory_creates_connector(self) -> None:
        with patch("core.connectors.apify.secret_for_env", return_value="apify-token"):
            client = create_search_client("apify_linkedin_profile_search")

        self.assertIsInstance(client, ApifyLinkedInProfileSearchClient)

    def test_sanitizes_contact_fields_from_payload(self) -> None:
        client = object.__new__(ApifyLinkedInProfileSearchClient)
        item = {
            "name": "Jane Example",
            "headline": "Founder",
            "email": "jane@example.com",
            "phoneNumber": "+1 555 123 4567",
            "description": "Reach jane@example.com for sales.",
        }

        safe = client._safe_payload(item)

        self.assertEqual(safe["name"], "Jane Example")
        self.assertEqual(safe["headline"], "Founder")
        self.assertNotIn("email", safe)
        self.assertNotIn("phoneNumber", safe)
        self.assertEqual(safe["description"], "[redacted:email]")

    def test_maps_short_actor_position_and_nested_location(self) -> None:
        client = object.__new__(ApifyLinkedInProfileSearchClient)

        records = client._records_from_payload(
            [
                {
                    "name": "김철수",
                    "linkedinUrl": "https://www.linkedin.com/in/example",
                    "position": "(주)샘플코프 대표이사",
                    "location": {"linkedinText": "Daechi-dong"},
                }
            ],
            query="김철수 샘플코프",
            query_intent="linkedin_profile_finder",
        )

        self.assertEqual(records[0].title, "김철수")
        self.assertEqual(records[0].snippet, "(주)샘플코프 대표이사 · Daechi-dong")
        self.assertEqual(records[0].raw_payload_json["normalized_profile"]["headline"], "(주)샘플코프 대표이사")

    def test_retries_one_transient_empty_actor_dataset(self) -> None:
        client = object.__new__(ApifyLinkedInProfileSearchClient)
        client.api_token = "apify-token"
        client.actor_id = client.default_actor_id
        empty = MagicMock(status_code=200, headers={})
        empty.json.return_value = []
        found = MagicMock(status_code=200, headers={})
        found.json.return_value = [
            {
                "name": "김철수",
                "linkedinUrl": "https://www.linkedin.com/in/example",
                "position": "(주)샘플코프 대표이사",
            }
        ]
        http = MagicMock()
        http.__enter__.return_value = http
        http.post.side_effect = [empty, found]

        with patch("core.connectors.apify.httpx.Client", return_value=http), patch("core.connectors.apify.record_api_usage") as usage, \
             patch.dict("os.environ", {"WEB_SEARCH_RESOURCE_CACHE_DISABLED": "1"}):
            records = client.search_with_filters("김철수", filters={"schools": ["Hansung University"]}, limit=1)

        self.assertEqual(len(records), 1)
        self.assertEqual(http.post.call_count, 2)
        self.assertTrue(http.post.call_args_list[0].kwargs["json"]["strictSearch"])
        self.assertFalse(http.post.call_args_list[1].kwargs["json"]["strictSearch"])
        self.assertTrue(usage.call_args.kwargs["metadata"]["empty_result_retried"])

    def test_relaxed_retry_drops_a_different_person(self) -> None:
        client = object.__new__(ApifyLinkedInProfileSearchClient)

        items = client._matching_name_items(
            [
                {"name": "Satya Nadella", "linkedinUrl": "https://www.linkedin.com/in/satya-nadella"},
                {"name": "Sathya Nadella", "linkedinUrl": "https://www.linkedin.com/in/someone-else"},
            ],
            {"firstName": "Satya", "lastName": "Nadella"},
        )

        self.assertEqual([item["name"] for item in items], ["Satya Nadella"])


if __name__ == "__main__":
    unittest.main()
