"""Prepare WebSearchAgent's current company-news cache before a report rollout.

Dry run by default. --execute can call search providers and the configured
OpenAI model. It never changes a report or upgrades old cache entries.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import postgres_cache
from core.noteapp_complete import NEWS_RESULT_ANALYSIS_VERSION, news_company_identity, prepare_payload

PUBLIC_FIELDS = frozenset({"name", "nameEn", "회사명", "별칭", "aliases", "industry", "ksicName", "업종",
                           "bizNo", "businessNumber", "사업자번호", "jurirNo", "corporateNumber", "법인번호",
                           "homepage", "홈페이지", "mainProducts", "주요제품/서비스", "address", "주소"})


def companies_from_input(data, maximum):
    if not isinstance(data, list) or not 1 <= maximum <= 200 or len(data) > maximum:
        raise ValueError("Input must be a list within the explicit company limit (1..200)")
    result, seen = [], set()
    for raw in data:
        if not isinstance(raw, dict):
            raise ValueError("Each company must be an object")
        company = {key: value for key, value in raw.items() if key in PUBLIC_FIELDS
                   and (isinstance(value, str) or isinstance(value, list) and all(isinstance(v, str) for v in value))}
        prepared = prepare_payload({"company": company}, "news")
        identity = news_company_identity(prepared.get("company") or {})
        if not identity.get("회사명"):
            raise ValueError("Each company must have a name")
        key = json.dumps(identity, ensure_ascii=False, sort_keys=True)
        if key not in seen:
            seen.add(key)
            result.append((company, identity))
    return result


def cached_identity_exists(identity):
    """Verify that the actual shared PostgreSQL result exists and has not expired."""
    import psycopg
    dsn = postgres_cache.database_url()
    if not dsn:
        raise RuntimeError("WebSearch PostgreSQL cache is not configured")
    with psycopg.connect(dsn, connect_timeout=3, options="-c statement_timeout=5000") as conn:
        candidates = conn.execute("""SELECT payload_toon,payload_json FROM websearchagent.news_cache
            WHERE cache_layer='result' AND expires_at>CURRENT_TIMESTAMP
              AND analysis_version=%s AND company_search_name=lower(%s)""",
            (NEWS_RESULT_ANALYSIS_VERSION, identity.get('회사명'))).fetchall()
        return any(postgres_cache.load_document(encoded, legacy).get('company_identity') == identity
                   for encoded, legacy in candidates)


def prewarm(rows, *, execute=False):
    results = []
    if not execute:
        return {"mode": "dry_run", "analysis_version": NEWS_RESULT_ANALYSIS_VERSION,
                "companies": len(rows), "search_calls": 0, "results": []}
    # Import only for execution: a dry run needs no search client, model or DB.
    from scripts.serve_crawl_dashboard import complete_news_with_analysis
    for company, identity in rows:
        try:
            if cached_identity_exists(identity):
                results.append({"name": identity["회사명"], "status": "fresh_cache_exists"})
                continue
            response = complete_news_with_analysis({"company": company})
            exists = cached_identity_exists(identity)
            quality = (response.get("search_metadata") or {}).get("quality") or {}
            relevance = quality.get("relevance") or {}
            status = "cached" if exists else (
                "pending_review" if relevance.get("status") == "pending" else "not_cached"
            )
            results.append({"name": identity["회사명"], "status": status,
                            "article_count": len(response.get("items") or [])})
            # Partial responses and provider failures are not silently treated as
            # a successful prewarm or retried across the rest of the batch.
            if not exists:
                break
        except Exception as exc:
            results.append({"name": identity["회사명"], "status": "failed", "error_type": type(exc).__name__})
            break
    return {"mode": "execute", "analysis_version": NEWS_RESULT_ANALYSIS_VERSION,
            "companies": len(rows), "processed": len(results), "results": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--companies", type=Path, required=True, help="JSON list of public company fields")
    parser.add_argument("--max-companies", type=int, default=20, help="Bound one run to at most 200 companies")
    parser.add_argument("--execute", action="store_true", help="Run real search/model work for uncached companies")
    args = parser.parse_args()
    if args.companies.stat().st_size > 1024 * 1024:
        parser.error("Company list exceeds 1 MiB")
    rows = companies_from_input(json.loads(args.companies.read_text()), args.max_companies)
    print(json.dumps(prewarm(rows, execute=args.execute), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
