from __future__ import annotations

import unittest

from core.code_inspect import inspect_code_payload, normalize_code_inspect_level


class CodeInspectTest(unittest.TestCase):
    def test_korean_medium_level_alias(self) -> None:
        self.assertEqual(normalize_code_inspect_level("중"), "medium")
        self.assertEqual(normalize_code_inspect_level("중간 수준"), "medium")

    def test_payload_inspection_returns_file_line_findings(self) -> None:
        result = inspect_code_payload(
            {
                "level": "중",
                "target": "connector patch",
                "files": [
                    {
                        "path": "core/connectors/example.py",
                        "content": "import httpx\n\nAPI_TOKEN = 'real-token-value-12345'\nhttpx.get('https://example.com')\n",
                    }
                ],
            }
        )

        self.assertEqual(result["schema_version"], "code_inspect/v1")
        self.assertEqual(result["level"], "medium")
        self.assertEqual(result["input_status"], "inspected")
        self.assertEqual(result["file_count"], 1)
        self.assertGreaterEqual(result["finding_count"], 2)
        rule_ids = {item["rule_id"] for item in result["findings"]}
        self.assertIn("hardcoded-secret", rule_ids)
        self.assertIn("network-call-without-timeout", rule_ids)
        self.assertTrue(all("path" in item and "line" in item for item in result["findings"]))


if __name__ == "__main__":
    unittest.main()
