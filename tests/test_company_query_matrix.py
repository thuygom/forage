"""Offline company-name TC matrix: no search, crawl, or model credits required."""
from __future__ import annotations

from copy import deepcopy
from itertools import product
import unittest
import unicodedata
from unittest.mock import MagicMock, patch

from core.company_names import company_search_name, company_search_query
from core.linkedin_finder import build_serp_queries, subject_from_payload
from core.noteapp_complete import NOTEAPP_COMPLETE_PURPOSES, prepare_payload
from scripts import serve_crawl_dashboard as dashboard


BRANDS = (
    "삼성전자", "네이버", "카카오", "유한양행", "주성엔지니어링", "한화시스템",
    "LG CNS", "SK C&C", "에이아이(한국)", "리서치+랩", "A.B테크", "3M", "The Limited", "Café Data",
)
KOREAN_FORMS = (
    "(주)", "㈜", "（ 주 ）", "[주]", "주식회사", "(주식회사)",
    "(유)", "[유]", "유한회사", "유한책임회사", "(유한회사)",
    "합자회사", "합명회사", "(사)", "㈔", "사단법인", "재단법인", "(재)",
)
ENGLISH_FORMS = (
    "Inc.", "INCORPORATED", "Co., Ltd.", "Co.,Ltd.", "Co Ltd", "L.L.C.", "LLC",
    "Ltd.", "Limited", "Corporation", "Corp.", "GmbH", "Pte. Ltd.", "Pvt. Ltd.", "LLP", "PLC",
)


