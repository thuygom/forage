"""Company publisher pool for news, fused with Naver and Serper by RRF.

- Feeds: every catalog feed (``core/data/publisher_feeds.json``) is polled in the
  background on its own rotation, 30 min to 6 h, with conditional GET. The store
  keeps link, title, publish time and a 300-character snippet for 14 days.
- Site search: the reviewed ``SEARCH_ADAPTERS`` run at request time and are
  cached for 6 h per publisher and company.
- Every request checks robots.txt (refreshed daily; server errors fail closed)
  and the crawl-rest breaker. Usage grades narrow with
  ``WEB_SEARCH_PUBLISHER_GRADES``.

``company_pool_records`` returns one list, publishers interleaved, in the same
record shape as the search connectors. It is one RRF ranking among the
provider/query rankings, so hundreds of publishers cannot outvote Naver or
Serper. The pool only proposes candidates; the usual filters and Decisions
review still decide what is returned.
"""
from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import random
import re
import sqlite3
import threading
import time
from typing import Callable, Iterable, Mapping
from urllib.parse import urlsplit

import httpx

from .crawl_health import BLOCK_STATUS, CRAWL_HEALTH, CrawlRestingError
from .credentials import PROJECT_ROOT
from .politeness import DEFAULT_USER_AGENT, retry_after_seconds
from .publisher_company_pool import SEARCH_ADAPTERS, SearchAdapter, company_pool, parse_search_page, pool_ranked_list, search_url
from .publisher_feeds import GRADES, MAX_FEED_BYTES, SOURCES, extract_feed, registrable_domain
from .schema import EvidenceRecord
from .utils import canonicalize_url

log = logging.getLogger(__name__)

MIN_INTERVAL_SECONDS = 1800.0
MAX_INTERVAL_SECONDS = 21600.0
SITE_SEARCH_TTL_SECONDS = 6 * 3600.0
SITE_SEARCH_TIMEOUT_SECONDS = 2.5
STORE_SNIPPET_CHARS = 300
POOL_LIST_LIMIT = 60
FEED_MATCH_LIMIT = 400
PUBLISHER_LIMIT = 10
SOURCE_NAME = "publisher_pool"
_AGENT_TOKEN = DEFAULT_USER_AGENT.split("/", 1)[0].strip().lower() or "*"


def enabled() -> bool:
    """On in the service image (Dockerfile); off by default so tests and scripts stay offline."""
    return os.getenv("WEB_SEARCH_PUBLISHER_POOL", "0").strip().lower() in {"1", "true", "yes", "on"}


def allowed_grades() -> tuple[str, ...]:
    raw = os.getenv("WEB_SEARCH_PUBLISHER_GRADES", ",".join(GRADES))
    grades = tuple(g for g in (part.strip().upper() for part in raw.split(",")) if g in GRADES)
    return grades or GRADES


def retention_days() -> float:
    try:
        value = float(os.getenv("WEB_SEARCH_PUBLISHER_FEED_RETENTION_DAYS", "14"))
    except ValueError:
        return 14.0
    return value if value > 0 else 14.0


def store_path() -> Path:
    return Path(os.getenv("WEB_SEARCH_PUBLISHER_POOL_DB", str(PROJECT_ROOT / ".run" / "cache" / "publisher_pool.sqlite3")))


_GRADE_BY_DOMAIN = {source.domain: source.grade for source in SOURCES.values()}


def adapter_domain(adapter: SearchAdapter) -> str:
    return registrable_domain(urlsplit(adapter.url_template.replace("{q}", "x")).hostname)


def adapter_grade(adapter: SearchAdapter) -> str:
    return _GRADE_BY_DOMAIN.get(adapter_domain(adapter), "A")


# --- robots.txt -------------------------------------------------------------

