from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path


def load_importer():
    path = Path(__file__).resolve().parents[1] / "scripts" / "import_serper_log.py"
    spec = importlib.util.spec_from_file_location("import_serper_log", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class ImportSerperLogTest(unittest.TestCase):
    def test_parser_handles_concatenated_records(self) -> None:
        importer = load_importer()
        text = (
            "2026-07-27 14:44:00\tfirst query\tsearch\t\t\t1\t3\t1\t684"
            "2026-07-27 14:45:07\tsite:koreascience.kr second\tsearch\t\t\t2\t5\t1\t912\n"
        )

        entries = importer.parse_entries(text)

        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["query"], "first query")
        self.assertEqual(entries[1]["start"], 6)
        self.assertEqual(entries[1]["timestamp"].isoformat(), "2026-07-27T05:45:07+00:00")


if __name__ == "__main__":
    unittest.main()
