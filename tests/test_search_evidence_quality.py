from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import tempfile
import unittest
from news_value_fixtures import approved_batch
from unittest.mock import MagicMock, patch

from core.company_names import company_search_name
from core.article_quality import inspect_article_capture
from core.connectors.apify import ApifyLinkedInProfileSearchClient as Apify
from core.connectors.serper import SerperSearchClient
from core.linkedin_finder import find_linkedin_profiles, subject_from_payload, build_serp_queries, record_matches_subject_name
from core import noteapp_complete as news
from core.news_quality import assess_news_quality
from core.schema import CrawlResult, EvidenceRecord


NOW = datetime(2026, 9, 22, tzinfo=timezone.utc)


def profile(name="Jane Doe", company="Acme", **raw):
    return EvidenceRecord.build(source="apify_linkedin_profile_search", source_type="social_profile_result",
                                title=name, url="https://www.linkedin.com/in/jane-doe", snippet=company, raw_payload_json=raw)


def article(title, index=1, date=None, **extra):
    return {"title": title, "url": f"https://news{index}.example/article/{index}",
            "published_at": date or NOW.isoformat(), "retrieved_at": NOW.isoformat(), **extra}


class CompanyNameTest(unittest.TestCase):
    def test_legal_forms_and_real_brand_names(self):
        cases = {
            "(주) 샘플코프": "샘플코프", "㈜샘플코프": "샘플코프", "샘플코프(주)": "샘플코프",
            "주식회사 샘플코프": "샘플코프", "샘플코프 주식회사": "샘플코프",
            "( 유 ) 예시": "예시", "유한회사 예시": "예시", "예시(유)": "예시",
            "유한책임회사 예시": "예시", "예시 유한책임회사": "예시", "［주］ 예시": "예시",
            "(사) 예시협회": "예시협회", "재단법인 예시": "예시", "（주）예시": "예시",
            "Acme Co., Ltd.": "Acme", "Acme, Inc.": "Acme", "Acme LLC": "Acme",
            "RIKKEISOFT CORPORATION": "RIKKEISOFT", "예시 주식회사(주)": "예시",
            "유한양행": "유한양행", "주성엔지니어링": "주성엔지니어링", "재단기술": "재단기술",
            "The Limited Edition": "The Limited Edition", "Inc.": "Inc.", "": "",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(company_search_name(value), expected)
                self.assertEqual(company_search_name(company_search_name(value)), expected)

    def test_queries_cleaned_original_request_preserved(self):
        payload = {"person": {"이름": "김철수"}, "company": {"회사명": "(유) 샘플코프"}}
        prepared = news.prepare_payload(payload, "news")
        self.assertEqual(prepared["company"]["회사명"], "(유) 샘플코프")
        self.assertEqual(news.news_search_queries(prepared,provider='naver_news'), ['"샘플코프"'])
        self.assertNotIn("(유)", prepared["query"])
        queries = build_serp_queries(subject_from_payload(payload), max_queries=1)
        self.assertNotIn("(유)", queries[0])


class NewsEvidenceTest(unittest.TestCase):
    def test_company_boundary_not_similar_company(self):
        for title, allowed in [("한국후지필름 신제품 출시", True), ("한국후지필름BI 인쇄기 공급", False),
                               ("한국후지필름은 신제품을 출시했다", True), ("한국후지필름코리아와 협약", False)]:
            self.assertEqual(news.news_record_matches_identity({"title": title}, ["한국후지필름"], title_only=True), allowed)

    def test_provider_highlighting_cannot_create_fake_company_boundary(self):
        row = {"title": "한국후지필름 BI, 인쇄기 출시", "raw_payload_json": {"title": "<b>한국후지필름</b>BI, 인쇄기 출시"}}
        self.assertFalse(news.news_record_matches_identity(row, ["한국후지필름"], title_only=True))
        self.assertTrue(news.news_record_matches_identity(row, ["한국후지필름BI"], title_only=True))

    def test_group_target_keeps_affiliates_not_sports(self):
        terms = news.news_identity_terms({"company": {"회사명": "롯데"}})
        self.assertTrue(news.news_record_matches_identity({"title": "롯데하이마트와 함께하는 ESG 활동"}, terms, title_only=True))
        self.assertTrue(assess_news_quality({"title": "롯데, 좌완특급 박근서 지명…삼진 잡고 싶다"})["is_noise"])

    def test_registered_name_spacing_does_not_hide_the_company_in_news(self):
        # The app registers 'SK 하이닉스'; Korean press writes 'SK하이닉스'. Spacing is not identity.
        terms = news.news_identity_terms({"company": {"회사명": "SK 하이닉스"}})
        self.assertIn("SK 하이닉스", terms)
        self.assertIn("SK하이닉스", terms)
        for title, allowed in [("SK하이닉스, 3분기 누적 매출 236조", True), ("SK 하이닉스 상생협력 확대", True),
                               ("SK하이닉스는 HBM4를 공급한다", True), ("SK텔레콤, 신규 요금제 출시", False),
                               ("SK하이닉스시스템IC, 파운드리 증설", False), ("삼전닉스 시총 합산 1000조", False)]:
            self.assertEqual(news.news_record_matches_identity({"title": title}, terms, title_only=True), allowed, title)

    def test_names_without_spacing_get_no_extra_identity_terms(self):
        self.assertEqual(news.news_identity_terms({"company": {"회사명": "샘플코프"}}), ["샘플코프"])

    def test_relative_dates_are_anchored_to_capture_not_cache_hit(self):
        record = article("예시 신제품 출시", date="3일 전", retrieved_at="2025-09-22T00:00:00+00:00")
        self.assertEqual(news.news_record_datetime(record, now=NOW), datetime(2025, 9, 19, tzinfo=timezone.utc))
        self.assertFalse(news.news_record_is_eligible(record, identity_terms=["예시"], cutoff=NOW-timedelta(days=183), now=NOW))

    def test_future_date_rejected(self):
        record = article("예시 신제품 출시", date="2027-01-01")
        self.assertFalse(news.news_record_is_eligible(record, identity_terms=["예시"], cutoff=NOW-timedelta(days=183), now=NOW))

    def test_game_news_dropped_but_sponsorship_kept(self):
        self.assertTrue(assess_news_quality({"title": "롯데, 신인 드래프트 1라운드 지명"})["is_noise"])
        self.assertTrue(assess_news_quality({"title": "롯데, 끝내기 홈런으로 3연승"})["is_noise"])
        self.assertFalse(assess_news_quality({"title": "롯데, 유소년 홈런 대회 후원 협약"})["is_noise"])
        self.assertTrue(assess_news_quality({"title": "롯데는 한동희를 어떻게 키워냈나", "snippet": "롯데 자이언츠 4번 타자"})["is_noise"])
        self.assertFalse(assess_news_quality({"title": "유한양행, 프로야구 선수와 브랜드 마케팅 협약", "snippet": "KBO 홈런왕과 협력"})["is_noise"])
        self.assertFalse(assess_news_quality({"title": "예시회사, 안타까운 공장 화재로 생산 중단"})["is_noise"])

    def test_candidate_selection_preserves_syndication_until_event_approval(self):
        rows = [article("한국동서발전 음성발전본부, 추석 맞이 노사합동 환경정화활동 실시", 1),
                article("한국동서발전 음성발전본부, 추석 맞이 노사합동 환경정화활동", 2),
                article("한국동서발전, 대만 국제발명전시회서 4개 상 수상", 3),
                article("한국동서발전, 천안시와 유기성고형연료 공급 협약", 4)]
        output = news.finalize_news_records(rows, now=NOW, limit=10, identity_terms=["한국동서발전"])
        self.assertEqual(len(output), 4)
        self.assertEqual(output[0]["alternate_article_urls"], [])
        repeated = news.finalize_news_records([rows[0], dict(rows[0])], now=NOW, limit=10)
        self.assertEqual(len(repeated), 1)
        self.assertEqual(repeated[0]["alternate_article_urls"], [rows[0]["url"]])
        self.assertNotIn("alternate_article_urls", rows[0])

    def test_different_amounts_dates_and_risk_are_not_deduplicated(self):
        rows = [article("예시, 해외 고객과 100억원 공급 계약", 1), article("예시, 해외 고객과 200억원 공급 계약", 2),
                article("예시, 신형 무선 이어폰 출시", 3), article("예시, 신형 무선 이어폰 리콜", 4),
                article("예시, 해외 고객과 100억원 공급 계약", 5, date="2026-08-01")]
        self.assertEqual(len(news.finalize_news_records(rows, now=NOW, limit=10, identity_terms=["예시"])), 5)

    def test_different_partners_and_quoted_products_survive(self):
        rows = [article("예시, 알파전자와 인공지능 공급 계약 체결", 1), article("예시, 베타전자와 인공지능 공급 계약 체결", 2),
                article("예시, 신제품 '슈퍼에어' 공식 출시", 3), article("예시, 신제품 '울트라에어' 공식 출시", 4)]
        self.assertEqual(len(news.finalize_news_records(rows, now=NOW, limit=10, identity_terms=["예시"])), 4)

    def test_real_campaign_and_reordered_titles_wait_for_event_approval(self):
        cases = [
            ("한컴", "한컴, '노마디안' 첫 TV 광고로 美 공략 시동", "한컴, AI 워크포스 플랫폼 노마디안 TV 광고 공개"),
            ("한국체육산업개발", "한국체육산업개발 신치용 대표이사, '산업재해예방 유공' 고용노동부 장관 표창 수상", "신치용 한국체육산업개발 대표이사, ‘2026년 산업재해예방 유공’ 고용노동부 장관 표창 수상"),
            ("한국후지필름", "한국후지필름 ‘스튜디오 상’, 흑백 프로필 모노크롬 클래식 출시", "한국후지필름 스튜디오 상, 흑백 프로필 '모노크롬 클래식' 출시"),
        ]
        for company, left, right in cases:
            with self.subTest(company=company):
                self.assertEqual(len(news.finalize_news_records([article(left), article(right, 2)], now=NOW, limit=10, identity_terms=[company])), 2)

    def test_first_paid_fallback_can_satisfy_without_second_call(self):
        calls = []
        class Client:
            def __init__(self, provider): self.provider = provider
            def search(self, query, **kwargs):
                calls.append(self.provider)
                if self.provider == "naver_news": return []
                return [EvidenceRecord.build(source="serper", source_type="search_engine_result", title="예시, 새 인공지능 반도체 출시",
                                             url="https://news.example/article", published_at=datetime.now(timezone.utc).isoformat())]
        with patch.dict(os.environ, {"WEB_SEARCH_NEWS_SEARCH_MODE": "adaptive", "WEB_SEARCH_NEWS_VALUE_LLM_DISABLED": "0"}), patch.object(news, "enrich_news_thumbnails"), patch.object(news, "classify_value_intents_llm", side_effect=approved_batch):
            result = news.complete_news({"company": {"회사명": "예시"}, "limit": 1}, search_client_factory=Client)
        self.assertEqual(result["count"], 1)
        self.assertEqual(calls, ["naver_news", "serper"])

    def test_matching_article_body_and_date_not_navigation(self):
        html = '<meta property="og:title" content="예시, 신제품 출시"><meta property="article:published_time" content="2025-09-01">'
        html += '<nav>메뉴 광고</nav><article>' + ('예시의 새 제품이 출시됐다. 제품 기능과 고객 도입 성과를 설명했다. ' * 8) + '</article>'
        result = CrawlResult.build(url="https://news.example/article", crawler="static", html=html, text="navigation")
        quality = inspect_article_capture(result, "예시, 신제품 출시")
        self.assertEqual(quality["status"], "verified")
        self.assertEqual(quality["published_at"], "2025-09-01")
        self.assertNotIn("메뉴", quality["text_preview"])

    def test_small_early_article_card_does_not_hide_the_real_body(self):
        body = '예시가 새 공장을 준공했다. 생산 설비와 고객 공급 계획을 설명했다. ' * 8
        html = ('<h1>예시, 새 공장 준공</h1><article class="card">추천 기사 카드</article>'
                f'<div id="article-view-content-div">{body}</div>')
        result = CrawlResult.build(url="https://news.example/articleView.html", crawler="static", html=html)
        quality = inspect_article_capture(result, "예시, 새 공장 준공")
        self.assertEqual(quality["status"], "verified")
        self.assertIn("새 공장을 준공했다", quality["text_preview"])

    def test_paragraph_block_is_the_body_when_no_known_container(self):
        paragraphs = ''.join(f'<p>예시가 {n}번째 협약 내용을 설명했다. 공동 개발 일정과 투자 규모가 포함됐다.</p>' for n in range(6))
        html = f'<h1>예시, 협약 체결</h1><div class="x">{paragraphs}</div><div class="side"><p>짧은 광고</p></div>'
        result = CrawlResult.build(url="https://news.example/a", crawler="static", html=html)
        quality = inspect_article_capture(result, "예시, 협약 체결")
        self.assertEqual(quality["status"], "verified")
        self.assertNotIn("짧은 광고", quality["text_preview"])

    def test_long_menu_not_verified_as_article(self):
        result = CrawlResult.build(url="https://news.example/", crawler="static", title="예시 신제품 출시",
                                   html='<h1>예시 신제품 출시</h1><nav>' + ('뉴스 정치 사회 스포츠 ' * 100) + '</nav>', text="menu" * 300)
        self.assertEqual(inspect_article_capture(result, "예시 신제품 출시")["status"], "unverified")

    def test_different_article_rejected(self):
        result = CrawlResult.build(url="https://news.example/article", crawler="static",
                                   html='<h1>전혀 다른 회사의 부동산 기사</h1><article>' + '내용 ' * 200 + '</article>')
        self.assertEqual(inspect_article_capture(result, "예시 반도체 제품 출시")["status"], "rejected")

    def test_expired_news_cache_never_renews_old_relative_dates(self):
        client = object.__new__(SerperSearchClient)
        client.api_key, client.timeout = "test", 1
        old = {"news": [{"title": "예시 과거 기사", "link": "https://old.example/a", "date": "1일 전"}]}
        response = MagicMock(status_code=200, headers={})
        response.json.return_value = {"news": [{"title": "예시 최신 기사", "link": "https://new.example/a", "date": "1일 전"}]}
        http = MagicMock()
        http.__enter__.return_value = http
        http.post.return_value = response
        with patch("core.connectors.serper._cache_read", return_value=(old, 1000, False)), patch("core.connectors.serper._cache_write"), patch("core.connectors.serper.httpx.Client", return_value=http), patch("core.connectors.serper.record_api_usage"):
            rows = client.search("예시", query_intent="noteapp_complete:news")
        self.assertEqual([r.url for r in rows], ["https://new.example/a"])
        self.assertNotIn("news_schema", http.post.call_args.kwargs["json"])


class ProfileEvidenceTest(unittest.TestCase):

    def test_name_parsing_and_actor_shape_validation(self):
        client = object.__new__(Apify)
        self.assertEqual(client._name_parts("Jeong Hoon Kim"), ("Jeong Hoon", "Kim"))
        self.assertEqual(client._name_parts("남궁민수"), ("민수", "남궁"))
        for value in ({"error": "failed"}, [{"error": "failed"}]):
            with self.assertRaises(Exception):
                client._validate_dataset(value)

    def test_nested_source_evidence_preserved_without_contacts(self):
        client = object.__new__(Apify)
        raw = client._safe_payload({"education": [{"schoolName": "Example University", "email": "x@example.org"}],
                                    "currentPosition": [{"companyName": "Acme", "phone": "01012345678"}]})
        self.assertEqual(raw["education"][0], {"schoolName": "Example University"})
        self.assertEqual(raw["currentPosition"][0], {"companyName": "Acme"})

    def test_exact_owner_with_bilingual_name_not_substring_or_host_spoof(self):
        rows = Apify._matching_name_items([{"name": "Jane Doe (홍길동)"}, {"name": "Jane Doer"}], {"firstName": "Jane", "lastName": "Doe"})
        self.assertEqual(len(rows), 1)
        self.assertFalse(Apify._valid_profile_url("https://linkedin.com.evil.example/in/jane"))
        self.assertFalse(Apify._valid_profile_url("https://www.linkedin.com/in/jane/details"))
        self.assertTrue(Apify._valid_profile_url("https://uk.linkedin.com/in/jane"))

    def test_no_context_empty_actor_does_not_blindly_retry(self):
        client = object.__new__(Apify)
        client.api_token, client.actor_id = "test", Apify.default_actor_id
        response = MagicMock(status_code=200, headers={})
        response.json.return_value = []
        http = MagicMock()
        http.__enter__.return_value = http
        http.post.return_value = response
        with patch.dict(os.environ, {"APIFY_RETRY_EMPTY_WITHOUT_CONTEXT": "false"}), patch("core.connectors.apify.httpx.Client", return_value=http), patch("core.connectors.apify.record_api_usage"):
            self.assertEqual(client._search_uncached("Jane Doe", filters=None), [])
        self.assertEqual(http.post.call_count, 1)

    def test_requested_filter_is_not_evidence_or_paid_enrichment_trigger(self):
        client = MagicMock()
        client.search_with_filters.return_value = [profile(company="", matched_filters={"schools": ["Example University"], "currentCompanies": ["Acme"]})]
        result = find_linkedin_profiles({"person": {"이름": "Jane Doe"}, "company": {"회사명": "Acme", "학교": "Example University"},
                                        "serp_fallback": False, "max_apify_queries": 1}, client_factory=lambda _: client)
        self.assertIsNone(result["best_match"])
        self.assertLessEqual(result["candidates"][0]["workflow_score"], 0.72)
        self.assertNotIn("school_match", result["candidates"][0]["identity_match"]["signals"])
        client.enrich_profile.assert_not_called()
        item = news.social_items(result, [])[0]
        self.assertEqual(item["verification_status"], "unverified")
        self.assertEqual(news.purpose_identity_label("social", item, {"person": {"이름": "Jane Doe"}, "company": {"학교": "Example University"}}), "D")
        self.assertEqual(news._collect_named_values({"matched_filters": {"schools": ["Example University"]}}, ("schools",)), [])

    def test_verified_first_result_stops_paid_name_variants(self):
        client = MagicMock()
        client.search_with_filters.return_value = [profile()]
        result = find_linkedin_profiles({"person": {"이름": "Jane Doe", "영문명": "Jane D Doe"}, "company": {"회사명": "(유) Acme"},
                                        "enrich_linkedin_profile": False, "max_apify_queries": 2}, client_factory=lambda _: client)
        self.assertEqual(client.search_with_filters.call_count, 1)
        self.assertEqual(result["best_match"]["verification_status"], "supported")

    def test_empty_actor_recovers_with_one_contextual_serp(self):
        actor, serp = MagicMock(), MagicMock()
        actor.search_with_filters.return_value = []
        serp.search.return_value = [profile()]
        result = find_linkedin_profiles({"person": {"이름": "Jane Doe"}, "company": {"회사명": "Acme"}, "enrich_linkedin_profile": False},
                                        client_factory=lambda provider: serp if provider == "serper" else actor)
        self.assertIsNotNone(result["best_match"])
        serp.search.assert_called_once()
        self.assertIn('"Acme"', serp.search.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
