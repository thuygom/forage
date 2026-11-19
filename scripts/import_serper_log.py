#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import re
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.usage import iter_search_audit_events, record_search_audit  # noqa: E402


ENTRY_PATTERN = re.compile(
    r"(?P<timestamp>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\t"
    r"(?P<query>.*?)\tsearch\t\t\t"
    r"(?P<page>\d+)\t(?P<limit>\d+)\t(?P<units>\d+)\t(?P<latency>\d+)"
    r"(?=(?:\r?\n)?(?:\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\t|\Z))",
    re.DOTALL,
)


def parse_entries(text: str) -> list[dict[str, object]]:
    entries = []
    for match in ENTRY_PATTERN.finditer(text):
        raw = "\x1f".join(match.groups())
        page = int(match["page"])
        limit = int(match["limit"])
        local_time = datetime.strptime(match["timestamp"], "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=ZoneInfo("Asia/Seoul")
        )
        entries.append(
            {
                "source_event_id": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
                "timestamp": local_time.astimezone(ZoneInfo("UTC")),
                "query": match["query"],
                "requested_limit": limit,
                "start": ((page - 1) * limit) + 1,
                "units": int(match["units"]),
                "duration_ms": int(match["latency"]),
            }
        )
    return entries


def main() -> int:
    parser = argparse.ArgumentParser(description="Import a Serper TSV export into the private search audit ledger.")
    parser.add_argument("path", nargs="?", default=str(ROOT / "log" / "log.log"))
    args = parser.parse_args()

    path = Path(args.path).expanduser()
    entries = parse_entries(path.read_text(encoding="utf-8"))
    existing_ids = {
        str(event.get("source_event_id"))
        for event in iter_search_audit_events(days=366)
        if event.get("source") == "serper_export" and event.get("source_event_id")
    }
    imported = 0
    for entry in entries:
        event_id = str(entry["source_event_id"])
        if event_id in existing_ids:
            continue
        record_search_audit(
            "serper",
            "search",
            query=str(entry["query"]),
            ok=None,
            timestamp=entry["timestamp"],
            units=int(entry["units"]),
            requested_limit=int(entry["requested_limit"]),
            start=int(entry["start"]),
            duration_ms=int(entry["duration_ms"]),
            query_intent="legacy_serper_export",
            source="serper_export",
            source_event_id=event_id,
        )
        existing_ids.add(event_id)
        imported += 1

    print(f"parsed={len(entries)} imported={imported} skipped={len(entries) - imported}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
