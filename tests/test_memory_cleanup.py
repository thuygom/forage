from __future__ import annotations

import gc
import os
import threading
import unittest
import weakref
from unittest.mock import Mock, call, patch

from core.memory_cleanup import MemoryCleanup, configured_cleanup_interval


class MemoryCleanupTest(unittest.TestCase):
    def test_stats_are_published_together_and_every_metric_has_help_and_type(self):
        cleanup = MemoryCleanup()
        cleanup._trim = Mock()
        with patch("core.memory_cleanup.gc.collect", side_effect=[3, 5]), \
             patch("core.memory_cleanup.rss_bytes", side_effect=[8192, 4096, 12288, 6144]), \
             patch("core.memory_cleanup.time.monotonic", side_effect=[1, 1.25, 2, 2.5]), \
             patch("core.memory_cleanup.time.time", side_effect=[100, 101]):
            cleanup.collect()
            cleanup.collect()
        cleanup._trim.assert_has_calls([call(0), call(0)])
        metrics = cleanup.render_metrics()
        values = {line.split()[0]: float(line.split()[1]) for line in metrics.splitlines() if not line.startswith("#")}
        expected = {"runs_total": 2, "errors_total": 0, "collected_objects_total": 8,
                    "malloc_trim_supported": 1, "last_run_timestamp_seconds": 101,
                    "last_duration_seconds": 0.5, "last_rss_before_bytes": 12288,
                    "last_rss_after_bytes": 6144}
        self.assertEqual(values, {f"web_search_agent_memory_cleanup_{key}": value for key, value in expected.items()})
        for name in values:
            kind = "counter" if name.endswith("_total") else "gauge"
            self.assertIn(f"# TYPE {name} {kind}\n", metrics)
            self.assertTrue(any(line.startswith(f"# HELP {name} ") and len(line.split()) > 3 for line in metrics.splitlines()))

    def test_metrics_can_be_read_while_gc_or_trim_is_running(self):
        for phase in ("gc", "trim"):
            with self.subTest(phase=phase):
                cleanup = MemoryCleanup()
                entered, release, rendered = threading.Event(), threading.Event(), threading.Event()
                def pause(*args):
                    entered.set()
                    release.wait(timeout=3)
                    return 0
                cleanup._trim = pause if phase == "trim" else Mock()
                with patch("core.memory_cleanup.gc.collect", side_effect=pause if phase == "gc" else lambda: 0):
                    worker = threading.Thread(target=cleanup.collect)
                    reader = threading.Thread(target=lambda: (cleanup.render_metrics(), rendered.set()))
                    worker.start()
                    try:
                        self.assertTrue(entered.wait(timeout=2))
                        reader.start()
                        self.assertTrue(rendered.wait(timeout=1), "stats lock is held during cleanup")
                        self.assertIn("web_search_agent_memory_cleanup_runs_total 0", cleanup.render_metrics())
                    finally:
                        release.set()
                        worker.join(timeout=3)
                        if reader.ident is not None:
                            reader.join(timeout=3)
                self.assertIn("web_search_agent_memory_cleanup_runs_total 1", cleanup.render_metrics())

    def test_unreachable_cycle_is_collected_live_object_survives_and_trim_follows_gc(self):
        class Node:
            pass

        cleanup = MemoryCleanup()
        unreachable = Node()
        unreachable.self = unreachable
        ref = weakref.ref(unreachable)
        del unreachable
        live = Node()
        trim_observations = []
        cleanup._trim = lambda pad: trim_observations.append((pad, ref()))
        cleanup.collect()
        self.assertEqual(trim_observations, [(0, None)])
        self.assertIsInstance(live, Node)
        self.assertIn("web_search_agent_memory_cleanup_runs_total 1", cleanup.render_metrics())
        self.assertTrue(gc.isenabled())

    def test_unsupported_allocator_still_collects(self):
        with patch("core.memory_cleanup.ctypes.CDLL", return_value=object()):
            cleanup = MemoryCleanup()
        with patch("core.memory_cleanup.gc.collect", return_value=3) as collect:
            cleanup.collect()
        collect.assert_called_once_with()
        metrics = cleanup.render_metrics()
        self.assertIn("web_search_agent_memory_cleanup_malloc_trim_supported 0", metrics)
        self.assertIn("web_search_agent_memory_cleanup_collected_objects_total 3", metrics)

    def test_worker_recovers_after_error_and_stop_wakes_wait(self):
        cleanup = MemoryCleanup()
        cleanup._stop.wait = Mock(side_effect=[False, False, True])
        with patch.object(cleanup, "collect", side_effect=[RuntimeError("test failure"), None]) as collect:
            with self.assertLogs("core.memory_cleanup", level="ERROR"):
                cleanup._run()
        self.assertEqual(collect.call_count, 2)
        self.assertIn("web_search_agent_memory_cleanup_errors_total 1", cleanup.render_metrics())
        worker = MemoryCleanup(interval_seconds=3600)
        worker.start()
        worker.stop()
        self.assertFalse(worker._thread.is_alive())

    def test_interval_rejects_busy_loop_and_invalid_settings(self):
        for value, expected in [("0", 10), ("-1", 10), ("bad", 60), ("120", 120)]:
            with self.subTest(value=value), patch.dict(os.environ, {"WEB_SEARCH_MEMORY_CLEANUP_INTERVAL_SECONDS": value}):
                self.assertEqual(configured_cleanup_interval(), expected)


if __name__ == "__main__":
    unittest.main()