def parse_robots(text: str, agent: str = _AGENT_TOKEN) -> list[tuple[bool, re.Pattern[str], int]]:
    """Rules of the group for ``agent`` (else ``*``), with ``*`` and ``$`` wildcards."""
    groups: list[tuple[list[str], list[tuple[bool, str]]]] = []
    agents: list[str] = []
    rules: list[tuple[bool, str]] = []
    reading_agents = False
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        field, value = (part.strip() for part in line.split(":", 1))
        field = field.lower()
        if field == "user-agent":
            if not reading_agents and (agents or rules):
                groups.append((agents, rules))
                agents, rules = [], []
            agents.append(value.lower())
            reading_agents = True
        elif field in ("allow", "disallow"):
            reading_agents = False
            if value:
                rules.append((field == "allow", value))
    if agents or rules:
        groups.append((agents, rules))
    chosen = [r for names, r in groups if any(name != "*" and name in agent for name in names)]
    if not chosen:
        chosen = [r for names, r in groups if "*" in names]
    compiled = []
    for allow, pattern in (rule for group in chosen for rule in group):
        anchored = pattern.endswith("$")
        body = re.escape(pattern[:-1] if anchored else pattern).replace(r"\*", ".*")
        compiled.append((allow, re.compile(body + ("$" if anchored else "")), len(pattern)))
    return compiled


def robots_allows(rules: list[tuple[bool, re.Pattern[str], int]], url: str) -> bool:
    parts = urlsplit(url)
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    best: tuple[int, bool] | None = None
    for allow, pattern, length in rules:
        if pattern.match(path) and (best is None or length > best[0] or (length == best[0] and allow)):
            best = (length, allow)
    return True if best is None else best[1]


