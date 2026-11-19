#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.doctor import build_doctor_report  # noqa: E402
from core.registry import SEARCH_PROVIDER_SPECS  # noqa: E402
from core.search import create_search_client  # noqa: E402


SMOKE_CASES: dict[str, dict[str, object]] = {
    "naver_web": {
        "query": "삼성전자 IR",
        "limit": 1,
        "success": "HTTP 200 plus at least one normalized EvidenceRecord.",
    },
    "naver_news": {
        "query": "삼성전자 실적 발표",
        "limit": 1,
        "success": "HTTP 200 plus at least one normalized EvidenceRecord.",
    },
    "youtube": {
        "query": "Samsung Electronics keynote",
        "limit": 1,
        "success": "HTTP 200 plus at least one video/channel EvidenceRecord.",
    },
    "firecrawl_search": {
        "query": "OpenAI official",
        "limit": 1,
        "success": "Firecrawl CLI search returns at least one web result.",
    },
    "watercrawl_search": {
        "query": "OpenAI official",
        "limit": 1,
        "success": "Serper discovers at least one URL and WaterCrawl crawls the top candidate into an EvidenceRecord.",
    },
    "serper": {
        "query": "OpenAI official",
        "limit": 1,
        "success": "Serper search returns at least one normalized EvidenceRecord.",
    },
    "apify_linkedin_profile_search": {
        "query": "홍길동 샘플코프",
        "limit": 1,
        "success": "Apify LinkedIn profile-search Actor returns normalized candidate EvidenceRecord; email is not sent upstream.",
    },
}

PLANNED_NOT_IMPLEMENTED = (
    {
        "provider": "youtube_videos_enrich",
        "priority": "P2",
        "reason": "videos.list enrichment after search.list is not implemented yet.",
    },
    {
        "provider": "x_api_v2",
        "priority": "P2 conditional",
        "reason": "spend cap and retention/delete compliance gate must exist before adapter implementation.",
    },
    {
        "provider": "meta_instagram_facebook",
        "priority": "P3 conditional",
        "reason": "Business/Page/Professional account workflows and App Review gates are not implemented yet.",
    },
    {
        "provider": "tiktok_display",
        "priority": "P3 consent/P4 broad search",
        "reason": "consent-account Display API workflow is not implemented; broad public search remains blocked.",
    },
    {
        "provider": "linkedin_profile_api",
        "priority": "P3 consent/P4 broad search",
        "reason": "Official LinkedIn Profile API consent-only workflow is not implemented; Apify profile-name search is handled separately.",
    },
)


def ready_by_provider(doctor_report: dict[str, Any]) -> dict[str, bool]:
    return {
        item["provider"]: bool(item["ready"])
        for item in doctor_report.get("providers", [])
        if isinstance(item, dict)
    }


def credential_sources_by_provider(doctor_report: dict[str, Any]) -> dict[str, list[dict[str, object]]]:
    return {
        item["provider"]: list(item.get("credentials", []))
        for item in doctor_report.get("providers", [])
        if isinstance(item, dict)
    }


def summarize_record(record: Any) -> dict[str, object]:
    payload = record.to_dict()
    return {
        "title": payload.get("title"),
        "url": payload.get("url"),
        "canonical_url": payload.get("canonical_url"),
        "source": payload.get("source"),
        "confidence": payload.get("confidence"),
        "processing_status": payload.get("processing_status"),
    }


def run_provider_smoke(provider: str) -> dict[str, object]:
    smoke = SMOKE_CASES[provider]
    query = str(smoke.get("query") or "")
    query_env = smoke.get("query_env")
    if query_env:
        query = os.getenv(str(query_env), "")
        if not query:
            return {
                "provider": provider,
                "status": "needs_input",
                "reason": f"{query_env} must contain a full smoke-test endpoint URL.",
                "success_criteria": smoke["success"],
            }

    started = time.monotonic()
    try:
        client = create_search_client(provider)
        records = client.search(query, limit=int(smoke.get("limit", 1)))
    except Exception as exc:
        return {
            "provider": provider,
            "status": "fail",
            "reason": str(exc),
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "success_criteria": smoke["success"],
        }

    status = "pass" if records else "empty"
    return {
        "provider": provider,
        "status": status,
        "record_count": len(records),
        "first_record": summarize_record(records[0]) if records else None,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "success_criteria": smoke["success"],
    }


