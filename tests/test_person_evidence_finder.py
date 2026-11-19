from __future__ import annotations

import unittest
from threading import Barrier
from unittest.mock import patch

from core.person_evidence_finder import find_person_evidence
from core.person_evidence_finder import (
    context_values,
    direct_source_url,
    sanghun_result_excerpt,
    source_specs_for,
    subject_from_payload,
    subject_names,
)
from core.schema import CrawlResult, EvidenceRecord


def record(source: str, title: str, url: str, snippet: str = "", raw: dict[str, object] | None = None) -> EvidenceRecord:
    return EvidenceRecord.build(
        source=source,
        source_type="search_engine_result",
        title=title,
        url=url,
        snippet=snippet,
        raw_payload_json=raw or {},
        query="test",
        query_intent="person_evidence:test",
    )


class NoopCrawler:
    def crawl(self, url: str) -> CrawlResult:
        return CrawlResult.build(url=url, crawler="static", text="")


class PersonEvidenceFinderTest(unittest.TestCase):
    def setUp(self) -> None:
        usage_patch = patch("core.person_evidence_finder.record_api_usage")
        usage_patch.start()
        self.addCleanup(usage_patch.stop)

    def test_publication_sources_include_korean_academic_indexes(self) -> None:
        sources = {spec.source for spec in source_specs_for(["publications"])}

        self.assertIn("google_scholar", sources)
        self.assertIn("earticle", sources)
        self.assertIn("kci", sources)
        self.assertIn("riss", sources)
        self.assertIn("dbpia", sources)
        self.assertIn("koreascience", sources)

    def test_award_sources_include_republic_honors_and_public_award_terms(self) -> None:
        specs = source_specs_for(["awards"])
        sources = {spec.source for spec in specs}
        templates = " ".join(template for spec in specs for template in spec.templates)

        self.assertIn("sanghun", sources)
        self.assertIn("korean_honor_web", sources)
        self.assertIn("site:sanghun.go.kr", templates)
        self.assertIn("대한민국 상훈", templates)
        self.assertIn("정부포상", templates)
        self.assertIn("대통령 표창", templates)
        self.assertIn("국무총리 표창", templates)
        self.assertIn("장관 표창", templates)

    def test_context_values_prioritize_query_alias(self) -> None:
        subject = subject_from_payload(
            {
                "query": "한성대 홍길동",
                "person": {"이름": "홍길동"},
                "company": {"학교": "한성대"},
            }
        )

        self.assertEqual(context_values(subject)[0], "한성대")


    def test_books_and_awards_workflow_collects_ranked_candidates(self) -> None:
        class FakeClient:
            def __init__(self, provider: str) -> None:
                self.provider = provider

            def search(self, query: str, **_kwargs: object) -> list[EvidenceRecord]:
                if "sanghun" in query:
                    return [
                        record(
                            "serper",
                            "홍길동 대한민국 상훈 후보",
                            "https://www.sanghun.go.kr/example",
                            "홍길동 한성대학교 관련 수상 기록 후보.",
                        )
                    ]
                return []

        def fake_factory(provider: str) -> FakeClient:
            return FakeClient(provider)

        class FakeCrawler:
            def crawl(self, url: str) -> CrawlResult:
                if "kyobobook.co.kr" in url:
                    return CrawlResult.build(
                        url=url,
                        crawler="static",
                        title="홍길동의 데이터 전략",
                        text="저자 홍길동. 한성대학교 관련 강의 기반.",
                    )
                text = "홍길동 한성대학교 관련 수상 기록 후보." if "sanghun.go.kr" in url else ""
                return CrawlResult.build(url=url, crawler="static", text=text)

        result = find_person_evidence(
            {
                "query": "한성대 홍길동",
                "person": {"이름": "홍길동"},
                "company": {"학교": "한성대"},
                "providers": ["serper"],
                "categories": ["books", "awards"],
                "max_queries_per_source": 1,
                "limit": 2,
            },
            client_factory=fake_factory,
            crawler_factory=lambda _crawler: FakeCrawler(),
        )

        self.assertEqual(result["schema_version"], "person_evidence_finder/v1")
        self.assertIn("books", result["best_by_category"])
        self.assertIn("awards", result["best_by_category"])
        self.assertTrue(result["operations"])

    def test_independent_source_searches_run_concurrently_in_stable_order(self) -> None:
        barrier = Barrier(2)

        class FakeClient:
            def search(self, query: str, **_kwargs: object) -> list[EvidenceRecord]:
                barrier.wait(timeout=1)
                return []

        class FakeCrawler:
            def crawl(self, url: str) -> CrawlResult:
                barrier.wait(timeout=1)
                return CrawlResult.build(url=url, crawler="static", text="홍길동 예시회사")

        result = find_person_evidence(
            {
                "query": "홍길동 예시회사",
                "person": {"이름": "홍길동"},
                "company": {"회사명": "예시회사"},
                "categories": ["awards"],
                "max_queries_per_source": 1,
            },
            client_factory=lambda _provider: FakeClient(),
            crawler_factory=lambda _crawler: FakeCrawler(),
        )

        self.assertEqual([item["source"] for item in result["operations"]], ["sanghun", "korean_honor_web"])
        self.assertTrue(all(item["ok"] for item in result["operations"]))

    def test_sanghun_uses_person_name_in_stealth_form(self) -> None:
        calls: list[tuple[str, list[dict[str, object]]]] = []

        class FakeClient:
            def search(self, _query: str, **_kwargs: object) -> list[EvidenceRecord]:
                return []

        class FakeCrawler:
            def crawl_with_actions(
                self,
                url: str,
                actions: list[dict[str, object]],
            ) -> CrawlResult:
                calls.append((url, actions))
                return CrawlResult.build(
                    url="https://www.sanghun.go.kr/nation/participation/sangopen/sangInfoOpen.do",
                    crawler="stealth_browser",
                    text="홍길동 다른회사 장관표창 홍길동 예시회사 대통령표창",
                    raw_payload={
                        "table_rows": [
                            ["홍길동", "다른회사", "장관표창", "2024-01-01", "유공", "행정안전부"],
                            ["홍길동", "예시회사", "대통령표창", "2025-01-01", "유공", "행정안전부"],
                        ]
                    },
                )

        result = find_person_evidence(
            {
                "query": "홍길동 예시회사",
                "person": {"이름": "홍길동"},
                "company": {"회사명": "예시회사"},
                "categories": ["awards"],
                "max_queries_per_source": 1,
            },
            client_factory=lambda _provider: FakeClient(),
            crawler_factory=lambda _crawler: FakeCrawler(),
        )

        self.assertEqual(result["operations"][0]["query"], "홍길동")
        self.assertEqual(calls[0][0], "https://www.sanghun.go.kr/nation/nationMain.do")
        self.assertIn(
            {"kind": "fill", "selector": "#searchNmBasic", "value": "홍길동"},
            calls[0][1],
        )
        self.assertIn(
            {"kind": "submit", "selector": 'form[name="sangInfoOpenForm"]'},
            calls[0][1],
        )
        snippet = result["best_by_category"]["awards"]["primary_record"]["snippet"]
        self.assertIn("예시회사", snippet)
        self.assertNotIn("다른회사", snippet)

    def test_sanghun_rejects_rows_from_other_companies(self) -> None:
        subject = subject_from_payload(
            {
                "query": "홍길동 예시회사",
                "person": {"이름": "홍길동"},
                "company": {"회사명": "예시회사"},
            }
        )
        result = CrawlResult.build(
            url="https://www.sanghun.go.kr/nation/participation/sangopen/sangInfoOpen.do",
            crawler="stealth_browser",
            text="홍길동 다른회사 장관표창",
            raw_payload={
                "table_rows": [
                    ["홍길동", "다른회사", "장관표창", "2024-01-01", "유공", "행정안전부"],
                ]
            },
        )

        self.assertEqual(sanghun_result_excerpt(result, subject), "")

    def test_crawl_top_adds_firecrawl_result_to_candidate(self) -> None:
        crawl_requests = []
        class FakeClient:
            def __init__(self, provider: str) -> None:
                self.provider = provider

            def search(self, query: str, **_kwargs: object) -> list[EvidenceRecord]:
                return [
                    record(
                        self.provider,
                        "홍길동 저자 페이지",
                        "https://product.kyobobook.co.kr/detail/example",
                        "홍길동 한성대학교 책 후보.",
                    )
                ]

        class FakeCrawler:
            def __init__(self, requested_crawler: str) -> None:
                crawl_requests.append(requested_crawler)

            def crawl(self, url: str) -> CrawlResult:
                return CrawlResult.build(
                    url=url,
                    crawler="firecrawl",
                    title="홍길동 저자 페이지",
                    text="홍길동 저자. 한성대학교 관련 책 소개 본문.",
                    raw_payload={"managed_service": "firecrawl", "format": "markdown"},
                )

        result = find_person_evidence(
            {
                "query": "한성대 홍길동",
                "person": {"이름": "홍길동"},
                "company": {"학교": "한성대"},
                "providers": ["serper"],
                "categories": ["books"],
                "max_queries_per_source": 1,
                "limit": 1,
                "crawl_top": True,
                "crawl_limit": 1,
            },
            client_factory=lambda provider: FakeClient(provider),
            crawler_factory=FakeCrawler,
        )

        best = result["best_by_category"]["books"]
        self.assertTrue(crawl_requests)
        self.assertEqual(set(crawl_requests), {"auto"})
        self.assertEqual(best["crawl_result"]["crawler"], "firecrawl")
        self.assertIn("책 소개 본문", best["crawl_result"]["text_preview"])
        self.assertTrue(any(op["stage"] == "crawl" and op["ok"] for op in result["operations"]))

    def test_scoring_does_not_use_query_text_as_evidence(self) -> None:
        class FakeClient:
            def search(self, query: str, **_kwargs: object) -> list[EvidenceRecord]:
                return [
                    record(
                        "serper",
                        "Unrelated research index",
                        "https://example.com/unrelated",
                        "No matching person or school appears in this result.",
                    )
                ]

        result = find_person_evidence(
            {
                "query": "한성대 홍길동",
                "person": {"이름": "홍길동"},
                "company": {"학교": "한성대"},
                "providers": ["serper"],
                "categories": ["publications"],
                "max_queries_per_source": 1,
                "limit": 1,
            },
            client_factory=lambda _provider: FakeClient(),
            crawler_factory=lambda _crawler: NoopCrawler(),
        )

        top = result["candidates"][0]
        self.assertLessEqual(top["workflow_score"], 0.2)
        self.assertNotIn("topics", result["normalized_subject"])

    def test_structured_person_fields_feed_scrap_identity_scoring(self) -> None:
        class FakeClient:
            def search(self, query: str, **_kwargs: object) -> list[EvidenceRecord]:
                return [
                    record(
                        "serper",
                        "Unlabeled award record",
                        "https://example.com/honor",
                        "contact: person@example.com",
                        {"email": "person@example.com"},
                    )
                ]

        result = find_person_evidence(
            {
                "query": "홍길동",
                "person": {
                    "이름": "홍길동",
                    "영문명": "Gildong Hong",
                    "직책": "대표",
                    "부서": "연구개발팀",
                    "이메일": "person@example.com",
                    "전화번호": "010-0000-0000",
                },
                "company": {
                    "회사명": "예시회사",
                    "사업자번호": "000-00-00000",
                    "법인번호": "000000-0000000",
                    "대표자": "홍길동",
                    "설립일": "2020-01-01",
                    "상장여부": "비상장",
                    "업종": "소프트웨어",
                    "특허/인증": ["ISO9001"],
                    "주소": "서울",
                    "주요제품/서비스": ["검색"],
                    "홈페이지": "https://example.com",
                },
                "providers": ["serper"],
                "categories": ["awards"],
                "max_queries_per_source": 1,
                "limit": 1,
            },
            client_factory=lambda _provider: FakeClient(),
            crawler_factory=lambda _crawler: NoopCrawler(),
        )

        top = result["candidates"][0]
        self.assertGreaterEqual(top["workflow_score"], 0.9)
        self.assertIn("exact_person_email_match", top["identity_match"]["signals"])

    def test_publication_search_pages_are_capped(self) -> None:
        class FakeClient:
            def search(self, query: str, **_kwargs: object) -> list[EvidenceRecord]:
                return [
                    record(
                        "serper",
                        "논문 검색 결과 - KCI 국내학술지 인용색인 정보 포털입니다.",
                        "https://www.kci.go.kr/kciportal/po/search/poArtiSearList.kci?sereId=000774",
                        "홍길동 (5) 한성대 논문 검색 결과",
                    )
                ]

        result = find_person_evidence(
            {
                "query": "한성대 홍길동",
                "person": {"이름": "홍길동"},
                "company": {"학교": "한성대"},
                "providers": ["serper"],
                "categories": ["publications"],
                "max_queries_per_source": 1,
                "limit": 1,
            },
            client_factory=lambda _provider: FakeClient(),
            crawler_factory=lambda _crawler: NoopCrawler(),
        )

        top = result["candidates"][0]
        self.assertEqual(top["page_kind"], "search_or_index_page")
        self.assertLessEqual(top["workflow_score"], 0.58)

    def test_fixed_sources_crawl_directly_and_serper_is_only_supplemental(self) -> None:
        calls: list[tuple[str, str]] = []
        urls: list[str] = []

        class FakeClient:
            def __init__(self, provider: str) -> None:
                self.provider = provider

            def search(self, query: str, **_kwargs: object) -> list[EvidenceRecord]:
                calls.append((self.provider, query))
                if self.provider == "serper":
                    return [
                        record(
                            "serper",
                            f"홍길동 한성대 보완 결과 {index}",
                            f"https://result{index}.example/{len(calls)}",
                            "홍길동 한성대 관련 공개 자료",
                        )
                        for index in range(3)
                    ]
                return []

        class FakeCrawler:
            def crawl(self, url: str) -> CrawlResult:
                urls.append(url)
                return CrawlResult.build(url=url, crawler="static", text="")

        result = find_person_evidence(
            {
                "query": "한성대 홍길동",
                "person": {"이름": "홍길동"},
                "company": {"학교": "한성대"},
            },
            client_factory=lambda provider: FakeClient(provider),
            crawler_factory=lambda _crawler: FakeCrawler(),
        )

        self.assertEqual(sum(provider == "serper" for provider, _query in calls), 4)
        self.assertFalse(any(provider == "naver_book" for provider, _query in calls))
        self.assertEqual(len(urls), 15)
        self.assertFalse(any("site:" in query for provider, query in calls if provider == "serper"))
        self.assertEqual(
            set(result),
            {
                "schema_version",
                "query",
                "elapsed_seconds",
                "normalized_subject",
                "categories",
                "serp_providers",
                "best_by_category",
                "candidates",
                "candidates_by_category",
                "identity_match",
                "llm_confidence",
                "operations",
                "source_specs",
            },
        )
        self.assertEqual(sum(operation.get("mode") == "direct_url" for operation in result["operations"]), 15)

    def test_serper_second_query_runs_only_when_first_is_short(self) -> None:
        calls: list[str] = []

        class FakeClient:
            def search(self, query: str, **_kwargs: object) -> list[EvidenceRecord]:
                calls.append(query)
                if len(calls) == 1:
                    return []
                return [record("serper", "홍길동 논문", "https://paper.example/kim", "홍길동 한성대 논문")]

        result = find_person_evidence(
            {
                "query": "한성대 홍길동",
                "person": {"이름": "홍길동"},
                "company": {"학교": "한성대"},
                "categories": ["publications"],
                "serp_limit": 1,
            },
            client_factory=lambda _provider: FakeClient(),
            crawler_factory=lambda _crawler: NoopCrawler(),
        )

        self.assertEqual(len(calls), 2)
        self.assertEqual(
            sum(operation.get("source") == "academic_web" for operation in result["operations"]),
            2,
        )



if __name__ == "__main__":
    unittest.main()