class RobotsCache:
    """Per-host robots rules for a day; 4xx means no rules, 5xx or no answer means wait."""

    def __init__(self, *, ttl: float = 86400.0, retry: float = 3600.0, clock: Callable[[], float] = time.time,
                 fetch: Callable[[str, float], tuple[int, str]] | None = None) -> None:
        self.ttl, self.retry, self._clock = ttl, retry, clock
        self._fetch = fetch or self._http_fetch
        self._cache: dict[str, tuple[float, list | None]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _http_fetch(robots_url: str, timeout: float) -> tuple[int, str]:
        response = httpx.get(robots_url, headers={"User-Agent": DEFAULT_USER_AGENT}, timeout=timeout, follow_redirects=True)
        return response.status_code, response.text[:500_000]

    def allowed(self, url: str, *, timeout: float = 8.0) -> bool:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        origin = f"{parts.scheme}://{parts.netloc}"
        now = self._clock()
        with self._lock:
            cached = self._cache.get(origin)
        if cached is None or cached[0] <= now:
            try:
                status, text = self._fetch(origin + "/robots.txt", max(0.5, timeout))
                rules = [] if 400 <= status < 500 else (parse_robots(text) if status < 400 else None)
            except (httpx.HTTPError, OSError, ValueError):
                rules = None
            cached = (now + (self.ttl if rules is not None else self.retry), rules)
            with self._lock:
                self._cache[origin] = cached
        return cached[1] is not None and robots_allows(cached[1], url)


# --- store ------------------------------------------------------------------

_SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS items (
    key TEXT PRIMARY KEY, url TEXT NOT NULL, domain TEXT NOT NULL, publisher TEXT NOT NULL, feed TEXT NOT NULL,
    grade TEXT NOT NULL, title TEXT NOT NULL, snippet TEXT NOT NULL, published_at TEXT NOT NULL,
    published_ts REAL NOT NULL, seen_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS items_published ON items(published_ts);
CREATE TABLE IF NOT EXISTS feeds (
    key TEXT PRIMARY KEY, etag TEXT, last_modified TEXT, next_poll REAL NOT NULL, interval REAL NOT NULL,
    status TEXT, ok_at REAL, errors INTEGER NOT NULL DEFAULT 0, new_items INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS site_search (
    adapter TEXT NOT NULL, query TEXT NOT NULL, fetched_at REAL NOT NULL, rows_json TEXT NOT NULL,
    PRIMARY KEY (adapter, query));
"""


def _like(term: str) -> str:
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


class PublisherPoolStore:
    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path else store_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    def upsert_items(self, feed_key: str, rows: Iterable[Mapping[str, object]], *, now: float) -> int:
        source = SOURCES[feed_key]
        values = []
        for row in rows:
            try:
                published = datetime.fromisoformat(str(row["published_at"]))
            except (KeyError, ValueError):
                continue
            key = canonicalize_url(str(row.get("url") or ""))
            if key and published.tzinfo:
                values.append((key, str(row["url"]), source.domain, source.name, feed_key, source.grade,
                               str(row.get("title") or "")[:300], str(row.get("snippet") or "")[:STORE_SNIPPET_CHARS],
                               published.isoformat(), published.timestamp(), now))
        if not values:
            return 0
        with self._connect() as conn:
            before = conn.total_changes
            conn.executemany("INSERT OR IGNORE INTO items VALUES (?,?,?,?,?,?,?,?,?,?,?)", values)
            return conn.total_changes - before

    def match(self, terms: Iterable[str], *, since: datetime, grades: Iterable[str] = GRADES,
              limit: int = FEED_MATCH_LIMIT) -> list[dict]:
        terms = [t.strip() for t in terms if isinstance(t, str) and len(t.strip()) >= 2]
        grades = list(grades)
        if not terms or not grades:
            return []
        clauses = " OR ".join("title LIKE ? ESCAPE '\\' OR snippet LIKE ? ESCAPE '\\'" for _ in terms)
        params: list[object] = [since.timestamp(), *grades]
        for term in terms:
            params += [_like(term), _like(term)]
        sql = (f"SELECT url, domain, publisher, grade, title, snippet, published_at FROM items "
               f"WHERE published_ts >= ? AND grade IN ({','.join('?' for _ in grades)}) AND ({clauses}) "
               f"ORDER BY published_ts DESC LIMIT ?")
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(sql, [*params, limit])]

    def forget_articles(self, patterns: Iterable[str]) -> int:
        """Drop stored feed items and cached site-search rows whose URL matches a SQL LIKE pattern."""
        patterns = list(patterns)
        removed = 0
        with self._connect() as conn:
            for pattern in patterns:
                removed += conn.execute("DELETE FROM items WHERE url LIKE ?", (pattern,)).rowcount
                removed += conn.execute("DELETE FROM site_search WHERE rows_json LIKE ?", ("%" + pattern.strip("%") + "%",)).rowcount
        return removed

    def prune(self, *, now: float, days: float) -> int:
        with self._connect() as conn:
            return conn.execute("DELETE FROM items WHERE published_ts < ?", (now - days * 86400,)).rowcount

    def feed_states(self) -> dict[str, dict]:
        with self._connect() as conn:
            return {row["key"]: dict(row) for row in conn.execute("SELECT * FROM feeds")}

    def save_feed_state(self, key: str, **state: object) -> None:
        columns = ["key", *state]
        with self._connect() as conn:
            conn.execute(f"INSERT INTO feeds ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)}) "
                         f"ON CONFLICT(key) DO UPDATE SET {','.join(f'{c}=excluded.{c}' for c in state)}",
                         [key, *state.values()])

    def cached_search(self, adapter: str, query: str, *, now: float, ttl: float = SITE_SEARCH_TTL_SECONDS) -> list[dict] | None:
        import json
        with self._connect() as conn:
            row = conn.execute("SELECT fetched_at, rows_json FROM site_search WHERE adapter=? AND query=?", (adapter, query)).fetchone()
        if row is None or now - row["fetched_at"] > ttl:
            return None
        return json.loads(row["rows_json"])

    def save_search(self, adapter: str, query: str, rows: list[dict], *, now: float) -> None:
        import json
        with self._connect() as conn:
            conn.execute("INSERT OR REPLACE INTO site_search VALUES (?,?,?,?)",
                         (adapter, query, now, json.dumps(rows, ensure_ascii=False)))
            conn.execute("DELETE FROM site_search WHERE fetched_at < ?", (now - 7 * 86400,))

    def stats(self) -> dict[str, int]:
        with self._connect() as conn:
            items = conn.execute("SELECT count(*) FROM items").fetchone()[0]
            feeds = conn.execute("SELECT count(*), sum(errors > 0) FROM feeds").fetchone()
        return {"items": int(items), "feeds_polled": int(feeds[0] or 0), "feeds_failing": int(feeds[1] or 0)}


# --- fetching ---------------------------------------------------------------

def _get(client: httpx.Client, url: str, *, timeout: float, headers: Mapping[str, str] | None = None,
         limit: int = MAX_FEED_BYTES) -> tuple[httpx.Response, bytes]:
    with client.stream("GET", url, timeout=timeout, headers={"User-Agent": DEFAULT_USER_AGENT, **(headers or {})}) as response:
        body = bytearray()
        for chunk in response.iter_bytes():
            body += chunk
            if len(body) > limit:
                raise ValueError("response too large")
        return response, bytes(body)


def feed_interval(rows: list[dict], *, previous: float | None, new_items: int) -> float:
    """A third of the feed's visible time window, slower when nothing new arrived."""
    stamps = []
    for row in rows:
        try:
            stamps.append(datetime.fromisoformat(str(row["published_at"])).timestamp())
        except (KeyError, ValueError):
            continue
    window = (max(stamps) - min(stamps)) if len(stamps) >= 2 else MAX_INTERVAL_SECONDS * 3
    interval = min(MAX_INTERVAL_SECONDS, max(MIN_INTERVAL_SECONDS, window / 3))
    if new_items == 0 and previous:
        interval = max(interval, min(MAX_INTERVAL_SECONDS, previous * 1.5))
    return interval


class FeedPoller:
    def __init__(self, store: PublisherPoolStore, *, robots: RobotsCache | None = None,
                 client: httpx.Client | None = None, clock: Callable[[], float] = time.time,
                 workers: int = 4, tick: float = 30.0, batch: int = 16) -> None:
        self.store, self.robots = store, robots or RobotsCache()
        self.client = client or httpx.Client(follow_redirects=True)
        self._clock, self.workers, self.tick, self.batch = clock, workers, tick, batch
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_prune = 0.0

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="publisher-feed-poller", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_due()
            except Exception:  # keep polling; one bad cycle must not stop the pool
                log.exception("publisher feed poll cycle failed")
            self._stop.wait(self.tick)

    def due(self) -> list[str]:
        now = self._clock()
        states = self.store.feed_states()
        grades = set(allowed_grades())
        due = []
        for key, source in SOURCES.items():
            if source.grade not in grades:
                continue
            state = states.get(key)
            if state is None:
                # First sight: spread the initial fetches over ten minutes.
                self.store.save_feed_state(key, next_poll=now + random.uniform(0, 600), interval=MIN_INTERVAL_SECONDS)
            elif state["next_poll"] <= now:
                due.append(key)
        due.sort(key=lambda key: states[key]["next_poll"])
        return due

    def run_due(self) -> int:
        from .resource_control import RESOURCE_CONTROL
        if RESOURCE_CONTROL.mode != "normal":
            return 0
        due = self.due()[: self.batch]
        if due:
            with ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="publisher-feed") as pool:
                list(pool.map(self.poll, due))
        now = self._clock()
        if now - self._last_prune > 3600:
            self.store.prune(now=now, days=retention_days())
            self._last_prune = now
        return len(due)

    def _later(self, key: str, state: Mapping[str, object] | None, seconds: float, status: str, *, error: bool | None) -> str:
        """Reschedule; ``error`` True counts a failure, False clears the count, None keeps it."""
        errors = int((state or {}).get("errors") or 0)
        errors = errors + 1 if error else (errors if error is None else 0)
        self.store.save_feed_state(key, next_poll=self._clock() + seconds * random.uniform(0.9, 1.1),
                                   interval=float((state or {}).get("interval") or MIN_INTERVAL_SECONDS),
                                   status=status, errors=errors)
        return status

    def poll(self, key: str) -> str:
        source = SOURCES[key]
        state = self.store.feed_states().get(key)
        previous = float((state or {}).get("interval") or MIN_INTERVAL_SECONDS)
        backoff = min(MAX_INTERVAL_SECONDS, previous * 2)
        try:
            CRAWL_HEALTH.check(source.url, "direct")
        except CrawlRestingError as exc:
            return self._later(key, state, max(exc.seconds, 60.0), "resting", error=None)
        if not self.robots.allowed(source.url):
            return self._later(key, state, MAX_INTERVAL_SECONDS, "robots_disallowed", error=True)
        headers = {}
        if state and state.get("etag"):
            headers["If-None-Match"] = str(state["etag"])
        if state and state.get("last_modified"):
            headers["If-Modified-Since"] = str(state["last_modified"])
        try:
            response, body = _get(self.client, source.url, timeout=15.0, headers=headers)
        except (httpx.HTTPError, OSError) as exc:
            CRAWL_HEALTH.record(source.url, failed=True)
            return self._later(key, state, backoff, f"error:{type(exc).__name__}", error=True)
        except ValueError:
            return self._later(key, state, MAX_INTERVAL_SECONDS, "too_large", error=True)
        if response.status_code == 304:
            CRAWL_HEALTH.record(source.url)
            return self._later(key, state, min(MAX_INTERVAL_SECONDS, previous * 1.5), "not_modified", error=False)
        if response.status_code in BLOCK_STATUS:
            CRAWL_HEALTH.record(source.url, status_code=response.status_code,
                                retry_after=retry_after_seconds(response.headers.get("retry-after")))
            return self._later(key, state, backoff, f"http_{response.status_code}", error=True)
        if response.status_code >= 400:
            return self._later(key, state, backoff, f"http_{response.status_code}", error=True)
        try:
            rows = extract_feed(key, body)
        except ValueError:
            return self._later(key, state, backoff, "invalid_feed", error=True)
        CRAWL_HEALTH.record(source.url)
        now = self._clock()
        new_items = self.store.upsert_items(key, rows, now=now)
        interval = feed_interval(rows, previous=previous, new_items=new_items)
        self.store.save_feed_state(key, etag=response.headers.get("etag"), last_modified=response.headers.get("last-modified"),
                                   next_poll=now + interval * random.uniform(0.9, 1.1), interval=interval,
                                   status="ok", ok_at=now, errors=0, new_items=new_items)
        return "ok"


# --- site search and the pool -------------------------------------------------

def site_search(key: str, query: str, *, store: PublisherPoolStore, robots: RobotsCache, client: httpx.Client,
                deadline: float, clock: Callable[[], float] = time.time) -> list[dict]:
    adapter = SEARCH_ADAPTERS[key]
    cached = store.cached_search(key, query, now=clock())
    if cached is not None:
        return cached
    url = search_url(adapter, query)
    try:
        CRAWL_HEALTH.check(url, "direct")
    except CrawlRestingError:
        return []
    if not robots.allowed(url, timeout=min(3.0, max(0.5, deadline - time.monotonic()))):
        return []
    remaining = deadline - time.monotonic()
    if remaining < 0.5:
        return []
    try:
        response, body = _get(client, url, timeout=min(SITE_SEARCH_TIMEOUT_SECONDS, remaining), limit=3_000_000)
    except (httpx.HTTPError, OSError, ValueError) as exc:
        if not isinstance(exc, ValueError):
            CRAWL_HEALTH.record(url, failed=True)
        return []
    if response.status_code in BLOCK_STATUS:
        CRAWL_HEALTH.record(url, status_code=response.status_code,
                            retry_after=retry_after_seconds(response.headers.get("retry-after")))
        return []
    if response.status_code >= 400:
        return []
    CRAWL_HEALTH.record(url)
    try:
        rows = parse_search_page(adapter, body, str(response.url))
    except ValueError:  # e.g. a JSON endpoint answering with an HTML page
        rows = []
    for rank, row in enumerate(rows, 1):
        row.update(method="site_search", search_rank=rank)
    store.save_search(key, query, rows, now=clock())
    return rows


_DEFAULT: dict[str, object] = {}
_DEFAULT_LOCK = threading.Lock()


def _defaults() -> tuple[PublisherPoolStore, RobotsCache, httpx.Client]:
    with _DEFAULT_LOCK:
        if "store" not in _DEFAULT:
            _DEFAULT.update(store=PublisherPoolStore(), robots=RobotsCache(), client=httpx.Client(follow_redirects=True))
        return _DEFAULT["store"], _DEFAULT["robots"], _DEFAULT["client"]  # type: ignore[return-value]


def start_feed_poller() -> FeedPoller | None:
    """Start the background feed poller once per process when the pool is on."""
    if not enabled():
        return None
    try:
        store, robots, client = _defaults()
    except (OSError, sqlite3.Error):
        log.warning("publisher pool store unavailable; feed polling is off", exc_info=True)
        return None
    with _DEFAULT_LOCK:
        poller = _DEFAULT.get("poller")
        if poller is None:
            poller = FeedPoller(store, robots=robots, client=client)
            _DEFAULT["poller"] = poller
            poller.start()
    return poller  # type: ignore[return-value]


def _record(row: Mapping[str, object], query: str) -> dict:
    method = str(row.get("method") or "rss")
    return EvidenceRecord.build(
        source=SOURCE_NAME,
        source_type="publisher_site_search" if method == "site_search" else "publisher_feed",
        title=str(row.get("title") or ""),
        url=str(row.get("url") or ""),
        snippet=str(row.get("snippet") or ""),
        raw_payload_json={"publisher": row.get("source"), "method": method, "grade": row.get("grade"),
                          "search_rank": row.get("search_rank")},
        published_at=str(row["published_at"]) if row.get("published_at") else None,
        query=query,
        query_intent="noteapp_complete:news",
        confidence=0.35,
        confidence_reason="Publisher RSS or site-search metadata; verify against the article before final use",
    ).to_dict()


def company_pool_records(terms: list[str], query: str, *, now: datetime | None = None, deadline: float | None = None,
                         store: PublisherPoolStore | None = None, robots: RobotsCache | None = None,
                         client: httpx.Client | None = None) -> list[dict]:
    """One interleaved candidate list for a company from site search and stored feed items."""
    terms = [t for t in terms if isinstance(t, str) and t.strip()]
    if not enabled() or not terms or not query.strip():
        return []
    if store is None or robots is None or client is None:
        try:
            default_store, default_robots, default_client = _defaults()
        except (OSError, sqlite3.Error):
            log.warning("publisher pool store unavailable", exc_info=True)
            return []
        store, robots, client = store or default_store, robots or default_robots, client or default_client
    now = now or datetime.now(timezone.utc)
    deadline = deadline if deadline is not None else time.monotonic() + 5.0
    grades = set(allowed_grades())
    per_publisher: dict[str, list[dict]] = defaultdict(list)
    adapters = [key for key, adapter in SEARCH_ADAPTERS.items() if adapter_grade(adapter) in grades]
    executor = ThreadPoolExecutor(max_workers=max(1, len(adapters)), thread_name_prefix="publisher-search")
    try:
        futures = {executor.submit(site_search, key, query, store=store, robots=robots, client=client, deadline=deadline): key
                   for key in adapters}
        done, _ = wait(futures, timeout=max(0.0, deadline - time.monotonic()))
        for future in done:
            try:
                rows = future.result()
            except Exception:
                continue
            adapter = SEARCH_ADAPTERS[futures[future]]
            grade = adapter_grade(adapter)
            per_publisher[adapter_domain(adapter)].extend({**row, "grade": grade} for row in rows)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
    since = now - timedelta(days=retention_days())
    try:
        feed_rows = store.match(terms, since=since, grades=grades)
    except sqlite3.Error:
        log.warning("publisher feed store query failed", exc_info=True)
        feed_rows = []
    for row in feed_rows:
        per_publisher[row["domain"]].append({"title": row["title"], "url": row["url"], "snippet": row["snippet"],
                                             "published_at": row["published_at"], "source": row["publisher"],
                                             "grade": row["grade"], "method": "rss"})
    pool = company_pool(terms, per_publisher, now=now, limit_per_publisher=PUBLISHER_LIMIT)
    return [_record(row, query) for row in pool_ranked_list(pool)[:POOL_LIST_LIMIT]]


def status() -> dict[str, object]:
    if not enabled() or "store" not in _DEFAULT:
        return {"enabled": enabled()}
    store = _DEFAULT["store"]
    return {"enabled": True, "grades": list(allowed_grades()), **store.stats()}  # type: ignore[union-attr]
