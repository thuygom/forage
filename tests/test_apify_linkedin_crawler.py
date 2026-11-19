from __future__ import annotations

import unittest

from core.crawlers import ApifyLinkedInCrawler, RobotsDeniedError
from core.search import SearchAgentError


class ApifyLinkedInCrawlerTest(unittest.TestCase):
    def test_allows_only_explicit_public_linkedin_urls(self) -> None:
        crawler = object.__new__(ApifyLinkedInCrawler)

        self.assertEqual(
            crawler._validate_linkedin_url("https://www.linkedin.com/in/example/"),
            "https://www.linkedin.com/in/example/",
        )
        self.assertEqual(
            crawler._validate_linkedin_url("https://www.linkedin.com/company/openai/"),
            "https://www.linkedin.com/company/openai/",
        )

        with self.assertRaises(RobotsDeniedError):
            crawler._validate_linkedin_url("https://www.linkedin.com/jobs/view/123")
        with self.assertRaises(RobotsDeniedError):
            crawler._validate_linkedin_url("https://www.linkedin.com/feed/")
        with self.assertRaises(RobotsDeniedError):
            crawler._validate_linkedin_url("https://example.com/in/example")

    def test_template_replaces_url_placeholder(self) -> None:
        crawler = object.__new__(ApifyLinkedInCrawler)
        crawler.input_template = '{"startUrls":[{"url":"{url}"}],"maxItems":1}'

        payload = crawler._build_input("https://www.linkedin.com/company/openai/")

        self.assertEqual(payload["startUrls"][0]["url"], "https://www.linkedin.com/company/openai/")
        self.assertEqual(payload["maxItems"], 1)

    def test_template_must_be_json_object(self) -> None:
        crawler = object.__new__(ApifyLinkedInCrawler)
        crawler.input_template = '["{url}"]'

        with self.assertRaises(SearchAgentError):
            crawler._build_input("https://www.linkedin.com/company/openai/")

    def test_default_profile_actor_input_matches_actor_schema(self) -> None:
        crawler = object.__new__(ApifyLinkedInCrawler)
        crawler.input_template = None
        crawler.actor_id = crawler.default_actor_id

        payload = crawler._build_input("https://www.linkedin.com/in/example/")

        self.assertEqual(payload["profileScraperMode"], "Profile details no email ($4 per 1k)")
        self.assertEqual(payload["urls"], ["https://www.linkedin.com/in/example/"])
        self.assertEqual(set(payload), {"profileScraperMode", "urls"})

    def test_company_url_uses_dedicated_company_actor_schema(self) -> None:
        crawler = object.__new__(ApifyLinkedInCrawler)
        crawler.input_template = None
        crawler.company_input_template = None
        crawler.actor_id = crawler.default_actor_id
        crawler.company_actor_id = crawler.default_company_actor_id

        url = "https://www.linkedin.com/company/nvidia/"

        self.assertEqual(crawler._actor_id_for_url(url), "harvestapi/linkedin-company")
        self.assertEqual(crawler._build_input(url), {"companies": [url]})

    def test_full_profile_title_and_text_mapping(self) -> None:
        crawler = object.__new__(ApifyLinkedInCrawler)
        items = [
            {
                "firstName": "철수",
                "lastName": "김",
                "headline": "(주)샘플코프 대표이사",
                "currentPosition": [{"companyName": "(주)샘플코프"}],
                "experience": [{"position": "대표이사", "companyName": "(주)샘플코프"}],
            }
        ]

        self.assertEqual(crawler._title_from_items(items, "fallback"), "철수 김")
        text = crawler._text_from_items(items)
        self.assertIn("currentPosition", text)
        self.assertIn("experience", text)
        self.assertIn("샘플코프", text)

    def test_sanitizes_contact_like_fields(self) -> None:
        crawler = object.__new__(ApifyLinkedInCrawler)
        crawler.max_items = 1
        payload = [
            {
                "name": "Jane Example",
                "headline": "Founder",
                "linkedinUrl": "https://www.linkedin.com/in/jane-example-1234567",
                "email": "jane@example.com",
                "phoneNumber": "+1 555 123 4567",
                "contactInfo": {"twitter": "@example"},
                "description": "Reach jane@example.com for sales.",
            }
        ]

        items = crawler._safe_items(payload)

        self.assertEqual(items[0]["name"], "Jane Example")
        self.assertEqual(items[0]["headline"], "Founder")
        self.assertEqual(items[0]["linkedinUrl"], "https://www.linkedin.com/in/jane-example-1234567")
        self.assertNotIn("email", items[0])
        self.assertNotIn("phoneNumber", items[0])
        self.assertNotIn("contactInfo", items[0])
        self.assertEqual(items[0]["description"], "[redacted:email]")


if __name__ == "__main__":
    unittest.main()