class CompanyQueryMatrixTest(unittest.TestCase):
    def test_korean_legal_forms_across_brands_positions_and_whitespace(self):
        for brand, form, suffix, space in product(BRANDS, KOREAN_FORMS, (False, True), ("", "\u00a0")):
            company = f"{brand}{space}{form}" if suffix else f"{form}{space}{brand}"
            with self.subTest(company=company):
                self.assertEqual(company_search_name(company), brand)
                query = f'김민준 "{company}" 프로필 -채용'
                expected = f'김민준 "{brand}" 프로필 -채용'
                self.assertEqual(company_search_query(query, [company]), expected)
                self.assertEqual(company_search_query(query, [brand]), expected)
                self.assertEqual(company_search_query(expected, [company]), expected)

    def test_english_legal_forms_and_search_operators(self):
        for brand, form, separator in product(("Acme", "Example Research", "A+B Labs", "The Limited"), ENGLISH_FORMS, (" ", ", ")):
            company = brand + separator + form
            with self.subTest(company=company):
                self.assertEqual(company_search_name(company), brand)
                query = f'site:example.org "{company}" OR intitle:"{company}" -jobs'
                expected = f'site:example.org "{brand}" OR intitle:"{brand}" -jobs'
                self.assertEqual(company_search_query(query, [company]), expected)
                self.assertEqual(company_search_query(expected, [company]), expected)

    def test_adjacent_person_names_and_invisible_ocr_characters(self):
        cases = (
            ("(주)삼성전자", "김민준(주)삼성전자", "김민준 삼성전자"),
            ("네이버(주)", "네이버(주)김민준", "네이버 김민준"),
            ("(주)한화시스템", "김민준 (주)\u200b한화시스템", "김민준 한화시스템"),
            ("(주)\u200b한화시스템", "김민준 (주)\u200b한화시스템", "김민준 한화시스템"),
            ("\ufeff(유)카카오", "김민준 (유)카\u2060카오", "김민준 카카오"),
            ("(주)삼성전자", unicodedata.normalize("NFD", "김민준 (주)삼성전자"), unicodedata.normalize("NFD", "김민준") + " 삼성전자"),
        )
        for company, query, expected in cases:
            with self.subTest(company=company, query=query):
                self.assertEqual(company_search_query(query, [company]), expected)

    def test_real_brands_and_non_legal_parentheses_are_not_stripped(self):
        for brand in (
            "유한양행", "유한킴벌리", "주성엔지니어링", "주식정보기술", "재단기술",
            "The Limited", "The Corporation", "Limited Run Games", "Inc. Research",
            "주연테크", "삼성전자서비스", "네이버클라우드", "카카오뱅크", "샘플코프랩",
            "A+B Labs", "에이아이(한국)", "주식회사", "Inc.", "LLC", "",
        ):
            with self.subTest(brand=brand):
                self.assertEqual(company_search_name(brand), brand)
        for company, expected in (("A Ltd.", "A"), ("An LLC", "An"), ("The Inc.", "The")):
            with self.subTest(company=company):
                self.assertEqual(company_search_name(company), expected)
                self.assertEqual(company_search_query(f'"{company}" news', [company]), f'"{expected}" news')

    def test_no_partial_entity_matches_or_partial_suffixes(self):
        for query in (
            "(주)삼성전자서비스", "(주)한국삼성전자", "삼성전자서비스(주)",
            "(주)AcmeLabs", "Example Inc.CEO", "Example LimitedEdition",
            "Example CorporationNews", "The Limited Edition",
        ):
            with self.subTest(query=query):
                self.assertEqual(company_search_query(query, ["삼성전자", "Acme", "Example"]), query)
        self.assertEqual(company_search_query("㈜ 표기", ["주"]), "㈜ 표기")

    def test_urls_operator_arguments_and_unrelated_unicode_are_untouched(self):
        cases = (
            ('https://example.com/(주)카카오 "(주)카카오"', 'https://example.com/(주)카카오 "카카오"'),
            ('www.example.com/(주)카카오 "(주)카카오"', 'www.example.com/(주)카카오 "카카오"'),
            ('site:(주)카카오.example "(주)카카오"', 'site:(주)카카오.example "카카오"'),
            ('inurl:"(주)카카오" intitle:"(주)카카오"', 'inurl:"(주)카카오" intitle:"카카오"'),
            ('③ "(주)카카오" １㎏ ＣＴＯ', '③ "카카오" １㎏ ＣＴＯ'),
            ('https://example.org/?q=(주)카카오&unit=㎏ "(주)카카오"', 'https://example.org/?q=(주)카카오&unit=㎏ "카카오"'),
        )
        for query, expected in cases:
            with self.subTest(query=query):
                self.assertEqual(company_search_query(query, ["카카오"]), expected)

    def test_overlapping_known_company_names_are_processed_once(self):
        query = 'Acme Corporation Services and "Acme, Inc."'
        expected = 'Acme Corporation Services and "Acme"'
        for companies in (["Acme", "Acme Corporation Services"], ["Acme Corporation Services", "Acme"]):
            with self.subTest(companies=companies):
                self.assertEqual(company_search_query(query, companies), expected)
                self.assertEqual(company_search_query(expected, companies), expected)

    def test_long_repeated_wrappers_remain_idempotent(self):
        for depth in (1, 6, 12):
            company = "(주)" * depth + "삼성전자" + " 주식회사" * depth
            with self.subTest(depth=depth):
                self.assertEqual(company_search_name(company), "삼성전자")
                self.assertEqual(company_search_query(company, [company]), "삼성전자")

    def test_complete_input_shapes_query_keys_and_purposes(self):
        shapes = (
            {"company": {"회사명": "(주)삼성전자"}},
            {"Company": {"법인명": "(주)삼성전자"}},
            {"company_data": {"corp_name": "(주)삼성전자"}},
            {"reference": {"Company": {"기업명": "(주)삼성전자"}}},
            {"reference": {"company": {"company_name": "(주)삼성전자"}}},
            {"회사명": "(주)삼성전자"},
            {"company_name": "(주)삼성전자"},
            {"회사명(Company)": "(주)삼성전자"},
            {"company": "(주)삼성전자"},
        )
        for shape, purpose, key in product(shapes, NOTEAPP_COMPLETE_PURPOSES, ("query", "target", "subject")):
            payload = {**deepcopy(shape), "person": {"이름": "김민준"}, key: "김민준 (주)삼성전자"}
            before = deepcopy(payload)
            with self.subTest(shape=shape, purpose=purpose, key=key):
                self.assertEqual(prepare_payload(payload, purpose)["query"], "김민준 삼성전자")
                self.assertEqual(payload, before)

    def test_multiple_explicit_company_aliases_are_all_normalized(self):
        payload = {"company": {"회사명": ["(주)카카오", "(유)별빛기술"]}, "query": "(주)카카오 OR (유)별빛기술"}
        before = deepcopy(payload)
        self.assertEqual(prepare_payload(payload, "news")["query"], "카카오 OR 별빛기술")
        self.assertEqual(payload, before)

    def test_unknown_company_and_other_fields_do_not_trigger_guessing(self):
        for fields in ({}, {"company": {"학교": "(주)아카데미", "주소": "(주)카카오길"}}, {"person": {"부서": "(주)카카오 지원팀"}}):
            with self.subTest(fields=fields):
                query = "주식회사 설립 방법 (주)카카오"
                self.assertEqual(prepare_payload({**fields, "query": query}, "news")["query"], query)

    def test_company_tokens_never_become_extra_person_lookup_names(self):
        cases = (
            ({"이름": "김민준", "회사명": "(주)삼성전자", "query": "김민준 (주)삼성전자"}, ["김민준"]),
            ({"name": "Jane Doe", "company_name": "Acme Inc.", "query": "Jane Doe Acme Inc."}, ["Jane Doe"]),
            ({"company": {"회사명": "(주)삼성전자"}, "query": "김민준 (주)삼성전자"}, ["김민준"]),
            ({"company": {"회사명": "(주)삼성전자"}, "query": "(주)삼성전자"}, []),
            ({"company": {"회사명": "김민준연구소(주)"}, "query": "김민준 김민준연구소(주)"}, ["김민준"]),
        )
        for payload, expected in cases:
            with self.subTest(payload=payload):
                self.assertEqual(subject_from_payload(payload).names, expected)

    def test_linkedin_capitalized_references_and_corporate_field_aliases(self):
        for company_key in ("회사명", "법인명", "기업명", "corp_name", "회사명(Company)"):
            payload = {"reference": {"Person": {"이름": "김민준"}, "Company": {company_key: "(주)삼성전자"}},
                       "query": "김민준 (주)삼성전자"}
            with self.subTest(company_key=company_key):
                subject = subject_from_payload(payload)
                self.assertEqual(subject.query, "김민준 삼성전자")
                self.assertEqual(subject.names, ["김민준"])
                self.assertEqual(subject.companies, ["삼성전자"])

    def test_similarly_named_companies_do_not_acquire_samplecorp_aliases(self):
        for company in ("(주)샘플코프랩", "(주)한국샘플코프", "Samplecorping, Inc."):
            with self.subTest(company=company):
                subject = subject_from_payload({"person": {"이름": "김민준"}, "company": {"회사명": company}, "query": f"김민준 {company}"})
                self.assertEqual(subject.companies, [company_search_name(company)])
                self.assertNotIn("SampleCorp", subject.company_aliases)
                self.assertNotIn("샘플코프", subject.company_aliases)

    def test_legal_and_bare_names_dispatch_the_same_query_without_extra_calls(self):
        class Handler(dashboard.DashboardHandler):
            def __init__(self):
                self.response = None

            def send_json(self, payload, **kwargs):
                self.response = payload

        for brand, provider in product(BRANDS, ("naver_web", "serper", "youtube", "apify_linkedin_profile_search")):
            with self.subTest(brand=brand, provider=provider):
                queries = []
                for company in (brand, f"(주){brand}", f"{brand}(유)"):
                    client = MagicMock()
                    client.search.return_value = []
                    handler = Handler()
                    payload = {"company": {"회사명": company}, "person": {"이름": "김민준"}, "query": f"김민준 {company}"}
                    with patch.object(dashboard, "create_search_client", return_value=client), patch.object(dashboard, "usage_snapshot_for_provider", return_value={}):
                        handler.send_search_response(provider, payload)
                    client.search.assert_called_once()
                    queries.append(client.search.call_args.args[0])
                self.assertEqual(queries, [f"김민준 {brand}"] * 3)

    def test_linkedin_legal_and_bare_names_have_identical_query_budgets(self):
        for brand in BRANDS:
            with self.subTest(brand=brand):
                outputs = []
                for company in (brand, f"(주){brand}", f"{brand}(유)"):
                    subject = subject_from_payload({"company": {"회사명": company}, "person": {"이름": "김민준"}, "query": f"김민준 {company}"})
                    outputs.append(build_serp_queries(subject, max_queries=12))
                self.assertEqual(outputs[0], outputs[1])
                self.assertEqual(outputs[0], outputs[2])
                self.assertEqual(len(outputs[0]), len(set(outputs[0])))


if __name__ == "__main__":
    unittest.main()
