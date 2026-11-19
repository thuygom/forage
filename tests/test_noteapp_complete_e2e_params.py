from __future__ import annotations

from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch
from news_value_fixtures import approved_batch
from threading import Barrier
from urllib.parse import unquote_plus, urlparse

from core.noteapp_complete import complete_for_purpose
from core.schema import CrawlResult, EvidenceRecord


def business_card_payload() -> dict[str, object]:
    return {
        "person": {
            "이름": "홍길동",
            "영문명": "Gildong Hong",
            "직책": "대표",
            "부서": "전략",
            "이메일": "name at example dot com",
            "전화번호": "010-0000-0000",
        },
        "company": {
            "회사명": "예시회사",
            "업종": "AI 소프트웨어",
            "홈페이지": "https://example.com",
        },
        "limit": 2,
        "llm_confidence": False,
    }


def record_for(provider: str, title: str, url: str, *, snippet: str = "요약") -> EvidenceRecord:
    return EvidenceRecord.build(
        source=provider,
        source_type="official_api" if provider == "youtube" else "search_engine_result",
        title=title,
        url=url,
        snippet=snippet,
        raw_payload_json={"provider_payload": provider},
        published_at=datetime.now(timezone.utc).isoformat(),
        confidence=0.35,
        confidence_reason=f"{provider} fixture",
    )


