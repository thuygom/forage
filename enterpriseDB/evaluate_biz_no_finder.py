#!/usr/bin/env python3
"""Masked XLSX evaluation harness for ``POST /v1/bizNo``."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import tempfile
import warnings
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.biz_no_finder import (
    BIZ_NO_FINDER_ENDPOINT,
    BIZ_NO_FINDER_POLICY_VERSION,
    format_business_number,
    valid_business_number,
)
from enterpriseDB.enrich_enterprise_db import clean, digits, parse_bool, post_json, utc_now


SAMPLE_SHEETS = tuple(f"샘플{number}" for number in range(1, 6))
SOURCE_SHEET = "원본"
EXPECTED_COLUMN = "식별여부"
KEY_COLUMNS = ("데이터셋", "이미지")
OUTPUT_COLUMNS = (
    "bizNoFinder 상태",
    "bizNoFinder 결정",
    "bizNoFinder 자동확정",
    "bizNoFinder 추천후보",
    "bizNoFinder 자동확정정답",
    "bizNoFinder 후보",
    "bizNoFinder 근거URL",
    "bizNoFinder 오류",
)


def parser() -> argparse.ArgumentParser:
    base = Path(__file__).resolve().parent
    result = argparse.ArgumentParser(description="Evaluate bizNoFinder without sending ground-truth fields.")
    result.add_argument("--input-xlsx", type=Path, default=base / "ocr_review_명함정리_샘플.xlsx")
    result.add_argument("--output-xlsx", type=Path, default=base / "ocr_review_명함정리_샘플_bizno_finder_v3.xlsx")
    result.add_argument("--progress-file", type=Path, default=base / "bizno_finder_evaluation_v3.jsonl")
    result.add_argument("--base-url", default="http://127.0.0.1:9101")
    result.add_argument("--scope", choices=("labeled", "missing", "all"), default="labeled")
    result.add_argument("--respect-robots", type=parse_bool, default=True)
    result.add_argument("--search-limit", type=int, default=7)
    result.add_argument("--max-queries", type=int, default=3)
    result.add_argument("--max-cases", type=int, default=0)
    result.add_argument("--workers", type=int, default=1)
    result.add_argument("--timeout", type=float, default=60.0)
    result.add_argument("--refresh", action="store_true")
    result.add_argument("--execute", action="store_true", help="Actually call the API and write output files.")
    result.add_argument("--min-auto-precision", type=float, default=0.99)
    result.add_argument("--min-auto-coverage", type=float, default=0.05)
    result.add_argument("--max-auto-errors", type=int, default=0)
    return result


def row_dict(headers: list[str], values: tuple[object, ...]) -> dict[str, object]:
    return {header: values[index] if index < len(values) else None for index, header in enumerate(headers)}


def load_cases(path: Path, scope: str) -> list[dict[str, Any]]:
    from openpyxl import load_workbook

    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Workbook contains no default style")
        workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        source_rows = workbook[SOURCE_SHEET].iter_rows(values_only=True)
        source_headers = [str(value or "") for value in next(source_rows)]
        raw = {
            tuple(clean(row[source_headers.index(column)]) for column in KEY_COLUMNS): row_dict(source_headers, row)
            for row in source_rows
        }
        cases: list[dict[str, Any]] = []
        for sheet in SAMPLE_SHEETS:
            rows = workbook[sheet].iter_rows(values_only=True)
            headers = [str(value or "") for value in next(rows)]
            for row_number, values in enumerate(rows, start=2):
                reviewed = row_dict(headers, values)
                expected_digits = digits(reviewed.get(EXPECTED_COLUMN))
                labeled = valid_business_number(expected_digits)
                if scope == "labeled" and not labeled:
                    continue
                if scope == "missing" and labeled:
                    continue
                key_values = tuple(clean(reviewed.get(column)) for column in KEY_COLUMNS)
                source = raw.get(key_values)
                if not source:
                    raise ValueError(f"missing {SOURCE_SHEET} row for {sheet}:{row_number} {key_values}")
                cases.append(
                    {
                        "key": f"{sheet}:{row_number}",
                        "sheet": sheet,
                        "row": row_number,
                        "company": clean(source.get("회사명(Company)")),
                        "payload": {**source},
                        "expected": format_business_number(expected_digits),
                    }
                )
        return cases
    finally:
        workbook.close()


def load_progress(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    records: dict[str, dict[str, Any]] = {}
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid JSONL at {path}:{line_number}") from exc
            if isinstance(row, dict) and row.get("key"):
                records[str(row["key"])] = row
    return records


def append_progress(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def evaluate(case: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    payload = {
        **case["payload"],
        "respect_robots": args.respect_robots,
        "search_limit": args.search_limit,
        "max_queries": args.max_queries,
    }
    # Ground truth and every post-식별여부 field are deliberately absent.
    payload.pop(EXPECTED_COLUMN, None)
    try:
        response = post_json(args.base_url, BIZ_NO_FINDER_ENDPOINT, payload, args.timeout)
        if response.get("policy_version") != BIZ_NO_FINDER_POLICY_VERSION:
            raise RuntimeError(
                f"resolver policy mismatch: {response.get('policy_version') or 'missing'}"
            )
        accepted = clean(response.get("business_registration_number"))
        recommended = clean(response.get("recommended_candidate"))
        candidates = [
            clean(candidate.get("business_registration_number"))
            for candidate in response.get("candidates") or []
            if isinstance(candidate, dict) and clean(candidate.get("business_registration_number"))
        ]
        urls = list(
            dict.fromkeys(
                clean(source.get("url"))
                for candidate in response.get("candidates") or []
                if isinstance(candidate, dict)
                for source in candidate.get("sources") or []
                if isinstance(source, dict) and clean(source.get("url"))
            )
        )
        errors = [clean(value) for value in response.get("errors") or [] if clean(value)]
        return {
            **{key: case[key] for key in ("key", "sheet", "row", "company", "expected")},
            "status": clean(response.get("status")),
            "decision": clean(response.get("decision")),
            "accepted": accepted,
            "recommended": recommended,
            "candidates": candidates,
            "urls": urls,
            "errors": errors,
            "correct": bool(accepted and accepted == case["expected"]) if case["expected"] else None,
            "policy_version": clean(response.get("policy_version")),
            "respect_robots": args.respect_robots,
            "evaluated_at": utc_now(),
        }
    except Exception as exc:
        return {
            **{key: case[key] for key in ("key", "sheet", "row", "company", "expected")},
            "status": "request_error",
            "decision": "abstain",
            "accepted": "",
            "recommended": "",
            "candidates": [],
            "urls": [],
            "errors": [f"{type(exc).__name__}: {exc}"],
            "correct": None,
            "policy_version": "",
            "respect_robots": args.respect_robots,
            "evaluated_at": utc_now(),
        }


def metrics(cases: list[dict[str, Any]], records: dict[str, dict[str, Any]]) -> dict[str, Any]:
    selected = [records[case["key"]] for case in cases if case["key"] in records]
    labeled = [record for record in selected if record.get("expected")]
    accepted = [record for record in selected if record.get("accepted")]
    labeled_accepted = [record for record in accepted if record.get("expected")]
    correct = sum(record.get("correct") is True for record in labeled_accepted)
    wrong = sum(record.get("correct") is False for record in labeled_accepted)
    candidate_hits = sum(record["expected"] in (record.get("candidates") or []) for record in labeled)
    return {
        "selected_cases": len(cases),
        "completed_cases": len(selected),
        "labeled_cases": len(labeled),
        "auto_accepted": len(accepted),
        "auto_correct": correct,
        "auto_wrong": wrong,
        "auto_precision": round(correct / len(labeled_accepted), 4) if labeled_accepted else None,
        "auto_coverage": round(len(labeled_accepted) / len(labeled), 4) if labeled else None,
        "acceptance_rate": round(len(accepted) / len(selected), 4) if selected else None,
        "candidate_recall": round(candidate_hits / len(labeled), 4) if labeled else None,
        "review_required": sum(record.get("decision") == "review" for record in selected),
        "abstained": sum(record.get("decision") == "abstain" for record in selected),
        "request_errors": sum(record.get("status") == "request_error" for record in selected),
    }


def write_workbook(input_path: Path, output_path: Path, records: dict[str, dict[str, Any]]) -> None:
    from openpyxl import load_workbook
    from openpyxl.styles import Font, PatternFill

    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Workbook contains no default style")
        workbook = load_workbook(input_path)
    try:
        for sheet in SAMPLE_SHEETS:
            worksheet = workbook[sheet]
            start = worksheet.max_column + 1
            for offset, header in enumerate(OUTPUT_COLUMNS):
                cell = worksheet.cell(1, start + offset, header)
                cell.fill = PatternFill("solid", fgColor="305496")
                cell.font = Font(color="FFFFFF", bold=True)
                worksheet.column_dimensions[cell.column_letter].width = 24 if offset < 5 else 48
            for row_number in range(2, worksheet.max_row + 1):
                record = records.get(f"{sheet}:{row_number}")
                if not record:
                    continue
                values = (
                    record["status"],
                    record["decision"],
                    record["accepted"],
                    record["recommended"],
                    "TRUE" if record.get("correct") is True else ("FALSE" if record.get("correct") is False else ""),
                    ", ".join(record["candidates"]),
                    "\n".join(record["urls"]),
                    " | ".join(record["errors"]),
                )
                color = "C6EFCE" if record.get("correct") is True or (
                    not record.get("expected") and record.get("accepted")
                ) else (
                    "F4CCCC" if record.get("correct") is False else "FFF2CC"
                )
                for offset, value in enumerate(values):
                    worksheet.cell(row_number, start + offset, value).fill = PatternFill("solid", fgColor=color)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=output_path.parent, suffix=".xlsx", delete=False) as handle:
            temporary = Path(handle.name)
        try:
            workbook.save(temporary)
            os.replace(temporary, output_path)
        finally:
            temporary.unlink(missing_ok=True)
    finally:
        workbook.close()


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    cases = load_cases(args.input_xlsx.resolve(), args.scope)
    if args.max_cases:
        cases = cases[: max(0, args.max_cases)]
    if not args.execute:
        print(json.dumps({"mode": "dry-run", "network_requests": 0, "cases": len(cases), "scope": args.scope,
                          "ground_truth_sent_to_api": False, "input_xlsx": str(args.input_xlsx)}, ensure_ascii=False, indent=2))
        return 0

    cached = {} if args.refresh else {
        key: record
        for key, record in load_progress(args.progress_file).items()
        if record.get("policy_version") == BIZ_NO_FINDER_POLICY_VERSION
        and record.get("respect_robots") is args.respect_robots
        and record.get("status") != "request_error"
    }
    pending = [case for case in cases if case["key"] not in cached]
    with ThreadPoolExecutor(max_workers=max(1, min(args.workers, 4))) as executor:
        reused = len(cases) - len(pending)
        for index, (case, record) in enumerate(
            zip(pending, executor.map(lambda value: evaluate(value, args), pending)), start=1
        ):
            cached[case["key"]] = record
            append_progress(args.progress_file, record)
            print(f"[{reused + index}/{len(cases)}] {record['status']} {case['company']}", file=sys.stderr)

    report = metrics(cases, cached)
    write_workbook(args.input_xlsx, args.output_xlsx, cached)
    report.update({"scope": args.scope, "output_xlsx": str(args.output_xlsx), "progress_file": str(args.progress_file)})
    gate_passed = True
    if args.scope == "labeled":
        gate_passed = bool(
            report["completed_cases"] == report["selected_cases"]
            and report["auto_precision"] is not None
            and report["auto_precision"] >= args.min_auto_precision
            and report["auto_coverage"] >= args.min_auto_coverage
            and report["auto_wrong"] <= args.max_auto_errors
            and report["request_errors"] == 0
        )
        report["release_gate"] = "passed" if gate_passed else "failed"
    else:
        report["release_gate"] = "not_applicable"
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if gate_passed else 2


if __name__ == "__main__":
    raise SystemExit(main())
