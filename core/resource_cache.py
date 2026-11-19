"""Successful public resource reuse with bounded, per-request single flight.

Only normalized results are stored. Errors/empty results are never cached, and
credentials are not part of the stored key or payload.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Callable, TypeVar

from .usage import record_api_usage, usage_dir
from . import postgres_cache

logger = logging.getLogger(__name__)

T = TypeVar("T")
_FLIGHTS: dict[str, tuple[threading.RLock, int]] = {}
_FLIGHT_LOCK = threading.Lock()
_DB_LOCK = threading.Lock()


@contextmanager
def _single_flight(key: str):
    with _FLIGHT_LOCK:
        lock, users = _FLIGHTS.get(key, (threading.RLock(), 0))
        _FLIGHTS[key] = lock, users + 1
    try:
        with lock:
            yield
    finally:
        with _FLIGHT_LOCK:
            _, users = _FLIGHTS[key]
            if users == 1:
                del _FLIGHTS[key]
            else:
                _FLIGHTS[key] = lock, users - 1


def cache_path() -> Path:
    return Path(os.getenv("WEB_SEARCH_RESOURCE_CACHE_PATH", str(usage_dir().parent / "cache" / "resources.sqlite3")))


@contextmanager
def _connect():
    path = cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=3)
    try:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS resources (key TEXT PRIMARY KEY, expires REAL NOT NULL, payload TEXT NOT NULL)")
            path.chmod(0o600)
            yield db
    finally:
        db.close()


def cached_resource(
    namespace: str,
    request: dict,
    compute: Callable[[], T],
    *,
    ttl_seconds: float,
    encode: Callable[[T], object],
    decode: Callable[[object], T],
    cacheable: Callable[[T], bool],
) -> tuple[T, bool]:
    if os.getenv("WEB_SEARCH_RESOURCE_CACHE_DISABLED", "").lower() in {"1", "true"}:
        return compute(), False
    key = hashlib.sha256(json.dumps([namespace, request], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    with _single_flight(key):
        try:
            if dsn := postgres_cache.database_url():
                entry = postgres_cache.read(dsn, postgres_cache.category(resource=True), "resource", key)
                row = (entry[0],) if entry and entry[2] is not None and entry[2] > time.time() else None
                is_postgres = True
            else:
                with _DB_LOCK, _connect() as db:
                    row = db.execute("SELECT payload FROM resources WHERE key=? AND expires>?", (key, time.time())).fetchone()
                is_postgres = False
            if row:
                result = decode(row[0] if is_postgres else json.loads(row[0]))
                if cacheable(result):
                    record_api_usage("resource_cache", "read", ok=True, metadata={"namespace": namespace, "billable_calls": 0})
                    return result, True
        except Exception as exc:
            logger.warning("Resource cache read unavailable (%s)", type(exc).__name__)
        result = compute()
        if cacheable(result):
            try:
                payload = json.dumps(encode(result), ensure_ascii=False)
                if len(payload.encode()) <= 2_000_000:
                    now = time.time()
                    if dsn := postgres_cache.database_url():
                        postgres_cache.write(dsn, postgres_cache.category(resource=True), "resource", key,
                                             json.loads(payload), now, now + ttl_seconds)
                    else:
                        with _DB_LOCK, _connect() as db:
                            db.execute("INSERT OR REPLACE INTO resources VALUES (?, ?, ?)", (key, now + ttl_seconds, payload))
            except Exception as exc:
                logger.warning("Resource cache write unavailable (%s)", type(exc).__name__)
        return result, False
