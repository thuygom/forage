from __future__ import annotations

from copy import deepcopy
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

from core.biz_no_finder import find_business_number
from core.company_names import company_search_query
from core.enterprise_db import enterprise_profile, enterprise_search_queries
from core.linkedin_finder import build_serp_queries, find_linkedin_profiles, subject_from_payload
from core.noteapp_complete import NOTEAPP_COMPLETE_PURPOSES, complete_profile, prepare_payload
from core.person_evidence_finder import SOURCE_SPECS, build_queries, context_values, direct_source_query
from core.schema import CrawlResult
from scripts import serve_crawl_dashboard as dashboard


class CompanyQueryNormalizationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.payload = {
            "company": {"회사명": "(주)유한양행"},
            "person": {"이름": "한미호"},
            "query": "한미호 (주)유한양행",
        }

    def test_explicit_query_target_and_subject_in_every_complete_workflow(self) -> None:
        for purpose in NOTEAPP_COMPLETE_PURPOSES:
            for key in ("query", "target", "subject"):
                with self.subTest(purpose=purpose, key=key):
                    payload = deepcopy(self.payload)
                    payload[key] = payload.pop("query")
                    before = deepcopy(payload)
                    prepared = prepare_payload(payload, purpose)
                    self.assertEqual(prepared["query"], "한미호 유한양행")
                    self.assertEqual(prepared["company"], before["company"])
                    self.assertEqual(prepared["person"], before["person"])
                    self.assertEqual(payload, before)

    def test_flat_alias_and_reference_company_fields(self) -> None:
        for fields in (
            {"회사명": "(주)유한양행"},
            {"company_name": "(주)유한양행"},
            {"Company": {"company_name": "(주)유한양행"}},
            {"company_data": {"회사명": "(주)유한양행"}},
            {"reference": {"Company": {"회사명": "(주)유한양행"}}},
        ):
            with self.subTest(fields=fields):
                self.assertEqual(prepare_payload({**fields, "query": self.payload["query"]}, "profile")["query"], "한미호 유한양행")

    def test_legal_forms_in_middle_of_query_and_search_operators(self) -> None:
        cases = {
            "한미호 (주)유한양행": "한미호 유한양행",
            "한미호 ㈜유한양행 프로필": "한미호 유한양행 프로필",
            "한미호 （ 주 ） 유한양행": "한미호 유한양행",
            'site:example.com "(주) 유한양행" "한미호" -채용': 'site:example.com "유한양행" "한미호" -채용',
            "유한양행(주) 한미호": "유한양행 한미호",
            "한미호 유한양행 주식회사 약력": "한미호 유한양행 약력",
            "한미호 주식회사유한양행(주) 약력": "한미호 유한양행 약력",
            "한미호 (유)유한양행": "한미호 유한양행",
            "한미호 유한책임회사 유한양행": "한미호 유한양행",
            'Jane "Acme Co., Ltd." CEO': 'Jane "Acme" CEO',
            "Jane ACME, Inc. CEO": "Jane ACME CEO",
            "Jane Acme Corporation CEO": "Jane Acme CEO",
        }
        for query, expected in cases.items():
            with self.subTest(query=query):
                self.assertEqual(company_search_query(query, ["유한양행", "Acme"]), expected)
                self.assertEqual(company_search_query(expected, ["유한양행", "Acme"]), expected)

    def test_unrelated_words_and_longer_company_names_are_preserved(self) -> None:
        for query in (
            "유한양행 주성엔지니어링 The Limited Edition",
            "한미호 (주)한국유한양행 (주)유한양행헬스케어",
            "한미호 유한양행의 연구 주식회사 설립 방법",
            "Jane Acme LimitedEdition",
            "Jane AcmeCorporation",
        ):
            with self.subTest(query=query):
                self.assertEqual(company_search_query(query, ["유한양행", "Acme"]), query)
        self.assertEqual(company_search_query("주식회사 설립 절차", []), "주식회사 설립 절차")

    def test_linkedin_outbound_queries_do_not_repeat_legal_alias(self) -> None:
        subject = subject_from_payload(self.payload)
        queries = build_serp_queries(subject, max_queries=100)
        self.assertEqual(subject.query, "한미호 유한양행")
        self.assertIn("(주)유한양행", subject.company_aliases)  # Evidence matching keeps legal identity.
        self.assertTrue(queries)
        self.assertTrue(all("(주)" not in query for query in queries))
        self.assertEqual(len(queries), len(set(queries)))
        self.assertEqual(queries, build_serp_queries(subject_from_payload({
            "person": self.payload["person"], "company": {"회사명": "유한양행"}, "query": "한미호 유한양행",
        }), max_queries=100))

    def test_person_evidence_context_and_direct_search_are_normalized(self) -> None:
        subject = subject_from_payload(self.payload)
        self.assertEqual(context_values(subject), ["유한양행"])
        self.assertEqual(direct_source_query(subject), "한미호 유한양행")
        for spec in SOURCE_SPECS:
            with self.subTest(source=spec.source):
                queries = build_queries(spec, subject, max_queries=100)
                self.assertTrue(all("(주)" not in query for query in queries))
                self.assertEqual(len(queries), len(set(queries)))

    def test_enterprise_explicit_query_is_normalized(self) -> None:
        profile, _ = enterprise_profile(self.payload)
        queries = enterprise_search_queries(self.payload, profile, maximum=10)
        self.assertEqual(queries[0], "한미호 유한양행")
        self.assertTrue(all("(주)" not in query for query in queries))

    def test_business_number_search_and_fallback_use_normalized_company(self) -> None:
        client = MagicMock(timeout=5)
        client.search.return_value = []
        find_business_number(self.payload, search_client_factory=lambda _: client,
                             dart_lookup=lambda _: {"status": "no_match", "provider": "opendart"})
        self.assertEqual([call.args[0] for call in client.search.call_args_list], [
            '"유한양행" "사업자등록번호"', 'site:bizno.net/article "유한양행"', '"유한양행" 공식 홈페이지',
        ])

    def test_strict_linkedin_company_queries_are_normalized_before_dispatch(self) -> None:
        client = MagicMock()
        client.search.return_value = []
        client.search_with_filters.return_value = []
        with patch("core.linkedin_finder.score_entity_match_batch", return_value=({}, {})):
            result = find_linkedin_profiles({**self.payload, "strict_company_filter": True,
                                            "providers": ["serper"], "max_serp_queries": 12,
                                            "max_apify_queries": 1}, client_factory=lambda _: client)
        self.assertEqual(result["query"], "한미호 유한양행")
        queries = [call.args[0] for call in client.search.call_args_list]
        self.assertEqual(queries.count('site:linkedin.com/company "유한양행"'), 1)
        self.assertTrue(all("(주)" not in query for query in queries))

    def test_profile_browser_url_and_fallback_query_are_normalized(self) -> None:
        crawled = []
        crawler = MagicMock()

        def crawl(url):
            crawled.append(url)
            return CrawlResult.build(url=url, crawler="firecrawl", text="검색 결과 없음")

        crawler.crawl.side_effect = crawl
        client = MagicMock()
        client.search.return_value = []
        result = complete_profile(self.payload, crawler_factory=lambda *args, **kwargs: crawler,
                                  search_client_factory=lambda _: client)
        self.assertEqual(parse_qs(urlparse(crawled[0]).query)["query"], ["한미호 유한양행"])
        self.assertEqual(client.search.call_args.args[0], "한미호 유한양행 프로필 약력 학력 경력")
        self.assertEqual(result["query"], "한미호 유한양행")
        self.assertEqual(result["request"]["company"], self.payload["company"])

    def test_direct_search_dispatches_normalized_query_including_filtered_search(self) -> None:
        class Handler(dashboard.DashboardHandler):
            def __init__(self):
                self.response = None

            def send_json(self, payload, **kwargs):
                self.response = payload

        for provider in ("naver_web", "serper", "youtube", "apify_linkedin_profile_search"):
            with self.subTest(provider=provider):
                handler = Handler()
                client = MagicMock()
                client.search.return_value = []
                client.search_with_filters.return_value = []
                with patch.object(dashboard, "create_search_client", return_value=client), patch.object(dashboard, "usage_snapshot_for_provider", return_value={}):
                    handler.send_search_response(provider, {**self.payload, "schools": ["Hansung University"]})
                search = client.search_with_filters if provider == "apify_linkedin_profile_search" else client.search
                self.assertEqual(search.call_args.args[0], "한미호 유한양행")
                self.assertEqual(handler.response["query"], "한미호 유한양행")


if __name__ == "__main__":
    unittest.main()
