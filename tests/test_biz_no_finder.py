from __future__ import annotations

import unittest
from unittest.mock import patch

from core.biz_no_finder import (
    BIZ_NO_FINDER_ENDPOINT,
    biz_no_profile,
    find_business_number,
    valid_business_number,
)
from scripts import serve_crawl_dashboard as dashboard


class FakeRecord:
    def __init__(self, *, url: str, title: str, snippet: str = "") -> None:
        self.url = url
        self.title = title
        self.snippet = snippet

    def to_dict(self) -> dict[str, object]:
        return {
            "source": "serper",
            "url": self.url,
            "canonical_url": self.url,
            "title": self.title,
            "snippet": self.snippet,
        }


class FakeSearchClient:
    def __init__(self, records: list[FakeRecord]) -> None:
        self.records = records
        self.timeout = 30.0

    def search(self, *_args: object, **_kwargs: object) -> list[FakeRecord]:
        return self.records


def dart_no_match(_profile: object) -> dict[str, object]:
    return {"status": "no_match", "provider": "opendart", "elapsed_seconds": 0.0}


def dart_match(number: str, *, homepage: str = "", phone: str = "", address: str = ""):
    def lookup(_profile: object) -> dict[str, object]:
        url = "https://opendart.fss.or.kr/api/company.json?corp_code=001"
        return {
            "status": "matched",
            "provider": "opendart",
            "elapsed_seconds": 0.0,
            "fields": {
                "company": "핸디소프트",
                "business_number": number,
                "homepage": homepage,
                "phone": phone,
                "address": address,
            },
            "field_sources": {"business_number": url},
        }

    return lookup


