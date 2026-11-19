"""PostgreSQL cache tables partitioned by the API that owns the work."""
from __future__ import annotations

import json
import os
from pathlib import Path

from .workspace_usage import current_usage_context
from .storage import dump_document, load_document

CACHE_TABLES = {name: name + "_cache" for name in (
    "news", "publication", "award", "social", "profile", "company_homepage",
    "enterprise", "business_number", "search", "crawl", "legacy",
)}


def database_url() -> str:
    if value := os.getenv("WEB_SEARCH_CACHE_DATABASE_URL", "").strip():
        return value
    path = os.getenv("WEB_SEARCH_CACHE_DATABASE_URL_FILE", "").strip()
    return Path(path).read_text().strip() if path else ""


def intent_category(intent: str | None) -> str | None:
    value = (intent or "").lower().replace("-", "_")
    if value.startswith("noteapp_complete:"):
        purpose = value.split(":", 1)[1].removesuffix("_fallback").removesuffix("_business")
        if purpose in CACHE_TABLES:
            return purpose
    if value.startswith("person_evidence:"):
        part = value.split(":")[1]
        return {"publications": "publication", "books": "publication", "awards": "award"}.get(part, "profile")
    if value.startswith("linkedin_profile"):
        return "profile"
    if value.startswith("enterprise_db"):
        return "enterprise"
    if value == "biz_no_finder":
        return "business_number"
    if value == "company_profile":
        return "company_homepage"
    return None


def category(*, intent: str | None = None, resource: bool = False) -> str:
    path = current_usage_context().get("route_path", "").rstrip("/")
    if path.startswith("/v1/complete/"):
        purpose = path.rsplit("/", 1)[-1].replace("-", "_")
        if purpose in CACHE_TABLES:
            return purpose
    if "biz-no" in path or "biz_no" in path:
        return "business_number"
    if "enterprise" in path:
        return "enterprise"
    if selected := intent_category(intent):
        return selected
    if "linkedin" in path:
        return "profile"
    return "crawl" if resource else "search"


def _table(name: str):
    from psycopg import sql
    return sql.Identifier("websearchagent", CACHE_TABLES[name])


def read(dsn: str, api: str, layer: str, key: str):
    """Keep original clocks; an unclassified legacy hit is promoted on actual use."""
    import psycopg
    from psycopg import sql
    with psycopg.connect(dsn, connect_timeout=3) as conn:
        for selected in (api, "legacy") if api != "legacy" else (api,):
            row = conn.execute(sql.SQL(
                "SELECT payload_toon,payload_json,extract(epoch FROM stored_at)::double precision,"
                "extract(epoch FROM expires_at)::double precision FROM {} WHERE cache_layer=%s AND cache_key=%s"
            ).format(_table(selected)), (layer, key)).fetchone()
            if row:
                row = (load_document(row[0], row[1]), row[2], row[3])
                if selected != api:
                    put(conn, api, layer, key, row[0], row[1], row[2], preserve_newer=True)
                return row
    return None


def put(conn, api: str, layer: str, key: str, payload, stored_at, expires_at, *, preserve_newer=False):
    from psycopg import sql
    scoped_news = api == "news" and isinstance(payload, dict) and payload.get("scope") == "academic_research"
    conflict = (" WHERE cache.stored_at < EXCLUDED.stored_at OR "
                "(cache.stored_at IS NULL AND (EXCLUDED.stored_at IS NOT NULL "
                "OR cache.expires_at < EXCLUDED.expires_at))") if preserve_newer else ""
    count = conn.execute(sql.SQL(
        "INSERT INTO {} AS cache (cache_layer,cache_key,payload_toon,stored_at,expires_at) "
        "VALUES (%s,%s,%s,to_timestamp(%s),to_timestamp(%s)) ON CONFLICT(cache_layer,cache_key) "
        "DO UPDATE SET payload_json=NULL,payload_toon=EXCLUDED.payload_toon,stored_at=EXCLUDED.stored_at,"
        "expires_at=EXCLUDED.expires_at" + conflict
    ).format(_table(api)), (layer, key, dump_document(payload), stored_at, expires_at)).rowcount
    if api == 'news' and layer == 'result' and count:
        identity = payload.get('company_identity') or {}
        quality = (payload.get('search_metadata') or {}).get('quality') or {}
        conn.execute('UPDATE websearchagent.news_cache SET company_search_name=lower(%s),analysis_version=%s '
                     'WHERE cache_layer=%s AND cache_key=%s AND stored_at IS NOT DISTINCT FROM to_timestamp(%s)',
                     (None if scoped_news else identity.get('회사명'), quality.get('analysis_version'), layer, key, stored_at))
    from .payload_projection import project_payload
    if not scoped_news:
        project_payload(conn, api, payload)
    if api == "news" and layer == "result" and not scoped_news:
        try:
            # An absent history migration or failed archive must not discard the
            # otherwise valid 24-hour search cache.
            with conn.transaction():
                from .company_news_history import store
                store(conn, payload)
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("Company news history unavailable (%s)", type(exc).__name__)
    return count


def write(dsn: str, api: str, layer: str, key: str, payload, stored_at, expires_at):
    import psycopg
    with psycopg.connect(dsn, connect_timeout=3) as conn:
        put(conn, api, layer, key, payload, stored_at, expires_at)
