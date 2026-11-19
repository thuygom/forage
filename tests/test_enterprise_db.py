from __future__ import annotations

import unittest
from unittest.mock import patch

from core.enterprise_db import complete_enterprise_db, enterprise_profile, enterprise_search_queries
from core.enterprise_official import empty_official_result
from core.schema import CrawlResult
from enterpriseDB.enrich_enterprise_db import extract_fields, identity_match
from scripts import serve_crawl_dashboard as dashboard


class FakeRecord:
    def __init__(self, **values: object) -> None:
        self.values = values

    def to_dict(self) -> dict[str, object]:
        return dict(self.values)


class FakeSearchClient:
    def __init__(self, records: list[FakeRecord]) -> None:
        self.records = records
        self.timeout = 30.0

    def search(self, *_args: object, **_kwargs: object) -> list[FakeRecord]:
        return self.records


def no_official_lookup(*_args: object) -> dict[str, object]:
    return empty_official_result()


class EnterpriseDbIdentityTest(unittest.TestCase):
    def test_empty_search_results_are_no_match_not_search_error(self) -> None:
        result = complete_enterprise_db(
            {"company": {"회사명": "검색결과없는회사"}},
            search_client_factory=lambda _provider: FakeSearchClient([]),
            official_lookup=no_official_lookup,
        )

        self.assertEqual(result["status"], "no_match")
        self.assertEqual(result["items"][0]["status"], "no_match")

    def test_business_number_exact_match_and_conflict_are_hard_rules(self) -> None:
        profile = {
            "company": "테스트",
            "names": ["테스트"],
            "business_no": "1234567890",
            "address": "",
            "website": "",
        }
        candidate = {"url": "https://example.com/company", "title": "테스트"}

        exact_text = "회사명: 테스트\n사업자등록번호: 123-45-67890"
        exact_fields = extract_fields(exact_text, exact_text)
        self.assertEqual(identity_match(profile, candidate, {"text": exact_text}, exact_fields), (True, "business_number"))

        conflict_text = "회사명: 테스트\n사업자등록번호: 999-99-99999"
        conflict_fields = extract_fields(conflict_text, conflict_text)
        self.assertEqual(
            identity_match(profile, candidate, {"text": conflict_text}, conflict_fields),
            (False, "business_number_conflict"),
        )

    def test_free_prose_is_not_mistaken_for_a_labeled_company_field(self) -> None:
        prose = "자동화를 위한 에이전틱 AI 플랫폼으로 진화했습니다. 산업 전반의 로보틱스를 지원합니다."

        self.assertEqual(extract_fields(prose, prose), {})

    def test_linkedin_actor_enriches_nvidia_and_rejects_leaders_systems(self) -> None:
        records = [
            FakeRecord(
                url="https://www.linkedin.com/company/nvidia/",
                title="NVIDIA",
                snippet="Official NVIDIA company profile",
            ),
            FakeRecord(
                url="https://www.incruit.com/company/4126624/",
                title="리더스시스템즈",
                snippet="NVIDIA products partner",
            ),
        ]
        requested_crawlers: list[str] = []

        class Crawler:
            def __init__(self, name: str) -> None:
                self.name = name

            def crawl(self, url: str) -> CrawlResult:
                if self.name == "apify_linkedin":
                    return CrawlResult.build(
                        url=url,
                        crawler=self.name,
                        title="NVIDIA",
                        text="name: NVIDIA\nwebsite: http://www.nvidia.com",
                        status_code=201,
                        raw_payload={
                            "profile": {
                                "id": "nvidia-linkedin-id",
                                "name": "NVIDIA",
                                "website": "http://www.nvidia.com",
                                "industries": ["Technology"],
                                "employeeCount": 30000,
                                "foundedOn": 1993,
                                "pageVerified": True,
                            }
                        },
                    )
                text = "| 기업명 | (주)리더스시스템즈 |\n| 매출액 | 100억원 |\nNVIDIA products partner"
                return CrawlResult.build(url=url, crawler=self.name, title="리더스시스템즈", text=text, markdown=text)

        def crawler_factory(name: str, **_kwargs: object) -> Crawler:
            requested_crawlers.append(name)
            return Crawler(name)

        result = complete_enterprise_db(
            {
                "company": {"회사명": "nVIDIA", "이메일": "person@nvidia.com"},
                "crawl_limit": 2,
            },
            search_client_factory=lambda _provider: FakeSearchClient(records),
            crawler_factory=crawler_factory,
            official_lookup=no_official_lookup,
        )

        item = result["items"][0]
        self.assertEqual(requested_crawlers, ["auto", "apify_linkedin"])
        self.assertEqual(item["enterprise"]["홈페이지"], "http://www.nvidia.com")
        self.assertEqual(item["enterprise"]["업종"], "Technology")
        self.assertNotIn("매출액", item["enterprise"])
        self.assertEqual(item["sources"][0]["identity_reason"], "linkedin_company_profile")
        self.assertTrue(any("extracted_company_conflict" in error for error in result["raw"]["crawl_errors"]))
        self.assertTrue(any("site:linkedin.com/company" in query for query in result["request"]["search_queries"]))

    def test_linkedin_profile_domain_conflict_is_rejected(self) -> None:
        profile, _known = enterprise_profile(
            {"company": {"회사명": "NVIDIA", "이메일": "person@nvidia.com"}}
        )
        crawl = CrawlResult.build(
            url="https://www.linkedin.com/company/nvidia/",
            crawler="apify_linkedin",
            title="NVIDIA",
            text="name: NVIDIA",
            raw_payload={"profile": {"name": "NVIDIA", "website": "https://leaders.example"}},
        )

        self.assertEqual(profile["names"], ["NVIDIA"])
        self.assertEqual(
            identity_match(
                profile,
                {"url": crawl.url, "title": crawl.title},
                crawl.to_dict(),
                {"company": "NVIDIA"},
            ),
            (False, "linkedin_company_domain_conflict"),
        )

    def test_discovered_linkedin_name_alone_is_not_enough(self) -> None:
        profile, _known = enterprise_profile({"company": {"회사명": "동명이인회사"}})
        crawl = CrawlResult.build(
            url="https://www.linkedin.com/company/same-name/",
            crawler="apify_linkedin",
            title="동명이인회사",
            text="name: 동명이인회사",
            raw_payload={"profile": {"name": "동명이인회사"}},
        )

        self.assertEqual(
            identity_match(
                profile,
                {"url": crawl.url, "title": crawl.title},
                crawl.to_dict(),
                {"company": "동명이인회사"},
            ),
            (False, "linkedin_company_context_missing"),
        )

    def test_business_number_skips_linkedin_discovery_query(self) -> None:
        payload = {"company": {"회사명": "테스트", "사업자등록번호": "123-45-67890"}}
        profile, _known = enterprise_profile(payload)
        queries = enterprise_search_queries(payload, profile, maximum=3)

        self.assertFalse(any("linkedin.com/company" in query for query in queries))

    def test_official_registry_fields_strengthen_identity_before_web_search(self) -> None:
        def official_lookup(*_args: object) -> dict[str, object]:
            source = "https://opendart.fss.or.kr/api/company.json?corp_code=00126380"
            return {
                "fields": {
                    "company": "삼성전자(주)",
                    "english_company": "SAMSUNG ELECTRONICS CO.,LTD",
                    "business_number": "124-81-00998",
                    "corporate_number": "130111-0006246",
                    "representative": "한종희",
                    "founded": "1969-01-13",
                    "revenue": "333,605,938,000,000원 (2025 사업연도, 연결)",
                },
                "field_sources": {
                    field: source
                    for field in (
                        "company",
                        "english_company",
                        "business_number",
                        "corporate_number",
                        "representative",
                        "founded",
                        "revenue",
                    )
                },
                "sources": [{
                    "url": source,
                    "title": "OpenDART 기업개황",
                    "provider": "opendart",
                    "crawler": "official_api",
                    "status_code": 200,
                    "identity_reason": "official_registry_exact_name",
                    "fields": ["company", "business_number", "representative"],
                }],
                "errors": [],
                "subtasks": [{
                    "name": "opendart",
                    "provider": "opendart",
                    "operation": "company_lookup",
                    "status": "matched",
                    "count": 7,
                    "elapsed_seconds": 0.01,
                }],
                "identity_confirmed": True,
            }

        result = complete_enterprise_db(
            {"company": {"회사명": "삼성전자"}},
            search_client_factory=lambda _provider: FakeSearchClient([]),
            official_lookup=official_lookup,
        )

        item = result["items"][0]
        self.assertEqual(item["status"], "enriched")
        self.assertEqual(item["identity_label"], "A")
        self.assertEqual(item["enterprise"]["사업자번호"], "124-81-00998")
        self.assertEqual(item["enterprise"]["법인등록번호"], "130111-0006246")
        self.assertEqual(item["enterprise"]["대표자명"], "한종희")
        self.assertEqual(item["field_sources"]["대표자명"], item["sources"][0]["url"])
        self.assertTrue(any("1248100998" in query for query in result["request"]["search_queries"]))
        self.assertFalse(any("linkedin.com/company" in query for query in result["request"]["search_queries"]))

    def test_official_source_failure_is_fail_open(self) -> None:
        def failed_lookup(*_args: object) -> dict[str, object]:
            raise RuntimeError("temporary registry outage")

        result = complete_enterprise_db(
            {"company": {"회사명": "검색결과없는회사"}},
            search_client_factory=lambda _provider: FakeSearchClient([]),
            official_lookup=failed_lookup,
        )

        self.assertEqual(result["status"], "no_match")
        self.assertIn("temporary registry outage", result["raw"]["official_errors"][0])


