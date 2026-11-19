"""Compare news quality/cold provider dispatches against identical captured data.

One Naver fetch (50 results) and at most two Serper fetches per company. Existing
Serper cache is honored. Replay itself makes no network or LLM calls.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import noteapp_complete as news
from core.search import create_search_client

COMPANIES = ["샘플코프", "한컴", "유한양행", "다우기술", "아이퀘스트", "널담", "롯데", "링크프라이스", "오라클", "패스트캠퍼스", "녹투", "전자신문"]


def benchmark(company: str, limit: int) -> dict:
    payload = {"company": {"회사명": company}, "limit": limit}
    prepared = news.prepare_payload(payload, "news")
    queries = news.news_search_queries(prepared)
    jobs = [("naver_news", queries[0].removesuffix(" 뉴스"))] + [("serper", query) for query in queries]
    captures = {}

    def capture(job):
        provider, query = job
        started = time.monotonic()
        try:
            client = create_search_client(provider)
            client.timeout = 6.0
            values = client.search(query, limit=50 if provider == "naver_news" else 10, query_intent="noteapp_complete:news")
            return job, (values, time.monotonic() - started, None)
        except Exception as exc:
            return job, ([], time.monotonic() - started, f"{type(exc).__name__}: {exc}")

    with ThreadPoolExecutor(max_workers=3) as pool:
        captures.update(pool.map(capture, jobs))

    reports = {}
    for mode in ("parallel", "adaptive"):
        calls = []

        class Replay:
            def __init__(self, provider):
                self.provider = provider

            def search(self, query, *, limit, query_intent):
                calls.append(self.provider)
                values, duration, error = captures[(self.provider, query)]
                # Preserve the hedge trigger and latency ordering of the capture.
                time.sleep(duration)
                if error:
                    raise RuntimeError(error)
                values = deepcopy(values)
                return values[:limit] if self.provider == "naver_news" else values

        with patch.dict(os.environ, {"WEB_SEARCH_NEWS_SEARCH_MODE": mode, "WEB_SEARCH_NEWS_VALUE_LLM_DISABLED": "1"}), patch.object(news, "enrich_news_thumbnails", return_value=None):
            started = time.monotonic()
            result = news.complete_news(payload, search_client_factory=Replay)
            elapsed = time.monotonic() - started
        reports[mode] = {
            "count": result["count"], "serper_dispatches": calls.count("serper"),
            "naver_dispatches": calls.count("naver_news"), "replay_seconds": round(elapsed, 3),
            "titles": [item["title"] for item in result["items"]],
            "urls": [item["article_url"] for item in result["items"]],
            "quality": result.get("search_metadata", {}).get("quality"),
            "subtasks": result.get("subtasks"),
        }
    old, new = reports["parallel"], reports["adaptive"]
    return {"company": company, "captures": [{"provider": provider, "count": len(values), "seconds": round(duration, 3), "error": error} for (provider, _), (values, duration, error) in captures.items()], **reports,
            "count_delta": new["count"] - old["count"], "saved_serper_dispatches": old["serper_dispatches"] - new["serper_dispatches"]}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", help="Authorize the bounded provider capture")
    parser.add_argument("--companies", nargs="*", default=COMPANIES)
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--output", type=Path, help="Save the complete captured comparison report")
    args = parser.parse_args()
    if not args.live:
        parser.error("--live is required for provider capture")
    rows = []
    for company in args.companies:
        row = benchmark(company, args.limit)
        rows.append(row)
        print(json.dumps({"company": company, "baseline_articles": row["parallel"]["count"], "adaptive_articles": row["adaptive"]["count"], "saved_serper_dispatches": row["saved_serper_dispatches"]}, ensure_ascii=False), flush=True)
    summary = {
        "companies": len(rows), "baseline_articles": sum(r["parallel"]["count"] for r in rows),
        "adaptive_articles": sum(r["adaptive"]["count"] for r in rows),
        "baseline_serper_dispatches": sum(r["parallel"]["serper_dispatches"] for r in rows),
        "adaptive_serper_dispatches": sum(r["adaptive"]["serper_dispatches"] for r in rows),
        "regressed_companies": [r["company"] for r in rows if r["count_delta"] < 0],
        "note": "Dispatches are cold-cache opportunities, not invoices. Serper captures may already be cached; replay has no external calls."
    }
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps({"summary": summary, "companies": rows}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"summary": summary}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