class BizNoFinderTest(unittest.TestCase):
    def setUp(self):
        fetcher = patch("core.biz_no_finder.fetch_homepage", return_value={"status": "skipped", "elapsed_seconds": 0.0})
        self.fetcher = fetcher.start()
        self.addCleanup(fetcher.stop)
        reviewer = patch("core.biz_no_finder.review_candidates", return_value={"status": "skipped", "calls": 0})
        self.review = reviewer.start()
        self.addCleanup(reviewer.stop)
        planner = patch("core.biz_no_finder.choose_next_tool", return_value={"status": "completed", "selected_tool": "search_bizno_directory", "calls": 0})
        self.planner = planner.start()
        self.addCleanup(planner.stop)

    def run_finder(
        self,
        records: list[FakeRecord],
        *,
        payload: dict[str, object] | None = None,
        dart_lookup=dart_no_match,
    ) -> dict[str, object]:
        return find_business_number(
            payload
            or {
                "회사명(Company)": "핸디소프트",
                "웹사이트(Website)": "www.handysoft.co.kr",
            },
            search_client_factory=lambda _provider: FakeSearchClient(records),
            dart_lookup=dart_lookup,
        )

    def test_planner_can_stop_before_optional_directory_search(self):
        self.planner.return_value = {"status": "completed", "selected_tool": "finish_search", "calls": 1}
        result = self.run_finder([])
        self.assertFalse(result["request"]["fallback_used"])
        self.assertEqual(result["status"], "not_found")
        self.review.assert_not_called()

    def test_llm_does_not_run_without_candidates(self):
        result = self.run_finder([])
        self.review.assert_not_called()
        self.assertEqual(result["llm_review"]["reason"], "no_candidates")

    def test_llm_recommendation_cannot_promote_manual_candidate(self):
        self.review.return_value = {"status": "completed", "recommended_candidate": "999-88-77769", "calls": 1}
        result = self.run_finder([], dart_lookup=dart_match("999-88-77769"))
        self.review.assert_called_once()
        self.assertEqual(result["status"], "review_required")
        self.assertIsNone(result["business_registration_number"])
        self.assertEqual(result["llm_review"]["recommended_candidate"], "999-88-77769")

    def test_korean_business_number_checksum(self) -> None:
        self.assertTrue(valid_business_number("999-88-77769"))
        self.assertFalse(valid_business_number("999-88-77760"))
        self.assertFalse(valid_business_number("070-4483-9013"))
        self.assertFalse(valid_business_number("000-00-00000"))

    def test_raw_card_headers_are_inputs_and_ox_is_not_an_address(self) -> None:
        profile = biz_no_profile(
            {
                "회사명(Company)": "핸디소프트",
                "회사명_영문(Alt Company)": "HANDYSOFT, INC.",
                "이메일(Email)": "person@handysoft.co.kr",
                "전화(Phone)": "070-4483-9013",
                "팩스(Fax)": "070-4483-9118",
                "주소(Address)": "O",
            }
        )

        self.assertEqual(profile["company"], "핸디소프트")
        self.assertEqual(profile["input_host"], "handysoft.co.kr")
        self.assertEqual(profile["address"], "")
        self.assertEqual(len(profile["phones"]), 2)

    def test_semicolon_separated_names_and_websites_become_aliases(self) -> None:
        profile = biz_no_profile(
            {
                "회사명(Company)": "이티에듀; 에듀플러스",
                "웹사이트(Website)": "www.etedu.co.kr; www.eduplusnews.com",
            }
        )

        self.assertEqual(profile["primary_names"], ["이티에듀", "에듀플러스"])
        self.assertEqual(profile["input_hosts"], ["etedu.co.kr", "eduplusnews.com"])

        hosted = biz_no_profile(
            {"회사명(Company)": "시밀레", "웹사이트(Website)": "smartstore.naver.com/simile"}
        )
        self.assertEqual(hosted["official_input_hosts"], [])

    def test_company_domain_alone_requires_review(self) -> None:
        result = self.run_finder(
            [
                FakeRecord(
                    url="https://www.handysoft.co.kr/company",
                    title="주식회사 핸디소프트 회사정보",
                    snippet="사업자등록번호 999-88-77769",
                )
            ]
        )

        self.assertEqual(result["status"], "review_required")
        self.assertEqual(result["decision"], "review")
        self.assertIsNone(result["business_registration_number"])
        self.assertEqual(result["recommended_candidate"], "999-88-77769")
        self.assertEqual(result["policy_version"], "biz_no_finder_policy/1.5.0")
        self.assertFalse(result["request"]["crawl_performed"])

    def test_company_domain_report_number_is_not_bound_to_the_company(self) -> None:
        result = self.run_finder(
            [
                FakeRecord(
                    url="https://www.handysoft.co.kr/FileDownload.aspx?name=report.pdf",
                    title="핸디소프트 사업보고서",
                    snippet="자회사 사업자등록번호 999-88-77769",
                )
            ]
        )

        self.assertEqual(result["status"], "not_found")
        self.assertEqual(result["candidates"], [])

    def test_dart_exact_name_alone_requires_review(self) -> None:
        result = self.run_finder([], dart_lookup=dart_match("999-88-77769"))

        self.assertEqual(result["status"], "review_required")
        self.assertEqual(result["decision"], "review")
        self.assertIsNone(result["business_registration_number"])
        self.assertEqual(result["recommended_candidate"], "999-88-77769")

    def test_dart_exact_name_with_detailed_address_still_requires_review(self) -> None:
        address = "경기도 안양시 동안구 부림로170번길 41-22 4층"
        result = self.run_finder(
            [],
            payload={"회사명(Company)": "핸디소프트", "주소(Address)": address},
            dart_lookup=dart_match("999-88-77769", address=address),
        )

        self.assertEqual(result["status"], "review_required")
        self.assertIsNone(result["business_registration_number"])
        self.assertEqual(result["recommended_candidate"], "999-88-77769")

    def test_dart_and_company_domain_agreement_can_auto_accept(self) -> None:
        result = self.run_finder(
            [
                FakeRecord(
                    url="https://www.handysoft.co.kr/company",
                    title="주식회사 핸디소프트 회사정보",
                    snippet="사업자등록번호 999-88-77769",
                )
            ],
            dart_lookup=dart_match("999-88-77769", homepage="www.handysoft.co.kr"),
        )

        self.assertEqual(result["status"], "found")
        self.review.assert_not_called()
        self.planner.assert_not_called()
        self.assertEqual(result["decision"], "auto_accept")
        self.assertEqual(result["business_registration_number"], "999-88-77769")

    def test_directory_only_candidate_requires_review(self) -> None:
        result = self.run_finder(
            [
                FakeRecord(
                    url="https://bizno.net/article/9998877769",
                    title="핸디소프트 - 사업자등록번호",
                )
            ]
        )

        self.assertEqual(result["status"], "review_required")
        self.assertIsNone(result["business_registration_number"])
        self.assertEqual(result["candidates"][0]["sources"][0]["category"], "directory")

    def test_dedicated_directory_can_bind_labeled_number_without_number_in_url(self) -> None:
        result = self.run_finder(
            [
                FakeRecord(
                    url="https://sj.hospitalk.net/workplace_detail.php?id=123",
                    title="핸디소프트 - 고용·산재보험 가입 사업장 정보",
                    snippet="사업자등록번호 999-88-77769",
                )
            ]
        )

        self.assertEqual(result["status"], "review_required")
        self.assertEqual(result["recommended_candidate"], "999-88-77769")

    def test_related_entity_directory_page_is_not_the_target_company(self) -> None:
        result = self.run_finder(
            [
                FakeRecord(
                    url="https://moneypin.biz/bizno/detail/2148213401/",
                    title="핸디소프트 사내근로복지기금 - 사업자등록번호 조회",
                    snippet="사업자번호 214-82-13401",
                )
            ]
        )

        self.assertEqual(result["status"], "not_found")
        self.assertEqual(result["candidates"], [])

    def test_dart_and_company_domain_conflict_are_ambiguous(self) -> None:
        result = self.run_finder(
            [
                FakeRecord(
                    url="https://www.handysoft.co.kr/company",
                    title="핸디소프트",
                    snippet="사업자등록번호 999-88-77769",
                )
            ],
            dart_lookup=dart_match("114-81-45926", homepage="www.handysoft.co.kr"),
        )

        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual(result["decision"], "review")
        self.assertIsNone(result["business_registration_number"])
        self.assertEqual(len(result["candidates"]), 2)

    def test_invalid_checksum_result_is_ignored(self) -> None:
        result = self.run_finder(
            [
                FakeRecord(
                    url="https://www.handysoft.co.kr/company",
                    title="핸디소프트",
                    snippet="사업자등록번호 999-88-77760",
                )
            ]
        )

        self.assertEqual(result["status"], "not_found")
        self.assertEqual(result["decision"], "abstain")

    def test_abstain_uses_rndcircle_alias_for_one_bizno_fallback(self) -> None:
        calls: list[str] = []

        class QuerySearchClient(FakeSearchClient):
            def search(self, query: str, **_kwargs: object) -> list[FakeRecord]:
                calls.append(query)
                if query.startswith("site:bizno.net/article"):
                    return [
                        FakeRecord(
                            url="https://bizno.net/article/1268103725",
                            title="에스케이하이닉스 주식회사",
                        )
                    ]
                return [
                    FakeRecord(
                        url="https://app.rndcircle.io/company/6dbe78cc-e78f-5bdb-9dc8-81344a53a02d",
                        title="에스케이하이닉스(주) 기업 정보 | RnDcircle",
                        snippet="사업자 번호 126-81-***** 사업자등록번호 458-87-03380",
                    )
                ]

        result = find_business_number(
            {"회사명(Company)": "SK 하이닉스"},
            search_client_factory=lambda _provider: QuerySearchClient([]),
            dart_lookup=dart_no_match,
        )

        self.assertEqual(result["status"], "review_required")
        self.assertEqual(result["decision"], "review")
        self.assertEqual(result["recommended_candidate"], "126-81-03725")
        self.assertNotIn(
            "458-87-03380",
            [item["business_registration_number"] for item in result["candidates"]],
        )
        self.assertEqual(result["request"]["discovered_aliases"], ["에스케이하이닉스(주)"])
        self.assertEqual(sum(query.startswith("site:bizno.net/article") for query in calls), 1)