def build_report(*, run_smoke: bool) -> dict[str, object]:
    doctor = build_doctor_report()
    ready_map = ready_by_provider(doctor)
    credential_sources = credential_sources_by_provider(doctor)
    implemented = {spec.provider: spec for spec in SEARCH_PROVIDER_SPECS}

    provider_rows: list[dict[str, object]] = []
    for provider, smoke in SMOKE_CASES.items():
        spec = implemented[provider]
        row: dict[str, object] = {
            "provider": provider,
            "priority": spec.priority,
            "source_type": spec.source_type,
            "implemented": True,
            "credential_ready": ready_map.get(provider, False),
            "credentials": credential_sources.get(provider, []),
            "smoke_query": smoke.get("query") or f"${smoke.get('query_env')}",
            "success_criteria": smoke["success"],
            "policy_note": spec.policy_note,
            "quota_note": spec.quota_note,
        }
        if run_smoke and ready_map.get(provider, False):
            row["smoke"] = run_provider_smoke(provider)
        elif run_smoke:
            row["smoke"] = {
                "provider": provider,
                "status": "missing_credentials",
                "reason": "required credential was not found by env, *_FILE, or known key file candidates.",
            }
        else:
            row["smoke"] = {"provider": provider, "status": "not_run"}
        provider_rows.append(row)

    return {
        "schema_version": "api-connector-readiness/v1",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "doctor": doctor,
        "providers": provider_rows,
        "planned_not_implemented": list(PLANNED_NOT_IMPLEMENTED),
        "privacy": {
            "credential_values_printed": False,
            "smoke_output_raw_payload_included": False,
        },
    }


def md_bool(value: object) -> str:
    return "yes" if value else "no"


def render_markdown(report: dict[str, object]) -> str:
    lines = [
        "# API Connector Readiness Report",
        "",
        f"- generated_at: `{report['generated_at']}`",
        "- credential_values_printed: `false`",
        "- raw_payloads_included: `false`",
        "",
        "## Implemented Provider Gate",
        "",
        "| provider | priority | implemented | credential_ready | smoke_status | success criteria |",
        "|---|---:|---:|---:|---|---|",
    ]
    for row in report["providers"]:  # type: ignore[index]
        smoke = row.get("smoke") or {}
        lines.append(
            "| {provider} | {priority} | {implemented} | {credential_ready} | {smoke_status} | {success} |".format(
                provider=row["provider"],
                priority=row["priority"],
                implemented=md_bool(row["implemented"]),
                credential_ready=md_bool(row["credential_ready"]),
                smoke_status=smoke.get("status", "unknown"),
                success=str(row["success_criteria"]).replace("|", "\\|"),
            )
        )

    lines.extend(
        [
            "",
            "## Missing Or Conditional Surface",
            "",
            "| provider | priority | reason |",
            "|---|---:|---|",
        ]
    )
    for row in report["planned_not_implemented"]:  # type: ignore[index]
        lines.append(f"| {row['provider']} | {row['priority']} | {row['reason']} |")

    lines.extend(
        [
            "",
            "## Key File Candidates",
            "",
            "The checker looks at environment variables first, then `*_FILE`, then key files under the project `key/` directory.",
            "Values are never printed.",
        ]
    )
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Check API connector credentials and optional live smoke calls.")
    parser.add_argument("--no-smoke", action="store_true", help="Only report credential and implementation readiness.")
    parser.add_argument("--strict", action="store_true", help="Return non-zero unless every implemented provider passes smoke.")
    parser.add_argument("--output-dir", default="outputs/api-connectors", help="Directory for JSON/Markdown reports.")
    args = parser.parse_args()

    report = build_report(run_smoke=not args.no_smoke)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "api-connector-readiness.json"
    md_path = output_dir / "api-connector-readiness.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")

    print(f"json: {json_path}")
    print(f"markdown: {md_path}")

    if args.strict:
        statuses = [(row["provider"], (row.get("smoke") or {}).get("status")) for row in report["providers"]]  # type: ignore[index]
        bad = [(provider, status) for provider, status in statuses if status != "pass"]
        if bad:
            print("strict_fail:", json.dumps(bad, ensure_ascii=False), file=sys.stderr)
            return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
