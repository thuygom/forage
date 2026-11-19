from __future__ import annotations

import argparse
from pathlib import Path
import unittest
from unittest.mock import patch

from enterpriseDB import evaluate_biz_no_finder as harness


WORKBOOK = Path(__file__).resolve().parents[1] / "enterpriseDB" / "ocr_review_명함정리_샘플.xlsx"


class BizNoFinderEvaluationTest(unittest.TestCase):

    def test_evaluation_sends_only_pre_target_fields(self) -> None:
        sent: dict[str, object] = {}
        case = {
            "key": "샘플1:2",
            "sheet": "샘플1",
            "row": 2,
            "company": "테스트",
            "expected": "124-81-00998",
            "payload": {
                "회사명(Company)": "테스트",
                "주소(Address)": "서울시 강남구",
                "식별여부": "1248100998",
            },
        }
        args = argparse.Namespace(
            base_url="https://example.test",
            respect_robots=True,
            search_limit=7,
            max_queries=3,
            timeout=1.0,
        )

        def fake_post(_base: str, _path: str, payload: dict[str, object], _timeout: float):
            sent.update(payload)
            return {
                "status": "found",
                "decision": "auto_accept",
                "business_registration_number": "124-81-00998",
                "recommended_candidate": "124-81-00998",
                "policy_version": "biz_no_finder_policy/1.5.0",
                "candidates": [],
                "errors": [],
            }

        with patch.object(harness, "post_json", side_effect=fake_post):
            record = harness.evaluate(case, args)

        self.assertNotIn("식별여부", sent)
        self.assertNotIn("식별정보(회사명)", sent)
        self.assertTrue(record["correct"])

    def test_missing_scope_counts_unlabeled_auto_accepts(self) -> None:
        cases = [{"key": "샘플1:2"}]
        records = {
            "샘플1:2": {
                "expected": "",
                "accepted": "124-81-00998",
                "correct": None,
                "decision": "auto_accept",
                "status": "found",
            }
        }

        report = harness.metrics(cases, records)

        self.assertEqual(report["auto_accepted"], 1)
        self.assertEqual(report["acceptance_rate"], 1.0)
        self.assertIsNone(report["auto_precision"])


if __name__ == "__main__":
    unittest.main()