class NoteAppCompleteE2EParameterTest(unittest.TestCase):
    def setUp(self):
        for patcher in (
            patch("core.noteapp_complete.news_value_llm_disabled", return_value=False),
            patch("core.noteapp_complete.classify_value_intents_llm", side_effect=approved_batch),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)


    def test_news_thumbnail_crawl_failure_keeps_completed_response(self) -> None:
        class FakeSearchClient:
            def search(self, query: str, *, limit: int, query_intent: str | None = None) -> list[EvidenceRecord]:
                return [record_for("naver_news", "예시회사 홍길동 뉴스", "https://news.example/failure")]

        class FailingCrawler:
            def crawl(self, url: str) -> CrawlResult:
                raise RuntimeError("crawl failed")

        result = complete_for_purpose(
            "news",
            business_card_payload(),
            search_client_factory=lambda _provider: FakeSearchClient(),
            crawler_factory=lambda _name, **_kwargs: FailingCrawler(),
        )

        self.assertEqual(result["completion_status"], "completed")
        self.assertEqual(result["items"][0]["thumb_urls"], [])
        self.assertIsNone(result["items"][0]["primary_thumb_url"])

    def test_publication_uses_books_and_publications_categories(self) -> None:
        received: list[dict[str, object]] = []

        def evidence_finder(payload: dict[str, object]) -> dict[str, object]:
            received.append(payload)
            return {
                "candidates": [
                    {
                        "category": "books",
                        "title": "홍길동의 AI 전략",
                        "url": "https://book.example/1",
                        "source_label": "Naver Book API",
                        "workflow_score": 0.82,
                        "identity_match": {"score": 0.76, "label": "likely_match"},
                        "primary_record": {
                            "title": "홍길동의 AI 전략",
                            "snippet": "2024년 출판",
                            "raw_payload_json": {
                                "publisher": "예시출판사",
                                "pubdate": "20240101",
                                "author": "홍길동",
                                "affiliation": "예시회사",
                            },
                        },
                    }
                ]
            }

        result = complete_for_purpose(
            "publication",
            business_card_payload(),
            evidence_finder=evidence_finder,
        )

        self.assertEqual(result["endpoint"], "/v1/complete/publication")
        self.assertEqual(result["completion_status"], "completed")
        self.assertEqual(received[0]["categories"], ["books", "publications"])
        self.assertEqual(received[0]["limit"], 2)
        self.assertIn("홍길동", str(received[0]["query"]))
        self.assertIn("예시회사", str(received[0]["query"]))
        self.assertEqual(result["items"][0]["category"], "books")
        self.assertEqual(result["items"][0]["scores"]["workflow_score"], 0.82)
        self.assertIn("raw_payload_json", result["items"][0])
        self.assertEqual(result["items"][0]["identity_label"], "A")
        self.assertNotIn("thumb_urls", result["items"][0])
        self.assertNotIn("primary_thumb_url", result["items"][0])

    def test_explicit_news_keeps_stable_thumbnail_contract(self) -> None:
        class FakeCrawler:
            def crawl(self, url: str) -> CrawlResult:
                return CrawlResult.build(
                    url=url,
                    crawler="stealth_browser",
                    title="홍길동 예시회사 인터뷰",
                    text="홍길동 예시회사 대표 인터뷰",
                    image_urls=["https://cdn.example.com/interview.jpg"],
                )

        result = complete_for_purpose(
            "news",
            {
                **business_card_payload(),
                "url": "https://news.example/interview",
                "crawler": "stealth_browser",
            },
            crawler_factory=lambda _crawler: FakeCrawler(),
        )

        self.assertEqual(result["items"][0]["identity_label"], "C")
        self.assertEqual(result["items"][0]["thumb_urls"], ["https://cdn.example.com/interview.jpg"])
        self.assertEqual(result["items"][0]["primary_thumb_url"], "https://cdn.example.com/interview.jpg")

    def test_award_uses_awards_and_institutions_categories(self) -> None:
        received: list[dict[str, object]] = []

        def evidence_finder(payload: dict[str, object]) -> dict[str, object]:
            received.append(payload)
            return {
                "candidates": [
                    {
                        "category": "awards",
                        "title": "2025년 대통령 표창",
                        "url": "https://award.example/1",
                        "source_label": "Republic of Korea honors",
                        "workflow_score": 0.9,
                        "identity_match": {"score": 0.88, "label": "likely_match"},
                        "primary_record": {
                            "title": "2025년 대통령 표창",
                            "snippet": "수상 내역",
                            "raw_payload_json": {},
                        },
                    }
                ]
            }

        result = complete_for_purpose(
            "award",
            business_card_payload(),
            evidence_finder=evidence_finder,
        )

        self.assertEqual(result["endpoint"], "/v1/complete/award")
        self.assertEqual(result["completion_status"], "completed")
        self.assertEqual(received[0]["categories"], ["awards", "institutions"])
        self.assertIn("홍길동", str(received[0]["query"]))
        self.assertEqual(result["items"][0]["award_name"], "2025년 대통령 표창")
        self.assertEqual(result["items"][0]["awarding_organization"], "대한민국 상훈")
        self.assertEqual(result["items"][0]["scores"]["identity_match_score"], 0.88)
        self.assertIsNone(result["items"][0]["identity_label"])
        self.assertNotIn("thumb_urls", result["items"][0])

    def test_social_uses_linkedin_only(self) -> None:
        linkedin_payloads: list[dict[str, object]] = []
        payload = business_card_payload()
        assert isinstance(payload["company"], dict)
        payload["company"]["학교"] = "한성대"

        def linkedin_finder(payload: dict[str, object]) -> dict[str, object]:
            linkedin_payloads.append(payload)
            return {
                "candidates": [
                    {
                        "title": "홍길동 - 예시회사 | LinkedIn",
                        "url": "https://www.linkedin.com/in/example",
                        "workflow_score": 0.91,
                        "identity_match": {"score": 0.9, "label": "likely_match"},
                        "primary_record": {"published_at": None},
                    }
                ]
            }

        def forbidden_search_client(_provider: str) -> object:
            raise AssertionError("social complete must not call YouTube")

        result = complete_for_purpose(
            "social",
            payload,
            linkedin_finder=linkedin_finder,
            search_client_factory=forbidden_search_client,
        )

        self.assertEqual(result["endpoint"], "/v1/complete/social")
        self.assertEqual(result["completion_status"], "completed")
        self.assertEqual({task["status"] for task in result["subtasks"]}, {"completed"})
        self.assertEqual(linkedin_payloads[0]["limit"], 2)
        self.assertEqual(linkedin_payloads[0]["providers"], ["serper"])
        self.assertTrue(linkedin_payloads[0]["strict_company_filter"])
        self.assertEqual(linkedin_payloads[0]["company"]["학교"], "한성대")
        self.assertIn("홍길동", str(linkedin_payloads[0]["query"]))
        self.assertNotIn("include_youtube", result["request"])
        self.assertEqual(result["count"], 1)
        self.assertEqual({item["platform"] for item in result["items"]}, {"LinkedIn"})
        self.assertEqual([item["identity_label"] for item in result["items"]], ["A"])
        self.assertTrue(all("thumb_urls" not in item for item in result["items"]))

    def test_profile_uses_auto_and_naver_profile_search_url(self) -> None:
        captured: dict[str, str] = {}

        class FakeCrawler:
            def crawl(self, url: str) -> CrawlResult:
                captured["url"] = url
                return CrawlResult.build(
                    url=url,
                    crawler="firecrawl",
                    title="홍길동 : 네이버 통합검색",
                    text="학력\\n한성대학교\\n경력사항\\n예시회사 대표",
                    markdown="학력\\n한성대학교\\n경력사항\\n예시회사 대표",
                )

        def crawler_factory(crawler: str, **kwargs) -> FakeCrawler:
            captured["crawler"] = crawler
            return FakeCrawler()

        result = complete_for_purpose(
            "profile",
            business_card_payload(),
            crawler_factory=crawler_factory,
        )

        parsed = urlparse(captured["url"])
        decoded_query = unquote_plus(parsed.query)
        self.assertEqual(result["endpoint"], "/v1/complete/profile")
        self.assertEqual(result["completion_status"], "completed")
        self.assertEqual(captured["crawler"], "auto")
        self.assertEqual(parsed.netloc, "search.naver.com")
        self.assertIn("예시회사", decoded_query)
        self.assertIn("홍길동", decoded_query)
        self.assertIn("Gildong Hong", decoded_query)
        self.assertNotIn("010-0000-0000", decoded_query)
        self.assertEqual(result["items"][0]["education"], ["한성대학교"])
        self.assertEqual(result["items"][0]["career_history"], ["예시회사 대표"])
        self.assertIn("raw_payload_json", result["items"][0])
        self.assertEqual(result["items"][0]["identity_label"], "A")
        self.assertNotIn("thumb_urls", result["items"][0])


if __name__ == "__main__":
    unittest.main()