class EnterpriseDbRouteTest(unittest.TestCase):
    class Handler(dashboard.DashboardHandler):
        def __init__(self, authorization: str = "") -> None:
            self.path = dashboard.ENTERPRISE_DB_ENDPOINT
            self.headers = {"Authorization": authorization}
            self.response: object = None
            self.status = 0

        def read_json(self) -> dict[str, object]:
            return {"company": {"회사명": "NVIDIA"}}

        def send_json(self, payload: object, *, status: int = 200) -> None:
            self.response = payload
            self.status = status

    def test_route_requires_configured_bearer_key(self) -> None:
        with patch.object(dashboard, "secret_for_env", return_value=""):
            handler = self.Handler()
            handler.do_POST()
        self.assertEqual(handler.status, 503)

        with patch.object(dashboard, "secret_for_env", return_value="tie-secret"):
            handler = self.Handler("Bearer wrong")
            handler.do_POST()
        self.assertEqual(handler.status, 401)

    def test_route_calls_enterprise_workflow_with_valid_bearer_key(self) -> None:
        response = {"status": "enriched", "items": [{"enterprise": {"회사명": "NVIDIA"}}]}
        with (
            patch.object(dashboard, "secret_for_env", return_value="tie-secret"),
            patch.object(dashboard, "complete_enterprise_db", return_value=response),
            patch.object(dashboard, "record_api_usage"),
        ):
            handler = self.Handler("Bearer tie-secret")
            handler.do_POST()

        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.response["status"], "enriched")
        self.assertIn("gateway_elapsed_seconds", handler.response)


if __name__ == "__main__":
    unittest.main()