class BizNoFinderRouteTest(unittest.TestCase):
    class Handler(dashboard.DashboardHandler):
        def __init__(self, authorization: str = "", path: str = BIZ_NO_FINDER_ENDPOINT) -> None:
            self.path = path
            self.headers = {"Authorization": authorization}
            self.response: object = None
            self.status = 0

        def read_json(self) -> dict[str, object]:
            return {"company": {"회사명": "핸디소프트"}}

        def send_json(self, payload: object, *, status: int = 200) -> None:
            self.response = payload
            self.status = status

    def test_route_uses_enterprise_bearer_key(self) -> None:
        with patch.object(dashboard, "secret_for_env", return_value="tie-secret"):
            handler = self.Handler("Bearer wrong")
            handler.do_POST()
        self.assertEqual(handler.status, 401)

        response = {"status": "not_found", "candidates": []}
        with (
            patch.object(dashboard, "secret_for_env", return_value="tie-secret"),
            patch.object(dashboard, "find_business_number", return_value=response),
            patch.object(dashboard, "record_api_usage"),
        ):
            handler = self.Handler("Bearer tie-secret")
            handler.do_POST()

        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.response["status"], "not_found")
        self.assertIn("gateway_elapsed_seconds", handler.response)

    def test_legacy_route_remains_available(self) -> None:
        with (
            patch.object(dashboard, "secret_for_env", return_value="tie-secret"),
            patch.object(dashboard, "find_business_number", return_value={"status": "not_found"}),
            patch.object(dashboard, "record_api_usage"),
        ):
            handler = self.Handler("Bearer tie-secret", "/api/bizNoFinder")
            handler.do_POST()

        self.assertEqual(handler.status, 200)


if __name__ == "__main__":
    unittest.main()
