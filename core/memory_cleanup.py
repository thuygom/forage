"""Periodic cycle collection and release of free glibc heap pages."""
from __future__ import annotations

import ctypes
import gc
import logging
import os
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)
METRIC_HELP = {
    "runs_total": "Completed periodic memory cleanup runs.",
    "errors_total": "Failed periodic memory cleanup runs.",
    "collected_objects_total": "Unreachable objects reported by completed full GC runs.",
    "malloc_trim_supported": "Whether the process allocator exposes malloc_trim.",
    "last_run_timestamp_seconds": "Unix timestamp of the last completed memory cleanup.",
    "last_duration_seconds": "Duration of the last completed memory cleanup in seconds.",
    "last_rss_before_bytes": "Process RSS before the last cleanup; concurrent work may affect it.",
    "last_rss_after_bytes": "Process RSS after the last cleanup; concurrent work may affect it.",
}


def rss_bytes() -> int:
    try:
        return int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        return 0


class MemoryCleanup:
    def __init__(self, interval_seconds: float = 60) -> None:
        self.interval_seconds = interval_seconds
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._collect_lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name="memory-cleanup", daemon=True)
        try:
            self._trim = ctypes.CDLL(None).malloc_trim
            self._trim.argtypes = [ctypes.c_size_t]
            self._trim.restype = ctypes.c_int
        except (AttributeError, OSError):
            self._trim = None
        self._stats = {
            "runs_total": 0,
            "errors_total": 0,
            "collected_objects_total": 0,
            "malloc_trim_supported": int(self._trim is not None),
            "last_run_timestamp_seconds": 0,
            "last_duration_seconds": 0,
            "last_rss_before_bytes": 0,
            "last_rss_after_bytes": 0,
        }

    def collect(self) -> bool:
        if not self._collect_lock.acquire(blocking=False):
            return False
        try:
            self._collect()
            return True
        finally:
            self._collect_lock.release()

    def _collect(self) -> None:
        started = time.monotonic()
        before = rss_bytes()
        collected = gc.collect()
        if self._trim is not None:
            self._trim(0)
        after = rss_bytes()
        duration = time.monotonic() - started
        timestamp = time.time()
        with self._lock:
            self._stats.update(
                runs_total=self._stats["runs_total"] + 1,
                collected_objects_total=self._stats["collected_objects_total"] + collected,
                last_run_timestamp_seconds=timestamp,
                last_duration_seconds=duration,
                last_rss_before_bytes=before,
                last_rss_after_bytes=after,
            )

    def _run(self) -> None:
        while not self._stop.wait(self.interval_seconds):
            try:
                self.collect()
            except Exception:
                with self._lock:
                    self._stats["errors_total"] += 1
                log.exception("Periodic memory cleanup failed")

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def render_metrics(self) -> str:
        with self._lock:
            stats = dict(self._stats)
        lines = []
        for key, value in stats.items():
            name = f"web_search_agent_memory_cleanup_{key}"
            kind = "counter" if key.endswith("_total") else "gauge"
            lines.extend((f"# HELP {name} {METRIC_HELP[key]}", f"# TYPE {name} {kind}", f"{name} {value}"))
        return "\n".join(lines) + "\n"


def configured_cleanup_interval() -> int:
    try:
        return max(10, int(os.getenv("WEB_SEARCH_MEMORY_CLEANUP_INTERVAL_SECONDS", "60")))
    except ValueError:
        return 60
