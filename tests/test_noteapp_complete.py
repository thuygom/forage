from __future__ import annotations

from datetime import datetime, timedelta, timezone
import time
import unittest
from unittest.mock import patch
from urllib.parse import unquote_plus, urlparse

from core.noteapp_complete import (
    build_structured_entities,
    complete_award,
    complete_for_purpose,
    complete_company_homepage,
    complete_news,
    complete_profile,
    complete_publication,
    complete_social,
    enrich_news_thumbnails,
    extract_profile_fields,
    news_search_queries,
    parse_news_datetime,
    prepare_payload,
)
from core.schema import CrawlResult, EvidenceRecord

import os
from news_value_fixtures import approved_batch, approved_decision


class NoteAppCompleteTest(unittest.TestCase):
    def setUp(self):
        # Search/formatting tests use an explicit semantic boundary fixture.
        # Disabling the real selector now correctly withholds every candidate.
        for patcher in (
            patch.dict(os.environ, {"WEB_SEARCH_NEWS_VALUE_LLM_DISABLED": "0"}),
            patch("core.noteapp_complete.classify_value_intents_llm", side_effect=approved_batch),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_prepare_payload_accepts_flat_and_nested_fields(self) -> None:
        payload = {
            "이름": "홍길동",
            "회사명": "샘플코프",
            "전화번호": "010-0000-0000",
            "person": {"영문명": "Gildong Hong"},
        }

        prepared = prepare_payload(payload, "social")

        self.assertEqual(prepared["person"]["이름"], "홍길동")
        self.assertEqual(prepared["person"]["영문명"], "Gildong Hong")
        self.assertEqual(prepared["person"]["전화번호"], "010-0000-0000")
        self.assertEqual(prepared["company"]["회사명"], "샘플코프")
        self.assertIn("홍길동", prepared["query"])
        self.assertIn("샘플코프", prepared["query"])
        self.assertNotIn("010-0000-0000", prepared["query"])

    def test_build_structured_entities_supports_flat_company_aliases(self) -> None:
        person, company = build_structured_entities(
            {
                "name": "Jane Kim",
                "company_name": "Example Corp",
                "business_registration_number": "123-45-67890",
                "website": "https://example.com",
            }
        )

        self.assertEqual(person["이름"], "Jane Kim")
        self.assertEqual(company["회사명"], "Example Corp")
        self.assertEqual(company["사업자번호"], "123-45-67890")
        self.assertEqual(company["홈페이지"], "https://example.com")


    def test_news_query_quotes_company_without_redundant_news_suffix(self) -> None:
        prepared = prepare_payload({"query": "김철수 샘플코프", "company": {"회사명": "(주)샘플코프"}}, "news")

        self.assertEqual(news_search_queries(prepared,provider='naver_news'), ['"샘플코프"'])

    def test_news_date_parser_supports_provider_and_relative_dates(self) -> None:
        now = datetime(2026, 8, 13, tzinfo=timezone.utc)

        self.assertEqual(parse_news_datetime("Thu, 13 Aug 2026 09:00:00 +0900"), datetime(2026, 8, 13, tzinfo=timezone.utc))
        self.assertEqual(parse_news_datetime("Jun 22, 2026"), datetime(2026, 6, 22, tzinfo=timezone.utc))
        self.assertEqual(parse_news_datetime("2 months ago", now=now), now - timedelta(days=60))
        self.assertEqual(parse_news_datetime("2026. 8. 13."), datetime(2026, 8, 13, tzinfo=timezone.utc))

    def test_news_rejects_company_name_embedded_in_unrelated_place_name(self) -> None:
        class FakeClient:
            def __init__(self, provider: str) -> None:
                self.provider = provider

            def search(self, _query: str, *, limit: int, query_intent: str | None = None) -> list[EvidenceRecord]:
                if self.provider == "naver_news":
                    return []
                published = datetime.now(timezone.utc).isoformat()
                return [
                    EvidenceRecord.build(
                        source="serper",
                        source_type="search_engine_result",
                        title="팰리세샘플코프 주거개발사업",
                        url="https://news.example/unrelated",
                        published_at=published,
                    ),
                    EvidenceRecord.build(
                        source="serper",
                        source_type="search_engine_result",
                        title="샘플코프 제조 AI 공개",
                        url="https://news.example/samplecorp",
                        published_at=published,
                    ),
                ]

        result = complete_news({"company": {"회사명": "샘플코프"}}, search_client_factory=FakeClient)

        self.assertEqual([item["article_url"] for item in result["items"]], ["https://news.example/samplecorp"])

    def test_news_deduplicates_syndicated_article_titles(self) -> None:
        class FakeClient:
            def __init__(self, provider: str) -> None:
                self.provider = provider

            def search(self, query: str, *, limit: int, query_intent: str | None = None) -> list[EvidenceRecord]:
                if self.provider == "naver_news":
                    return []
                return [
                    EvidenceRecord.build(
                        source="serper",
                        source_type="search_engine_result",
                        title="샘플코프 제조 AI 공개",
                        url=f"https://news.example/{abs(hash(query))}",
                        published_at=datetime.now(timezone.utc).isoformat(),
                    )
                ]

        result = complete_news({"company": {"회사명": "샘플코프"}}, search_client_factory=FakeClient)

        self.assertEqual(result["count"], 1)

    def test_company_news_matches_snippet_or_body_and_rejects_similar_company_name(self) -> None:
        class FakeClient:
            def search(self, _query: str, *, limit: int, query_intent: str | None = None) -> list[EvidenceRecord]:
                published = datetime.now(timezone.utc).isoformat()
                return [
                    EvidenceRecord.build(
                        source="serper",
                        source_type="search_engine_result",
                        title="반도체 산업 투자 흐름",
                        snippet="삼성전자 주가도 상승했다",
                        url="https://news.example/roundup",
                        published_at=published,
                    ),
                    EvidenceRecord.build(
                        source="serper",
                        source_type="search_engine_result",
                        title="삼성전자 반도체 투자 확대",
                        url="https://news.example/samsung",
                        published_at=published,
                    ),
                    EvidenceRecord.build(
                        source="serper",
                        source_type="search_engine_result",
                        title="삼성전자서비스, 협력사와 사업 확대",
                        snippet="서비스 업계의 협력 소식",
                        url="https://news.example/samsung-service",
                        published_at=published,
                    ),
                    EvidenceRecord.build(
                        source="serper",
                        source_type="search_engine_result",
                        title="반도체 업계 공급망 전망",
                        snippet="업계 공급망 동향",
                        url="https://news.example/body-only",
                        published_at=published,
                    ),
                ]

        class FakeCrawler:
            def crawl(self, url: str) -> CrawlResult:
                if url.endswith("/body-only"):
                    return CrawlResult.build(
                        url=url,
                        crawler="static",
                        title="반도체 업계 공급망 전망",
                        text="삼성전자는 공급망 개선 계획을 발표했다. " * 30,
                        status_code=200,
                    )
                return CrawlResult.build(url=url, crawler="static", error="offline test")

        result = complete_news(
            {"company": {"회사명": "삼성전자"}},
            search_client_factory=lambda _provider: FakeClient(),
            crawler_factory=lambda _name, **_kwargs: FakeCrawler(),
        )

        self.assertEqual(
            {item["article_url"] for item in result["items"]},
            {
                "https://news.example/roundup",
                "https://news.example/samsung",
                "https://news.example/body-only",
            },
        )

    def test_news_filters_high_precision_noise_and_reports_reasons(self) -> None:
        now = datetime.now(timezone.utc)

        class FakeClient:
            def __init__(self, _provider: str) -> None:
                self.timeout = 30.0

            def search(self, _query: str, *, limit: int, query_intent: str | None = None) -> list[EvidenceRecord]:
                return [
                    EvidenceRecord.build(
                        source="naver_news",
                        source_type="search_engine_result",
                        title="[부고] 샘플코프 임원 부친상",
                        url="https://news.example/obituary",
                        published_at=now.isoformat(),
                    ),
                    EvidenceRecord.build(
                        source="naver_news",
                        source_type="search_engine_result",
                        title="샘플코프, 차익 실현 매물 출회에 2%대 하락 마감",
                        url="https://news.example/market",
                        published_at=now.isoformat(),
                    ),
                    EvidenceRecord.build(
                        source="naver_news",
                        source_type="search_engine_result",
                        title="샘플코프, 실적 개선 기대에 주가 상승",
                        url="https://news.example/material-market",
                        published_at=now.isoformat(),
                    ),
                    EvidenceRecord.build(
                        source="naver_news",
                        source_type="search_engine_result",
                        title="[광고] 샘플코프 서비스 체험단 모집",
                        url="https://news.example/advertorial",
                        published_at=now.isoformat(),
                    ),
                ]

        result = complete_news(
            {"company": {"회사명": "샘플코프"}, "limit": 10},
            search_client_factory=FakeClient,
        )

        urls = [item["article_url"] for item in result["items"]]
        self.assertEqual(urls, ["https://news.example/material-market"])
        quality = result["search_metadata"]["quality"]
        self.assertEqual(quality["policy"], "deterministic_high_precision/v2")
        self.assertEqual(quality["noise_filtered"], 3)
        self.assertEqual(quality["noise_reasons"], {"obituary": 1, "market_snapshot": 1, "advertorial": 1})
        self.assertEqual(quality["returned_count"], 1)
        self.assertEqual(result["items"][0]["news_quality"]["status"], "keep")
        self.assertEqual(result["items"][0]["news_quality"]["value_status"], "valuable")
        self.assertEqual(result["items"][0]["news_quality"]["value_intents"], [])
        self.assertTrue(result["items"][0]["news_quality"]["value_signals"])
        self.assertEqual(quality["contextual_returned"], 0)
        self.assertEqual(quality["value_source"], "llm")

    def test_news_quality_keeps_business_event_that_mentions_market_price(self) -> None:
        quality_title = "샘플코프, 신규 계약 체결로 주가 상승"
        record = EvidenceRecord.build(
            source="naver_news",
            source_type="search_engine_result",
            title=quality_title,
            url="https://news.example/material",
            published_at=datetime.now(timezone.utc).isoformat(),
        ).to_dict()

        from core.news_quality import assess_news_quality

        quality = assess_news_quality(record)
        self.assertFalse(quality["is_noise"])
        self.assertEqual(quality["status"], "keep")

    def test_news_quality_does_not_turn_negative_business_context_into_congratulation(self) -> None:
        from core.news_quality import assess_news_quality

        quality = assess_news_quality({"title": "샘플코프 매출 감소와 영업손실 확대"})

        self.assertEqual(quality["value_intents"], [])
        self.assertIn("risk", quality["value_categories"])
        self.assertNotIn("achievement", quality["value_categories"])

    def test_news_value_approval_needs_no_relationship_intent(self) -> None:
        from core.news_quality import apply_llm_value_intents, assess_news_quality

        quality = assess_news_quality({"title": "샘플코프, 대형 수주 계약 체결"})
        self.assertEqual(quality["value_intents"], [])
        self.assertEqual(quality["value_source"], "unavailable")

        apply_llm_value_intents(quality, approved_decision(confidence=0.91))

        self.assertEqual(quality["value_intents"], [])
        self.assertEqual(quality["value_source"], "llm")
        self.assertEqual(quality["value_status"], "valuable")
        self.assertEqual(quality["value_score"], 0.91)

    def test_news_value_llm_result_is_applied_to_items(self) -> None:
        now = datetime.now(timezone.utc).isoformat()

        class FakeClient:
            def __init__(self, _provider: str) -> None:
                self.timeout = 30.0

            def search(self, _query: str, *, limit: int, query_intent: str | None = None) -> list[EvidenceRecord]:
                return [
                    EvidenceRecord.build(
                        source="naver_news",
                        source_type="search_engine_result",
                        title="샘플코프, 대형 수주 계약 체결",
                        url="https://news.example/win",
                        published_at=now,
                    )
                ]

        with patch("core.noteapp_complete.news_value_llm_disabled", return_value=False), patch(
            "core.noteapp_complete.classify_value_intents_llm",
            return_value={0: approved_decision(confidence=.9)},
        ):
            result = complete_news(
                {"company": {"회사명": "샘플코프"}, "limit": 5},
                search_client_factory=FakeClient,
            )

        item = result["items"][0]
        self.assertEqual(item["news_quality"]["value_intents"], [])
        self.assertEqual(item["news_quality"]["value_source"], "llm")
        quality = result["search_metadata"]["quality"]
        self.assertEqual(quality["value_source"], "llm")
        self.assertEqual(quality["valuable_returned"], 1)

    def test_news_filters_none_and_keeps_metadata_aligned(self) -> None:
        now = datetime.now(timezone.utc)
        titles = [
            "가온테크, 해상 풍력 센서 특허 등록",
            "가온테크, 지역 축제 현장에서 단순 언급",
            "가온테크, 공장 화재로 생산 차질",
            "가온테크, 신임 대표 인터뷰",
        ]
        groups = ["a", "b", "c", "a"]

        class FakeClient:
            timeout = 30.0

            def search(self, _query, **_kwargs):
                return [EvidenceRecord.build(
                    source="naver_news", source_type="search_engine_result", title=title,
                    url=f"https://news.example/{index}",
                    published_at=(now - timedelta(minutes=index)).isoformat(),
                ) for index, title in enumerate(titles)]

        def select(records, **_kwargs):
            return records, {"_selected_group_ids": groups, "selected_count": 4,
                             "selected_group_count": 3, "repeated_group_count": 1}

        def enrich(items, **_kwargs):
            for item in items:
                item["content_verification"] = {"status": "verified"}

        cases = [
            ("mixed", {0: approved_decision(), 1: {"value_selection": {"status": "rejected"}},
                       2: approved_decision(), 3: approved_decision()}, [0, 2, 3]),
            ("all_none", {index: {"value_selection": {"status": "rejected"}} for index in range(4)}, []),
            ("partial", {1: {"value_selection": {"status": "rejected"}}}, []),
            ("failed", None, []),
            ("timed_out", TimeoutError("fixture timeout"), []),
        ]
        for name, classifications, kept in cases:
            with self.subTest(case=name), patch("core.noteapp_complete.news_value_llm_disabled", return_value=False), patch(
                "core.noteapp_complete.classify_value_intents_llm",
                **({"side_effect": classifications} if isinstance(classifications, Exception) else {"return_value": classifications}),
            ), patch("core.noteapp_complete.select_cluster_diverse_items", side_effect=select), patch(
                "core.noteapp_complete.enrich_news_thumbnails", side_effect=enrich,
            ):
                result = complete_news({"company": {"회사명": "가온테크"}},
                                       search_client_factory=lambda _provider: FakeClient())
            urls = [f"https://news.example/{index}" for index in kept]
            quality = result["search_metadata"]["quality"]
            self.assertEqual([item["article_url"] for item in result["items"]], urls)
            self.assertEqual([record["url"] for record in result["raw"]["news_search"]["records"]], urls)
            self.assertEqual(result["count"], len(kept))
            self.assertEqual(quality["returned_count"], len(kept))
            self.assertEqual(quality["value_filtered_count"], 4 - len(kept))
            self.assertEqual(quality["content_verified"], len(kept))
            self.assertEqual(quality["content_unverified"], 0)
            expected_groups = [groups[index] for index in kept]
            selection = quality["diversity_selection"]
            self.assertEqual(selection["_selected_group_ids"], expected_groups)
            self.assertEqual(selection["selected_count"], len(kept))
            self.assertEqual(selection["selected_group_count"], len(set(expected_groups)))
            self.assertEqual(selection["repeated_group_count"], len(kept) - len(set(expected_groups)))
            if name == "mixed":
                self.assertEqual([item["news_quality"]["value_intents"] for item in result["items"]],
                                 [[], [], []])
                self.assertEqual(quality["valuable_returned"], 3)
                self.assertEqual(quality["contextual_returned"], 0)
            self.assertEqual(sum(quality[key] for key in (
                "valuable_returned", "contextual_returned", "weak_returned", "unavailable_returned",
            )), len(kept))
            from scripts import serve_crawl_dashboard as dashboard
            dashboard.add_complete_news_clusters(result)
            self.assertEqual(result["article_cluster"]["status"], "ok")
            # Candidate diversity groups are not proof of a shared event: the
            # unrelated retained titles must be rechecked at final clustering.
            self.assertEqual(result["article_cluster"]["cluster_count"], len(kept))
            self.assertEqual(sum(group["article_count"] for group in result["article_cluster"]["clusters"]), len(kept))

    def test_news_value_classifier_preserves_explicit_rejection(self) -> None:
        from core.news_quality import classify_value_intents_llm

        answers = {"relevance_0": {"type": "choice", "choice": "incidental_or_different", "confidence": 0.9},
                   "value_0": {"type": "choice", "choice": "no_value", "confidence": .95},
                   "relevance_1": {"type": "choice", "choice": "target_professional_event", "confidence": 0.95},
                   "value_1": {"type": "choice", "choice": "show", "confidence": .95}}
        with patch("core.decision_client.OpenAIDecisionClient") as client:
            client.return_value.ask.return_value = answers
            result = classify_value_intents_llm(
                [{"title": "가온테크 단순 언급"}, {"title": "가온테크 대표 인터뷰"}],
                target={"company": {"회사명": "가온테크"}}, identity_terms=["가온테크"],
            )
        self.assertEqual(result[0]["value_selection"]["status"], "rejected")
        self.assertEqual(result[1]["value_selection"]["status"], "approved")
        state, questions = client.return_value.ask.call_args.args
        self.assertEqual(state["target"]["company"]["회사명"], "가온테크")
        self.assertIn("insufficient", questions["relevance_0"]["criteria"])

    def test_news_quality_does_not_count_limit_truncation_as_title_duplicate(self) -> None:
        now = datetime.now(timezone.utc).isoformat()

        class FakeClient:
            def __init__(self, _provider: str) -> None:
                self.timeout = 30.0

            def search(self, _query: str, *, limit: int, query_intent: str | None = None) -> list[EvidenceRecord]:
                return [
                    EvidenceRecord.build(
                        source="naver_news",
                        source_type="search_engine_result",
                        title="샘플코프 신규 서비스 출시",
                        url="https://news.example/service",
                        published_at=now,
                    ),
                    EvidenceRecord.build(
                        source="naver_news",
                        source_type="search_engine_result",
                        title="샘플코프 해외 투자 유치",
                        url="https://news.example/investment",
                        published_at=now,
                    ),
                ]

        result = complete_news(
            {"company": {"회사명": "샘플코프"}, "limit": 1},
            search_client_factory=FakeClient,
        )

        self.assertEqual(result["count"], 1)
        self.assertEqual(result["search_metadata"]["quality"]["title_duplicates_removed"], 0)

    def test_complete_news_keeps_naver_results_when_serper_fails(self) -> None:
        class FakeClient:
            def __init__(self, provider: str) -> None:
                self.provider = provider

            def search(self, _query: str, *, limit: int, query_intent: str | None = None) -> list[EvidenceRecord]:
                if self.provider == "serper":
                    raise RuntimeError("serper unavailable")
                return [
                    EvidenceRecord.build(
                        source="naver_news",
                        source_type="search_engine_result",
                        title="네이버 기사",
                        url="https://news.example/naver-only",
                        snippet="요약",
                        published_at=datetime.now(timezone.utc).isoformat(),
                    )
                ]

        result = complete_news({"query": "홍길동 샘플코프"}, search_client_factory=FakeClient)

        self.assertEqual(result["count"], 1)
        self.assertEqual(result["items"][0]["article_url"], "https://news.example/naver-only")

    def test_complete_news_keeps_only_recent_company_articles_in_latest_order(self) -> None:
        now = datetime.now(timezone.utc)

        class FakeClient:
            def __init__(self, provider: str) -> None:
                self.provider = provider

            def search(self, _query: str, *, limit: int, query_intent: str | None = None) -> list[EvidenceRecord]:
                if self.provider == "serper":
                    return []
                return [
                    EvidenceRecord.build(
                        source="naver_news",
                        source_type="search_engine_result",
                        title="샘플코프 최신 기사",
                        url="https://news.example/latest",
                        published_at=(now - timedelta(days=1)).isoformat(),
                    ),
                    EvidenceRecord.build(
                        source="naver_news",
                        source_type="search_engine_result",
                        title="샘플코프 이전 기사",
                        url="https://news.example/previous",
                        published_at=(now - timedelta(days=30)).isoformat(),
                    ),
                    EvidenceRecord.build(
                        source="naver_news",
                        source_type="search_engine_result",
                        title="샘플코프 오래된 기사",
                        url="https://news.example/old",
                        published_at=(now - timedelta(days=184)).isoformat(),
                    ),
                    EvidenceRecord.build(
                        source="naver_news",
                        source_type="search_engine_result",
                        title="동명이인 기사",
                        url="https://news.example/unrelated",
                        published_at=now.isoformat(),
                    ),
                ]

        result = complete_news(
            {"company": {"회사명": "샘플코프"}, "limit": 5},
            search_client_factory=FakeClient,
        )

        self.assertEqual(
            [item["article_url"] for item in result["items"]],
            ["https://news.example/latest", "https://news.example/previous"],
        )

    def test_diversity_group_assignments_follow_content_rejections(self) -> None:
        now = datetime.now(timezone.utc)

        class FakeClient:
            def __init__(self, provider: str) -> None:
                self.provider = provider

            def search(self, _query: str, *, limit: int, query_intent: str | None = None) -> list[EvidenceRecord]:
                if self.provider == "serper":
                    return []
                return [
                    EvidenceRecord.build(
                        source="naver_news",
                        source_type="search_engine_result",
                        title=f"샘플코프 제조 AI 현장 적용 사례 {index}",
                        url=f"https://news.example/diversity-{index}",
                        snippet=f"샘플코프 제조 현장 데이터 분석 사례 설명 {index}",
                        published_at=(now - timedelta(hours=index)).isoformat(),
                    )
                    for index in range(3)
                ]

        def reject_first_content(items: list[dict[str, object]], **_kwargs: object) -> None:
            items[0]["content_verification"] = {
                "status": "rejected",
                "reason": "source_content_does_not_match_title",
            }

        with patch("core.noteapp_complete.enrich_news_thumbnails", side_effect=reject_first_content):
            result = complete_news(
                {"company": {"회사명": "샘플코프"}, "limit": 2},
                search_client_factory=FakeClient,
            )

        selection = result["search_metadata"]["quality"]["diversity_selection"]
        self.assertEqual(result["count"], 2)
        self.assertEqual(selection["selected_count"], 2)
        self.assertNotIn("https://news.example/diversity-0", [item["article_url"] for item in result["items"]])
        self.assertEqual(len(selection["_selected_group_ids"]), result["count"])

    def test_complete_news_option_auto_crawls_korean_business_article(self) -> None:
        providers: list[str] = []
        crawler_calls: list[tuple[str, dict[str, object]]] = []

        class FakeClient:
            def __init__(self, provider: str) -> None:
                self.provider = provider
                self.timeout = 30.0

            def search(self, _query: str, *, limit: int, query_intent: str | None = None) -> list[EvidenceRecord]:
                providers.append(self.provider)
                if self.provider != "naver_news":
                    return []
                return [
                    EvidenceRecord.build(
                        source="naver_news",
                        source_type="search_engine_result",
                        title="샘플코프 기업 기사",
                        url="https://www.etnews.com/20260813000001",
                        snippet="샘플코프 신사업 소식",
                        published_at=datetime.now(timezone.utc).isoformat(),
                    )
                ]

        class FakeCrawler:
            def crawl(self, url: str) -> CrawlResult:
                return CrawlResult.build(
                    url=url,
                    crawler="static",
                    text="샘플코프 기업 기사 본문 " * 40,
                    image_urls=["https://img.etnews.com/article.jpg"],
                    raw_payload={"auto_decision": "static_primary"},
                )

        def crawler_factory(name: str, **kwargs: object) -> FakeCrawler:
            crawler_calls.append((name, kwargs))
            return FakeCrawler()

        result = complete_news(
            {"company": {"회사명": "샘플코프"}, "crawl_business_news": True},
            search_client_factory=FakeClient,
            crawler_factory=crawler_factory,
        )

        self.assertEqual(result["items"][0]["business_news_source"], "전자신문")
        self.assertIn("샘플코프 기업 기사 본문", result["items"][0]["article_text_preview"])
        self.assertEqual(result["items"][0]["thumb_urls"], ["https://img.etnews.com/article.jpg"])
        self.assertEqual(result["raw"]["business_news"]["success_count"], 1)
        self.assertNotIn("firecrawl_search", providers)
        self.assertEqual(crawler_calls, [("auto", {"respect_robots": False, "max_latency_seconds": 1.5})])

    def test_complete_news_option_uses_firecrawl_search_when_auto_fails(self) -> None:
        calls: list[tuple[str, str | None]] = []
        queries: dict[str, list[str]] = {}

        class FakeClient:
            def __init__(self, provider: str) -> None:
                self.provider = provider
                self.timeout = 30.0

            def search(self, _query: str, *, limit: int, query_intent: str | None = None) -> list[EvidenceRecord]:
                calls.append((self.provider, query_intent))
                queries.setdefault(self.provider, []).append(_query)
                if self.provider == "serper":
                    return []
                if self.provider == "firecrawl_search":
                    return [
                        EvidenceRecord.build(
                            source="firecrawl_search",
                            source_type="search_engine_result",
                            title="샘플코프 디지털데일리 기사",
                            url="https://www.ddaily.co.kr/page/view/20260813000002",
                            snippet="샘플코프 신규 사업",
                            published_at=datetime.now(timezone.utc).isoformat(),
                        )
                    ]
                return [
                    EvidenceRecord.build(
                        source="naver_news",
                        source_type="search_engine_result",
                        title="샘플코프 전자신문 기사",
                        url="https://www.etnews.com/20260812000001",
                        snippet="샘플코프 기존 기사",
                        published_at=(datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
                    )
                ]

        class FakeCrawler:
            def __init__(self, name: str) -> None:
                self.name = name

            def crawl(self, url: str) -> CrawlResult:
                return CrawlResult.build(url=url, crawler=self.name, error="blocked")

        result = complete_news(
            {"company": {"회사명": "샘플코프"}, "crawl_business_news": True},
            search_client_factory=FakeClient,
            crawler_factory=lambda name, **_kwargs: FakeCrawler(name),
        )

        self.assertIn(("firecrawl_search", "noteapp_complete:news_business_fallback"), calls)
        self.assertEqual(queries["firecrawl_search"], ['"샘플코프"'])
        self.assertIn("https://www.ddaily.co.kr/page/view/20260813000002", [item["article_url"] for item in result["items"]])
        self.assertEqual(result["subtasks"][1]["status"], "completed")
        self.assertEqual(result["subtasks"][2]["provider"], "firecrawl_search")
        self.assertEqual(result["raw"]["business_news"]["firecrawl_fallback"]["count"], 1)

    def test_complete_news_excludes_social_profile_results(self) -> None:
        class FakeClient:
            def __init__(self, provider: str) -> None:
                self.provider = provider

            def search(self, _query: str, *, limit: int, query_intent: str | None = None) -> list[EvidenceRecord]:
                if self.provider == "naver_news":
                    return []
                return [
                    EvidenceRecord.build(
                        source="serper",
                        source_type="search_engine_result",
                        title="LinkedIn 프로필",
                        url="https://kr.linkedin.com/in/example",
                        snippet="뉴스가 아닌 프로필",
                    ),
                    EvidenceRecord.build(
                        source="serper",
                        source_type="search_engine_result",
                        title="실제 기사",
                        url="https://news.example/article",
                        snippet="김철수 샘플코프 기사 요약",
                        published_at=datetime.now(timezone.utc).isoformat(),
                    ),
                ]

        result = complete_news({"query": "김철수 샘플코프", "limit": 3}, search_client_factory=FakeClient)

        self.assertEqual(result["count"], 1)
        self.assertEqual(result["items"][0]["article_url"], "https://news.example/article")
        self.assertNotIn("linkedin.com", str(result["raw"]["news_search"]["records"]))

    def test_complete_news_does_not_wait_for_slow_search_provider(self) -> None:
        class FakeClient:
            def __init__(self, provider: str) -> None:
                self.provider = provider
                self.timeout = 30.0

            def search(self, _query: str, *, limit: int, query_intent: str | None = None) -> list[EvidenceRecord]:
                if self.provider == "serper":
                    time.sleep(0.4)
                    return [EvidenceRecord.build(source="serper", source_type="search_engine_result", title="늦은 기사", url="https://slow.example/article")]
                return [
                    EvidenceRecord.build(
                        source="naver_news",
                        source_type="search_engine_result",
                        title="빠른 기사",
                        url="https://news.example/fast",
                        snippet="김철수 샘플코프 기사",
                        published_at=datetime.now(timezone.utc).isoformat(),
                    )
                ]

        started = time.monotonic()
        with patch("core.noteapp_complete.NEWS_SEARCH_BUDGET_SECONDS", 0.05), patch(
            "core.noteapp_complete.NEWS_THUMBNAIL_BUDGET_SECONDS",
            0.0,
        ):
            result = complete_news({"query": "김철수 샘플코프"}, search_client_factory=FakeClient)

        self.assertLess(time.monotonic() - started, 0.25)
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["items"][0]["article_url"], "https://news.example/fast")
        self.assertEqual(result["subtasks"][0]["timed_out_providers"], ["serper"])

    def test_enrich_news_thumbnails_does_not_wait_past_deadline(self) -> None:
        class SlowCrawler:
            def crawl(self, url: str) -> CrawlResult:
                time.sleep(0.4)
                return CrawlResult.build(url=url, crawler="auto", image_urls=["https://cdn.example.com/slow.jpg"])

        items = [{"article_url": "https://news.example/slow"}]
        started = time.monotonic()
        with patch("core.noteapp_complete.NEWS_THUMBNAIL_BUDGET_SECONDS", 0.05):
            enrich_news_thumbnails(
                items,
                crawler_factory=lambda _name, **_kwargs: SlowCrawler(),
                deadline=time.monotonic() + 1.0,
            )

        self.assertLess(time.monotonic() - started, 0.25)
        self.assertEqual(items[0]["thumb_urls"], [])

    def test_complete_publication_formats_books_and_publications(self) -> None:
        fake_result = {
            "candidates": [
                {
                    "category": "books",
                    "title": "AI 전략",
                    "url": "https://book.example/1",
                    "source_label": "Naver Book API",
                    "workflow_score": 0.82,
                    "identity_match": {"score": 0.76, "label": "likely_match"},
                    "llm_confidence": {"status": "skipped"},
                    "primary_record": {
                        "title": "AI 전략",
                        "published_at": None,
                        "snippet": "책 소개",
                        "raw_payload_json": {
                            "publisher": "예시출판사",
                            "pubdate": "20240105",
                            "author": "홍길동 저",
                        },
                    },
                },
                {
                    "category": "publications",
                    "title": "멀티모달 라우팅 최적화",
                    "url": "https://paper.example/1",
                    "source_label": "KCI",
                    "primary_record": {
                        "title": "멀티모달 라우팅 최적화",
                        "snippet": "논문 초록",
                        "raw_payload_json": {},
                    },
                    "crawl_result": {"text_preview": "2023년 발표 논문 초록"},
                },
            ]
        }

        result = complete_publication(
            {"query": "홍길동 샘플코프"},
            evidence_finder=lambda payload: fake_result,
        )

        self.assertEqual(result["count"], 2)
        self.assertEqual(result["items"][0]["publisher"], "예시출판사")
        self.assertEqual(result["items"][0]["publication_year"], "2024")
        self.assertEqual(result["items"][0]["author_role"], "홍길동 저")
        self.assertEqual(result["items"][0]["scores"]["workflow_score"], 0.82)
        self.assertEqual(result["items"][0]["scores"]["identity_match_score"], 0.76)
        self.assertEqual(result["items"][0]["raw_payload_json"]["scores"]["workflow_score"], 0.82)
        self.assertEqual(result["items"][1]["category"], "publications")
        self.assertEqual(result["items"][1]["publication_year"], "2023")

    def test_publication_identity_requires_author_and_context(self) -> None:
        candidates = [
            {
                "category": "books",
                "title": "한강의 저서",
                "url": "https://book.example/han",
                "source_label": "Naver Book API",
                "primary_record": {
                    "title": "한강의 저서",
                    "snippet": "동명이인 회사와 무관한 도서",
                    "raw_payload_json": {"author": "한강", "publisher": "예시출판사"},
                },
            },
            {
                "category": "books",
                "title": "예시회사 연구총서",
                "url": "https://book.example/verified",
                "source_label": "KCI",
                "primary_record": {
                    "title": "예시회사 연구총서",
                    "snippet": "한강 저자, 예시회사 소속",
                    "raw_payload_json": {"author": "한강", "affiliation": "예시회사"},
                },
            },
        ]

        result = complete_for_purpose(
            "publication",
            {"person": {"이름": "한강"}, "company": {"회사명": "예시회사"}},
            evidence_finder=lambda _payload: {"candidates": candidates},
        )

        self.assertEqual([item["identity_label"] for item in result["items"]], ["D", "A"])

    def test_news_identity_requires_name_and_company_in_same_evidence_segment(self) -> None:
        class FakeClient:
            def __init__(self, provider: str) -> None:
                self.provider = provider

            def search(self, _query: str, *, limit: int, query_intent: str | None = None) -> list[EvidenceRecord]:
                return [
                    EvidenceRecord.build(
                        source=self.provider,
                        source_type="search_engine_result",
                        title="예시회사 주요 소식",
                        url=f"https://news.example/{self.provider}",
                        snippet="한강과 무관한 도서 소개",
                    )
                ]

        result = complete_for_purpose(
            "news",
            {"person": {"이름": "한강"}, "company": {"회사명": "예시회사"}},
            search_client_factory=FakeClient,
            crawler_factory=lambda _name, **_kwargs: type("NoopCrawler", (), {"crawl": lambda _self, url: CrawlResult.build(url=url)})(),
        )

        self.assertTrue(all(item["identity_label"] == "D" for item in result["items"]))

    def test_complete_award_filters_non_award_candidates(self) -> None:
        fake_result = {
            "candidates": [
                {
                    "category": "awards",
                    "title": "대통령 표창",
                    "url": "https://award.example/1",
                    "source_label": "Republic of Korea honors",
                    "workflow_score": 0.9,
                    "identity_match": {"score": 0.88, "label": "likely_match"},
                    "primary_record": {
                        "title": "대통령 표창",
                        "snippet": "2025년 수상",
                        "raw_payload_json": {},
                    },
                },
                {
                    "category": "institutions",
                    "title": "기관 활동",
                    "url": "https://institution.example/1",
                    "source_label": "KITA",
                    "primary_record": {"title": "기관 활동", "snippet": "기관 정보", "raw_payload_json": {}},
                },
            ]
        }

        result = complete_award(
            {"query": "홍길동"},
            evidence_finder=lambda payload: fake_result,
        )

        self.assertEqual(result["count"], 1)
        self.assertEqual(result["items"][0]["award_name"], "대통령 표창")
        self.assertEqual(result["items"][0]["awarding_organization"], "대한민국 상훈")
        self.assertEqual(result["items"][0]["award_year"], "2025")
        self.assertEqual(result["items"][0]["scores"]["workflow_score"], 0.9)
        self.assertEqual(result["items"][0]["raw_payload_json"]["scores"]["identity_match_score"], 0.88)

    def test_award_identity_requires_recipient_evidence(self) -> None:
        result = complete_for_purpose(
            "award",
            {"person": {"이름": "한강"}, "company": {"회사명": "예시회사"}},
            evidence_finder=lambda _payload: {
                "candidates": [
                    {
                        "category": "awards",
                        "title": "대통령 표창",
                        "url": "https://award.example/1",
                        "source_label": "Republic of Korea honors",
                        "primary_record": {
                            "title": "대통령 표창",
                            "snippet": "한강 예시회사 관련 수상 기록",
                            "raw_payload_json": {},
                        },
                    },
                    {
                        "category": "awards",
                        "title": "대통령 표창",
                        "url": "https://award.example/2",
                        "source_label": "Republic of Korea honors",
                        "primary_record": {
                            "title": "대통령 표창",
                            "snippet": "성명: 한강 | 소속: 예시회사 | 훈격: 대통령표창",
                            "raw_payload_json": {},
                        },
                    },
                ]
            },
        )

        self.assertEqual([item["identity_label"] for item in result["items"]], [None, "A"])

    def test_complete_social_returns_linkedin_only(self) -> None:
        linkedin_result = {
            "candidates": [
                {
                    "title": "홍길동 - 샘플코프 | LinkedIn",
                    "url": "https://www.linkedin.com/in/example",
                    "workflow_score": 0.91,
                    "identity_match": {"score": 0.9, "label": "likely_match"},
                    "primary_record": {"published_at": None},
                }
            ]
        }

        result = complete_social(
            {"query": "홍길동 샘플코프"},
            linkedin_finder=lambda payload: linkedin_result,
        )

        self.assertEqual(result["count"], 1)
        self.assertEqual(result["response_mode"], "synchronous")
        self.assertEqual(result["completion_status"], "completed")
        self.assertEqual(
            {task["provider"] for task in result["subtasks"]},
            {"workflow_linkedin_profile_finder"},
        )
        self.assertEqual(result["items"][0]["platform"], "LinkedIn")
        self.assertEqual(result["items"][0]["scores"]["workflow_score"], 0.91)
        self.assertNotIn("youtube_search", result["raw"])

    def test_extract_profile_fields_reads_education_and_career_sections(self) -> None:
        parsed = extract_profile_fields(
            """
            # 홍길동
            학력
            한성대학교 컴퓨터공학과
            Boston University MBA
            경력사항
            현 샘플코프 대표이사
            전 ABC 연구소 선임연구원
            """
        )

        self.assertEqual(parsed["education"], ["한성대학교 컴퓨터공학과", "Boston University MBA"])
        self.assertEqual(parsed["career_history"], ["현 샘플코프 대표이사", "전 ABC 연구소 선임연구원"])

    def test_complete_profile_builds_naver_search_url_and_parses_markdown(self) -> None:
        captured: dict[str, str] = {}

        class FakeCrawler:
            def crawl(self, url: str) -> CrawlResult:
                captured["url"] = url
                return CrawlResult.build(
                    url=url,
                    crawler="firecrawl",
                    title="홍길동 : 네이버 통합검색",
                    text="학력\\n한성대학교\\n경력사항\\n샘플코프 대표이사",
                    markdown="학력\\n한성대학교\\n경력사항\\n샘플코프 대표이사",
                )

        result = complete_profile(
            {"회사명": "샘플코프", "이름": "홍길동"},
            crawler_factory=lambda crawler, **kwargs: FakeCrawler(),
        )

        parsed = urlparse(captured["url"])
        self.assertEqual(parsed.netloc, "search.naver.com")
        self.assertIn("샘플코프", unquote_plus(parsed.query))
        self.assertIn("홍길동", unquote_plus(parsed.query))
        self.assertEqual(result["items"][0]["education"], ["한성대학교"])
        self.assertEqual(result["items"][0]["career_history"], ["샘플코프 대표이사"])
        self.assertEqual(result["items"][0]["scores"]["confidence"], 0.7)
        self.assertEqual(result["items"][0]["raw_payload_json"]["scores"]["confidence"], 0.7)
        self.assertEqual(result["subtasks"][0]["provider"], "auto")

    def test_complete_profile_uses_serper_and_auto_only_when_naver_is_empty(self) -> None:
        search_calls: list[tuple[str, str, int, str | None]] = []
        crawl_calls: list[tuple[str, str]] = []

        class FakeSearchClient:
            def __init__(self, provider: str) -> None:
                self.provider = provider

            def search(self, query: str, *, limit: int, query_intent: str | None = None) -> list[EvidenceRecord]:
                search_calls.append((self.provider, query, limit, query_intent))
                return [
                    EvidenceRecord.build(
                        source="serper",
                        source_type="search_engine_result",
                        title="홍길동 대표 프로필",
                        url="https://samplecorp.example/company/leadership/kim",
                        snippet="홍길동 대표 약력",
                    )
                ]

        class FakeCrawler:
            def __init__(self, name: str, **kwargs: object) -> None:
                self.name = name

            def crawl(self, url: str) -> CrawlResult:
                crawl_calls.append((self.name, url))
                if "search.naver.com" in url:
                    return CrawlResult.build(url=url, crawler="playwright_stealth", text="검색 결과 없음")
                return CrawlResult.build(
                    url=url,
                    crawler="stealth_browser",
                    text="학력\n한성대학교\n경력사항\n샘플코프 대표이사",
                    markdown="학력\n한성대학교\n경력사항\n샘플코프 대표이사",
                )

        result = complete_for_purpose(
            "profile",
            {"회사명": "샘플코프", "홈페이지": "https://samplecorp.example", "이름": "홍길동"},
            search_client_factory=FakeSearchClient,
            crawler_factory=FakeCrawler,
        )

        self.assertEqual(result["endpoint"], "/v1/complete/profile")
        self.assertEqual(search_calls[0][0], "serper")
        self.assertIn("site:samplecorp.example", search_calls[0][1])
        self.assertEqual(search_calls[0][2], 3)
        self.assertEqual(search_calls[0][3], "noteapp_complete:profile_fallback")
        self.assertEqual([name for name, _url in crawl_calls], ["auto", "auto"])
        self.assertEqual(result["items"][0]["education"], ["한성대학교"])
        self.assertEqual(result["items"][0]["career_history"], ["샘플코프 대표이사"])
        self.assertEqual(result["raw"]["profile_crawl"]["crawler"], "stealth_browser")
        self.assertEqual(set(result["raw"]), {"profile_crawl"})
        self.assertEqual(result["subtasks"][0]["provider"], "auto")

    def test_explicit_url_bypasses_search_and_uses_requested_fallback(self) -> None:
        calls: list[str] = []

        class FakeCrawler:
            def __init__(self, name: str) -> None:
                self.name = name

            def crawl(self, url: str) -> CrawlResult:
                calls.append(self.name)
                if self.name == "stealth_browser":
                    return CrawlResult.build(url=url, crawler=self.name, error="engine failed")
                return CrawlResult.build(
                    url=url,
                    crawler=self.name,
                    title="2026 Example Publication",
                    text="Example publication body",
                    status_code=200,
                )

        def forbidden_factory(name: str):
            raise AssertionError(f"search path must not run: {name}")

        result = complete_for_purpose(
            "publication",
            {
                "url": "https://example.com/publication",
                "crawler": "stealth_browser",
                "fallback_crawler": "playwright_stealth",
            },
            search_client_factory=forbidden_factory,
            evidence_finder=forbidden_factory,
            crawler_factory=lambda name: FakeCrawler(name),
        )

        self.assertEqual(calls, ["stealth_browser", "playwright_stealth"])
        self.assertEqual(result["source_mode"], "explicit_url")
        self.assertEqual(result["subtasks"][0]["provider"], "playwright_stealth")
        self.assertEqual(result["items"][0]["publication_year"], "2026")
        self.assertEqual(result["items"][0]["raw_payload_json"]["attempts"][0]["status"], "failed")
        self.assertEqual(result["items"][0]["raw_payload_json"]["attempts"][1]["status"], "completed")

    def test_explicit_url_challenge_fails_closed_without_fallback(self) -> None:
        calls: list[str] = []

        class FakeCrawler:
            def __init__(self, name: str) -> None:
                self.name = name

            def crawl(self, url: str) -> CrawlResult:
                calls.append(self.name)
                return CrawlResult.build(
                    url=url,
                    crawler=self.name,
                    title="Just a moment",
                    text="Verify you are human",
                    status_code=200,
                )

        with self.assertRaisesRegex(Exception, "refusing crawler fallback"):
            complete_for_purpose(
                "profile",
                {
                    "url": "https://example.com/profile",
                    "crawler": "stealth_browser",
                    "fallback_crawler": "playwright_stealth",
                },
                crawler_factory=lambda name: FakeCrawler(name),
            )

        self.assertEqual(calls, ["stealth_browser"])

    def test_company_homepage_is_sixth_complete_api_and_uses_auto(self) -> None:
        calls: list[tuple[str, dict[str, object]]] = []

        class FakeCrawler:
            def crawl(self, url: str) -> CrawlResult:
                return CrawlResult.build(
                    url=url,
                    crawler="static",
                    title="샘플코프 공식 홈페이지",
                    text="샘플코프는 AI 기반 기업용 소프트웨어를 제공합니다. " * 20,
                    status_code=200,
                    image_urls=["https://www.samplecorp.example/logo.png"],
                    raw_payload={"auto_decision": "static_primary"},
                )

        def crawler_factory(name: str, **kwargs: object) -> FakeCrawler:
            calls.append((name, kwargs))
            return FakeCrawler()

        result = complete_for_purpose(
            "company-homepage",
            {"company": {"회사명": "샘플코프", "홈페이지": "www.samplecorp.example"}},
            crawler_factory=crawler_factory,
        )

        self.assertEqual(result["endpoint"], "/v1/complete/company-homepage")
        self.assertEqual(result["purpose"], "company-homepage")
        self.assertEqual(result["items"][0]["identity_label"], "C")
        self.assertEqual(result["items"][0]["crawler"], "static")
        self.assertIn("샘플코프는 AI", result["items"][0]["text_preview"])
        self.assertEqual(calls[0][0], "auto")
        self.assertEqual(calls[0][1]["max_latency_seconds"], 30.0)
        self.assertTrue(calls[0][1]["accept_result"](CrawlResult.build(url="https://example.com", crawler="playwright_stealth", text="company introduction " * 30)))

    def test_company_homepage_does_not_bypass_the_shared_auto_chain(self) -> None:
        calls: list[str] = []

        class FakeCrawler:
            def __init__(self, name: str) -> None:
                self.name = name

            def crawl(self, url: str) -> CrawlResult:
                calls.append(self.name)
                return CrawlResult.build(
                    url=url,
                    crawler="firecrawl",
                    title="예시회사",
                    text="예시회사의 제품과 서비스 소개 " * 30,
                )

        result = complete_company_homepage(
            {"company": {"회사명": "예시회사", "홈페이지": "https://example.com"}},
            crawler_factory=lambda name, **_kwargs: FakeCrawler(name),
        )

        self.assertEqual(calls, ["auto"])
        self.assertEqual(result["items"][0]["crawler"], "firecrawl")
        self.assertEqual([task["status"] for task in result["subtasks"]], ["completed"])
        self.assertEqual(result["request"]["fallback_crawler"], "firecrawl")

    def test_code_inspect_is_not_a_complete_api(self) -> None:
        with self.assertRaisesRegex(ValueError, "unsupported noteapp complete purpose"):
            complete_for_purpose("code-inspect", {})


if __name__ == "__main__":
    unittest.main()
