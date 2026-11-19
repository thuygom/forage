from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.enterprise_official import (
    OpenDartCompanyClient,
    _lookup_fsc,
    canonical_company_name,
    dart_employee_fields,
    dart_financial_fields,
    dart_profile_fields,
)


class EnterpriseOfficialTest(unittest.TestCase):
    def test_dart_fields_are_strict_and_prefer_consolidated_accounts(self) -> None:
        self.assertEqual(canonical_company_name("삼성전자(주)"), canonical_company_name("주식회사 삼성전자"))
        self.assertEqual(canonical_company_name("[주]삼성전자"), canonical_company_name("삼성전자"))
        self.assertEqual(
            canonical_company_name("(사) 하이서울기업협회"),
            canonical_company_name("사단법인 하이서울기업협회"),
        )

        profile = dart_profile_fields(
            {
                "corp_name": "삼성전자(주)",
                "corp_name_eng": "SAMSUNG ELECTRONICS CO.,LTD",
                "bizr_no": "1248100998",
                "jurir_no": "1301110006246",
                "ceo_nm": "한종희",
                "adres": "경기도 수원시 영통구 삼성로 129",
                "hm_url": "www.samsung.com",
                "est_dt": "19690113",
                "corp_cls": "Y",
            }
        )
        self.assertEqual(profile["business_number"], "124-81-00998")
        self.assertEqual(profile["corporate_number"], "130111-0006246")
        self.assertEqual(profile["homepage"], "https://www.samsung.com")
        self.assertEqual(profile["listing"], "유가증권시장")

        financials = dart_financial_fields(
            [
                {"fs_div": "OFS", "account_nm": "매출액", "thstrm_amount": "10"},
                {"fs_div": "CFS", "account_nm": "매출액", "thstrm_amount": "20"},
                {"fs_div": "CFS", "account_nm": "영업이익", "thstrm_amount": "3"},
                {"fs_div": "CFS", "account_nm": "당기순이익(손실)", "thstrm_amount": "2"},
            ],
            2025,
        )
        self.assertEqual(financials["revenue"], "20원 (2025 사업연도, 연결)")
        self.assertEqual(financials["operating_profit"], "3원 (2025 사업연도, 연결)")
        self.assertEqual(financials["net_income"], "2원 (2025 사업연도, 연결)")

        employees = dart_employee_fields(
            [
                {"fo_bbm": "사업부", "sm": "99"},
                {"fo_bbm": "성별합계", "sm": "60"},
                {"fo_bbm": "성별합계", "sm": "40"},
            ],
            2025,
        )
        self.assertEqual(employees["scale"], "100명 (2025 사업보고서)")

    def test_dart_rejects_an_exact_name_when_business_number_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            index = Path(directory) / "CORPCODE.xml"
            index.write_text(
                "<result><list><corp_code>00126380</corp_code>"
                "<corp_name>삼성전자</corp_name><corp_eng_name>SAMSUNG ELECTRONICS</corp_eng_name>"
                "<stock_code>005930</stock_code><modify_date>20260101</modify_date>"
                "</list></result>",
                encoding="utf-8",
            )
            client = OpenDartCompanyClient("test-key")
            company = {
                "status": "000",
                "corp_code": "00126380",
                "corp_name": "삼성전자",
                "bizr_no": "1248100998",
            }
            with (
                patch.object(client, "_corp_code_file", return_value=index),
                patch.object(client, "_json", return_value=company),
                patch.object(client, "_latest_report_fields", return_value=({}, {})),
            ):
                result = client.lookup(
                    {"names": ["삼성전자"], "business_no": "9999999999"}
                )

        self.assertEqual(result["status"], "no_match")
        self.assertEqual(result["fields"], {})

    def test_dart_profile_only_mode_skips_slow_reports(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            index = Path(directory) / "CORPCODE.xml"
            index.write_text(
                "<result><list><corp_code>00126380</corp_code>"
                "<corp_name>삼성전자</corp_name><corp_eng_name>SAMSUNG ELECTRONICS</corp_eng_name>"
                "<stock_code>005930</stock_code><modify_date>20260101</modify_date>"
                "</list></result>",
                encoding="utf-8",
            )
            client = OpenDartCompanyClient("test-key", include_reports=False)
            company = {
                "status": "000",
                "corp_code": "00126380",
                "corp_name": "삼성전자",
                "bizr_no": "1248100998",
            }
            with (
                patch.object(client, "_corp_code_file", return_value=index),
                patch.object(client, "_json", return_value=company),
                patch.object(client, "_latest_report_fields") as reports,
            ):
                result = client.lookup({"names": ["삼성전자"]})

        self.assertEqual(result["status"], "matched")
        reports.assert_not_called()

    def test_dart_keeps_unique_index_binding_when_profile_name_spelling_changes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            index = Path(directory) / "CORPCODE.xml"
            index.write_text(
                "<result><list><corp_code>00164779</corp_code>"
                "<corp_name>SK하이닉스</corp_name><corp_eng_name>SK hynix Inc.</corp_eng_name>"
                "<stock_code>000660</stock_code><modify_date>20240328</modify_date>"
                "</list></result>",
                encoding="utf-8",
            )
            client = OpenDartCompanyClient("test-key", include_reports=False)
            company = {
                "status": "000",
                "corp_code": "00164779",
                "corp_name": "에스케이하이닉스(주)",
                "corp_name_eng": "SK hynix Inc.",
                "bizr_no": "1268103725",
            }
            with (
                patch.object(client, "_corp_code_file", return_value=index),
                patch.object(client, "_json", return_value=company),
            ):
                result = client.lookup({"names": ["SK 하이닉스"]})

        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["fields"]["business_number"], "126-81-03725")
        self.assertEqual(
            result["sources"][0]["identity_reason"],
            "official_registry_exact_index_name_same_corp_code",
        )

    def test_fsc_accepts_only_one_exact_legal_name(self) -> None:
        payload = {
            "candidates": [
                {"corpNm": "리더스시스템", "bzno": "1111111111"},
                {"corpNm": "엔비디아", "bzno": "2222222222", "enpRprFnm": "대표"},
            ],
            "b_no_cross_check": {"checked": False, "matched_candidates": []},
        }
        with patch("core.enterprise_official._proxy_json", return_value=payload):
            matched = _lookup_fsc({"names": ["엔비디아"]})
            rejected = _lookup_fsc({"names": ["NVIDIA"]})

        self.assertEqual(matched["status"], "matched")
        self.assertEqual(matched["fields"]["company"], "엔비디아")
        self.assertEqual(rejected["status"], "no_match")
        self.assertEqual(rejected["fields"], {})


if __name__ == "__main__":
    unittest.main()
