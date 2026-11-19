"""Copy unexpired news results into PostgreSQL without extending their 24-hour TTL."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.news_result_cache import NEWS_RESULT_CACHE_TTL_SECONDS, _news_database_url, _news_cache_path
from core import postgres_cache


def migrate(source: Path, dsn: str) -> dict[str, int]:
    import psycopg
    if not dsn:
        raise ValueError("PostgreSQL news cache URL is required")
    counts = {"source_rows": 0, "copied": 0, "expired": 0, "invalid": 0}
    if not source.is_file():
        return counts
    with sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True) as database:
        rows = database.execute("SELECT cache_key,stored_at,payload_json FROM responses").fetchall()
    now = time.time()
    with psycopg.connect(dsn, connect_timeout=5) as database:
        for key, stored_at, raw in rows:
            counts["source_rows"] += 1
            expires = float(stored_at) + NEWS_RESULT_CACHE_TTL_SECONDS
            if expires <= now:
                counts["expired"] += 1
                continue
            try:
                payload = json.loads(raw)
                if not isinstance(payload, dict):
                    raise ValueError("invalid cache payload")
            except (ValueError, TypeError):
                counts["invalid"] += 1
                continue
            counts["copied"] += postgres_cache.put(database, "news", "result", key, payload, stored_at, expires, preserve_newer=True)
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=_news_cache_path())
    args = parser.parse_args()
    print(json.dumps(migrate(args.source, _news_database_url())))
