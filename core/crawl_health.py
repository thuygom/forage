"""Crawl-block breaker: rest a host, or all direct crawling, once sites start refusing us.

Two channels are tracked separately. ``direct`` is our own IP (static, browser,
stealth). ``firecrawl`` is the provider's IP pool, so a host resting on the
direct channel can still be fetched through Firecrawl for robots-allowed pages.

- Bot challenge or HTTP 403/429/503 twice in a row on a host: the host rests
  10 min, 20 min, 40 min ... up to 6 h; Retry-After is honoured.
- Network failures (timeout, connect, DNS, TLS) five times in a row: the host
  rests 2 min, doubling. Page errors such as 404 say nothing about the host and
  are not counted.
- Three or more hosts put to rest for blocking the direct channel within 10 min
  means our IP is flagged: all direct crawling rests for 15 min.
- A clean response resets the counters and lowers the strike count by one.

Thresholds were replayed against 170k production crawl events (2026-07-30 to
2026-11-09) so that the breaker rarely refuses a request that would have worked.
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urlsplit

from .connectors.base import SearchAgentError

BLOCK_STATUS = frozenset({403, 429, 503})
CHANNELS = ("direct", "firecrawl")


def _setting(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


class CrawlRestingError(SearchAgentError):
    """Raised before a request when its host or channel is resting."""

    def __init__(self, host: str, channel: str, seconds: float, reason: str) -> None:
        super().__init__(f"crawl resting: {host} via {channel} for {int(seconds)}s ({reason})")
        self.host, self.channel, self.seconds, self.reason = host, channel, seconds, reason


@dataclass
class _HostState:
    blocks: int = 0
    failures: int = 0
    strikes: int = 0
    rest_until: float = 0.0
    reason: str = ""


def crawl_channel(crawler_name: str) -> str:
    return "firecrawl" if crawler_name == "firecrawl" else "direct"


def host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


class CrawlHealth:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self.base_rest = _setting("WEB_SEARCH_CRAWL_REST_SECONDS", 600.0)
        self.max_rest = _setting("WEB_SEARCH_CRAWL_MAX_REST_SECONDS", 21600.0)
        self.block_threshold = int(_setting("WEB_SEARCH_CRAWL_BLOCK_THRESHOLD", 2))
        self.failure_threshold = int(_setting("WEB_SEARCH_CRAWL_FAILURE_THRESHOLD", 5))
        self.failure_rest = _setting("WEB_SEARCH_CRAWL_FAILURE_REST_SECONDS", 120.0)
        self.global_hosts = int(_setting("WEB_SEARCH_CRAWL_GLOBAL_HOSTS", 3))
        self.global_window = _setting("WEB_SEARCH_CRAWL_GLOBAL_WINDOW_SECONDS", 600.0)
        self.global_rest = _setting("WEB_SEARCH_CRAWL_GLOBAL_REST_SECONDS", 900.0)
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._hosts: dict[tuple[str, str], _HostState] = {}
            self._recent_rests: dict[str, float] = {}
            self._global_until = 0.0
            self.blocks_total = 0
            self.rests_total = 0
            self.global_rests_total = 0

    def check(self, url: str, channel: str = "direct") -> None:
        host = host_of(url)
        with self._lock:
            now = self._clock()
            if channel == "direct" and self._global_until > now:
                raise CrawlRestingError(host, channel, self._global_until - now, "many hosts blocking direct crawls")
            state = self._hosts.get((host, channel))
            if state and state.rest_until > now:
                raise CrawlRestingError(host, channel, state.rest_until - now, state.reason)

    def record(self, url: str, channel: str = "direct", *, status_code: int | None = None, blocked: bool = False,
               failed: bool = False, retry_after: float | None = None) -> None:
        host = host_of(url)
        if not host:
            return
        with self._lock:
            now = self._clock()
            state = self._hosts.setdefault((host, channel), _HostState())
            if blocked or status_code in BLOCK_STATUS:
                self.blocks_total += 1
                state.blocks += 1
                state.failures = 0
                if state.blocks >= self.block_threshold:
                    reason = f"blocked {state.blocks}x (HTTP {status_code})" if status_code else f"bot challenge {state.blocks}x"
                    self._rest(state, now, reason, self.base_rest, retry_after)
                    if channel == "direct":
                        self._recent_rests[host] = now
                        self._recent_rests = {h: t for h, t in self._recent_rests.items() if now - t <= self.global_window}
                        if len(self._recent_rests) >= self.global_hosts and self._global_until <= now:
                            self._global_until = now + self.global_rest
                            self.global_rests_total += 1
            elif failed:
                state.failures += 1
                if state.failures >= self.failure_threshold:
                    self._rest(state, now, f"failed {state.failures}x", self.failure_rest, retry_after)
            else:
                state.blocks = state.failures = 0
                state.strikes = max(0, state.strikes - 1)

    def _rest(self, state: _HostState, now: float, reason: str, base: float, retry_after: float | None) -> None:
        state.strikes += 1
        seconds = min(self.max_rest, base * 2 ** (state.strikes - 1))
        if retry_after:
            seconds = max(seconds, min(retry_after, self.max_rest))
        state.rest_until = max(state.rest_until, now + seconds)
        state.reason = reason
        state.blocks = state.failures = 0
        self.rests_total += 1

    def status(self) -> dict[str, object]:
        with self._lock:
            now = self._clock()
            resting = [{"host": host, "channel": channel, "seconds_left": round(s.rest_until - now), "reason": s.reason, "strikes": s.strikes}
                       for (host, channel), s in sorted(self._hosts.items()) if s.rest_until > now]
            return {"direct_paused_seconds": round(max(0.0, self._global_until - now)), "resting_hosts": resting,
                    "blocks_total": self.blocks_total, "rests_total": self.rests_total,
                    "global_rests_total": self.global_rests_total}


CRAWL_HEALTH = CrawlHealth()
