"""Deterministic JSON projection; a repeated API/link changes only last-seen time."""
from __future__ import annotations

import hashlib
import json
import re
from urllib.parse import urlsplit

from .utils import canonicalize_url
from .storage import dump_document,dump_value

LINK_FIELDS = ("article_url", "homepage_url", "profile_url", "url", "link", "canonical_url", "pdf_url")
CONTROL_FIELDS = {"request", "searchParameters", "search_metadata", "metadata", "llm_usage", "usage"}
MAX_COLUMNS = 512
MAX_DEPTH = 8


def linked_records(value, depth=0):
    if depth > 16:
        return
    if isinstance(value, dict):
        for field in LINK_FIELDS:
            link = value.get(field)
            if isinstance(link, str):
                try:
                    parsed = urlsplit(link.strip())
                except ValueError:
                    continue
                if parsed.scheme.lower() in {"http", "https"} and parsed.hostname:
                    yield canonicalize_url(link), value
                    return
        for key, child in value.items():
            if key not in CONTROL_FIELDS:
                yield from linked_records(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            yield from linked_records(child, depth + 1)


def fields(value, path=(), depth=0):
    if isinstance(value, dict) and value and depth < MAX_DEPTH:
        for key in sorted(value):
            yield from fields(value[key], path + (str(key),), depth + 1)
    else:
        yield path, value
        if isinstance(value, list) and depth < MAX_DEPTH and any(isinstance(v, dict) for v in value):
            rows = [dict(fields(v, (), depth + 1)) if isinstance(v, dict) else {} for v in value]
            for child in sorted({key for row in rows for key in row if key}):
                yield path + child, [row.get(child) for row in rows]


def column_name(path):
    identity = json.dumps(path, ensure_ascii=False, separators=(",", ":")).encode()
    suffix = "_" + hashlib.sha256(identity).hexdigest()[:12]
    base = "p__" + "__".join(re.sub(r"[^\w]", "_", part).lower() for part in path)
    return base.encode()[:63-len(suffix)].decode("utf-8", errors="ignore") + suffix


def project_payload(conn, api, payload):
    from psycopg import sql
    from psycopg.types.json import Jsonb
    from .postgres_cache import CACHE_TABLES
    if api not in CACHE_TABLES:
        raise ValueError("unknown cache API")
    table = sql.Identifier("websearchagent", api + "_items")
    known = None
    text_columns = set()
    locked = False
    for link, record in linked_records(payload):
        if not locked:
            # ponytail: one projection writer per API; optimize only if measured.
            # Lock before touching the table to avoid lock-upgrade deadlocks during DDL.
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ("payload-fields:" + api,))
            locked = True
        key = hashlib.sha256(link.encode()).hexdigest()
        update = sql.SQL("UPDATE {} SET updated_at=clock_timestamp() WHERE link_key=%s RETURNING 1").format(table)
        if conn.execute(update, (key,)).fetchone():
            continue
        if known is None:
            text_columns = {row[0] for row in conn.execute(
                "SELECT attname FROM pg_attribute WHERE attrelid=%s::regclass AND atttypid='text'::regtype AND NOT attisdropped",
                ('websearchagent.'+api+'_items',))}
            known = {tuple(path): name for path, name in conn.execute(
                "SELECT field_path,column_name FROM websearchagent.payload_fields WHERE api=%s", (api,))}
        if conn.execute(update, (key,)).fetchone():
            continue
        values, overflow, additions = {}, {}, []
        for path, value in fields(record):
            if not path:
                continue
            name = known.get(path)
            if name is None:
                if len(known) >= MAX_COLUMNS:
                    overflow[json.dumps(path, ensure_ascii=False)] = value
                    continue
                name = column_name(path)
                known[path] = name
                additions.append((path, name))
            values[name] = value
        if additions:
            conn.execute(sql.SQL("ALTER TABLE {} ").format(table) + sql.SQL(", ").join(
                sql.SQL("ADD COLUMN IF NOT EXISTS {} text").format(sql.Identifier(name)) for _, name in additions))
            text_columns.update(name for _,name in additions)
            for path, name in additions:
                conn.execute("INSERT INTO websearchagent.payload_fields(api,field_path,column_name) VALUES (%s,%s,%s) "
                             "ON CONFLICT DO NOTHING", (api, list(path), name))
        columns = ["link_key", "link", "payload_toon", "extra_parameters", *values]
        data = [key, link, dump_document(record),
                dump_value(overflow) if 'extra_parameters' in text_columns else Jsonb(overflow),
                *(dump_value(value) if name in text_columns else Jsonb(value) for name,value in values.items())]
        conn.execute(sql.SQL("INSERT INTO {} ({}) VALUES ({}) ON CONFLICT(link_key) "
                             "DO UPDATE SET updated_at=clock_timestamp()").format(
            table, sql.SQL(",").join(map(sql.Identifier, columns)), sql.SQL(",").join(sql.Placeholder() for _ in data)), data)
