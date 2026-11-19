"""Preserve all legacy cache data and clocks; classify by recorded API intent."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import postgres_cache as cache
from core.connectors.serper import _cache_key, SerperSearchClient
from core.usage import usage_dir, search_audit_dir
from core.utils import canonicalize_url


def audit_categories(directory: Path):
    queries, urls = defaultdict(set), defaultdict(set)
    for path in sorted(directory.glob("*.jsonl")):
        for line in path.open():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            api = cache.intent_category(event.get("query_intent"))
            if not api:
                continue
            apis = {api, "social"} if str(event.get("query_intent", "")).startswith("linkedin_profile") else {api}
            queries[event.get("query", "")].update(apis)
            for url in event.get("result_urls") or []:
                urls[canonicalize_url(url)].update(apis)
    return queries, urls


def serper_ttl(key, payload):
    params = payload.get("searchParameters") or {}
    request = {k: v for k, v in params.items() if k in ("q", "num", "page", "gl", "hl")}
    endpoint = SerperSearchClient.news_endpoint if params.get("type") == "news" else SerperSearchClient.endpoint
    requests = [request]
    if request.get("page") == 1:
        requests.append({k: v for k, v in request.items() if k != "page"})
    for ttl in (72000, 259200):
        for value in requests:
            candidates = [value, {**value, "news_schema": 2}]
            if any(_cache_key(endpoint, candidate, ttl) == key for candidate in candidates):
                return ttl
    return None  # Old one-way keys do not always retain their TTL parameters.


def source_rows(directory: Path, audits: Path):
    queries, urls = audit_categories(audits)
    specs = (("complete_news.sqlite3", "responses", "cache_key,stored_at,payload_json", "result"),
             ("serper.sqlite3", "responses", "cache_key,stored_at,payload_json", "serper"),
             ("resources.sqlite3", "resources", "key,expires,payload", "resource"))
    for filename, table, columns, layer in specs:
        source = directory / filename
        if not source.is_file():
            continue
        with sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True) as database:
            for key, clock, raw in database.execute("SELECT " + columns + " FROM " + table):
                payload = json.loads(raw)
                if layer == "result":
                    apis, stored, expires = {"news"}, float(clock), float(clock) + 86400
                elif layer == "serper":
                    params = payload.get("searchParameters") or {}
                    apis = {"news"} if params.get("type") == "news" else queries.get(params.get("q"), set())
                    stored = float(clock)
                    ttl = serper_ttl(key, payload)
                    expires = stored + ttl if ttl else None
                else:
                    stored, expires = None, float(clock)
                    if isinstance(payload, list):
                        apis = {"profile", "social"} if payload and "linkedin" in str(payload[0].get("source", "")) else set()
                    else:
                        apis = urls.get(canonicalize_url(str(payload.get("url") or "")), set())
                yield apis or {"legacy"}, layer, key, payload, stored, expires


def _digest(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def migrate(directory: Path, audits: Path, dsn: str, *, verify_only=False):
    import psycopg
    from psycopg import sql
    if not dsn:
        raise ValueError("PostgreSQL cache URL is required")
    counts = Counter()
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        for apis, layer, key, payload, stored, expires in source_rows(directory, audits):
            counts["source_rows"] += 1
            for api in sorted(apis):
                if not verify_only:
                    counts["copied"] += cache.put(conn, api, layer, key, payload, stored, expires, preserve_newer=True)
                row = conn.execute(sql.SQL(
                    "SELECT payload_toon,payload_json,extract(epoch FROM stored_at)::double precision,"
                    "extract(epoch FROM expires_at)::double precision FROM {} WHERE cache_layer=%s AND cache_key=%s"
                ).format(cache._table(api)), (layer, key)).fetchone()
                if row:
                    row = (cache.load_document(row[0],row[1]),row[2],row[3])
                if not row or _digest(row[0]) != _digest(payload):
                    raise ValueError("cache payload verification failed")
                for original, target in ((stored, row[1]), (expires, row[2])):
                    if (original is None) != (target is None) or (original is not None and abs(original-target) > 0.000001):
                        raise ValueError("cache clock verification failed")
                counts[api + ":" + layer] += 1
            counts["verified_source_rows"] += 1
    return dict(counts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=usage_dir().parent / "cache")
    parser.add_argument("--audits", type=Path, default=search_audit_dir())
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()
    print(json.dumps(migrate(args.source, args.audits, cache.database_url(), verify_only=args.verify_only), sort_keys=True))
