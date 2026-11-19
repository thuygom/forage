import json
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.memory_cleanup import MemoryCleanup
from core.resource_control import CgroupSampler, GIB, ResourceControl, WorkGate, manager_tools
from core.resource_manager import ManagerMCPClient, ResourceManager


def sample(memory=1, cpu=.1):
    return {"sample_valid": True, "memory_working_set_bytes": memory * GIB,
            "cpu_ratio": cpu, "sample_timestamp": 1000}


def function_call(name, arguments=None):
    return {"output": [{"type": "function_call", "name": name,
                        "arguments": json.dumps(arguments or {}), "call_id": "call-example"}]}


class ResourceControlTest(unittest.TestCase):
    def test_cgroup_measures_all_container_work_and_subtracts_inactive_file_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, content in {"memory.current": "1000", "memory.stat": "inactive_file 200\nanon 800\n",
                                  "cpu.max": "400000 100000", "cpu.stat": "usage_usec 1000000\n"}.items():
                (root / name).write_text(content)
            sampler = CgroupSampler(root)
            with patch("core.resource_control.time.monotonic", side_effect=[10, 20]):
                self.assertFalse(sampler.sample()["sample_valid"])
                (root / "cpu.stat").write_text("usage_usec 33000000\n")
                observed = sampler.sample()
            self.assertEqual(observed["memory_working_set_bytes"], 800)
            self.assertEqual(observed["cpu_quota_cores"], 4)
            self.assertAlmostEqual(observed["cpu_ratio"], .8)
            (root / "cpu.stat").unlink()
            self.assertFalse(sampler.sample()["sample_valid"])

    def test_sustained_pressure_and_measured_recovery_have_hysteresis(self):
        control = ResourceControl()
        with patch("core.resource_control.time.monotonic", return_value=10), patch("core.resource_control.time.time", return_value=1000):
            control.observe(sample(cpu=.9))
            control.observe(sample(cpu=.9))
            self.assertEqual(control.mode, "normal")
            control.observe(sample(cpu=.9))
            self.assertEqual(control.mode, "guarded")
            self.assertEqual(control.requests.limit, 2)
            self.assertEqual(control.browsers.limit, 1)
            control.execute("web_search_guard", {"mode": "guarded"})
            self.assertFalse(control.execute("web_search_restore", {})["executed"])
            control.observe(sample())
        for timestamp in range(15, 70, 5):
            with patch("core.resource_control.time.monotonic", return_value=timestamp), patch("core.resource_control.time.time", return_value=1000):
                control.observe(sample())
                self.assertFalse(control.status()["stable_verified"])
        with patch("core.resource_control.time.monotonic", return_value=70), patch("core.resource_control.time.time", return_value=1000):
            control.observe(sample())
            self.assertEqual(control.mode, "guarded")  # The active lease still holds.
            self.assertTrue(control.execute("web_search_restore", {})["executed"])
            self.assertEqual(control.mode, "normal")

    def test_critical_pressure_stops_new_work_but_preserves_running_work(self):
        control = ResourceControl()
        self.assertTrue(control.requests.acquire(blocking=False))
        control.observe(sample(memory=6))
        self.assertEqual(control.mode, "paused")
        self.assertEqual(control.requests.active, 1)
        self.assertFalse(control.requests.acquire(blocking=False))
        control.execute("web_search_guard", {"mode": "guarded"})
        self.assertEqual(control.mode, "paused")
        control.requests.release()

    def test_stale_or_missing_measurements_cannot_restore_normal_work(self):
        control = ResourceControl()
        control.observe(sample(memory=6))
        control._stable_since = 0
        self.assertFalse(control.status()["stable_verified"])
        self.assertFalse(control.execute("web_search_restore", {})["executed"])
        control.observe({"sample_valid": False})
        self.assertEqual(control.mode, "paused")

    def test_browser_maintenance_excludes_new_and_active_browser_work(self):
        gate = WorkGate(3)
        gate.acquire()
        with gate.maintenance() as idle:
            self.assertFalse(idle)
        gate.release()
        with gate.maintenance() as idle:
            self.assertTrue(idle)
            self.assertFalse(gate.acquire(blocking=False))
        self.assertTrue(gate.acquire(blocking=False))
        gate.release()
        control = ResourceControl()
        with patch("core.crawlers._STEALTH_COORDINATOR._run_maintenance") as recycle:
            control.browsers.acquire()
            self.assertFalse(control.execute("web_search_recycle_idle_browsers", {})["executed"])
            recycle.assert_not_called()
            control.browsers.release()
            self.assertTrue(control.execute("web_search_recycle_idle_browsers", {})["executed"])
            self.assertFalse(control.execute("web_search_recycle_idle_browsers", {})["executed"])
            recycle.assert_called_once()

    def test_mcp_discovery_and_validation_reject_unlisted_actions(self):
        control = ResourceControl()
        result = control.rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertEqual(result["result"]["capabilities"], {"tools": {}})
        listing = control.rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(len(listing["result"]["tools"]), 7)
        self.assertIn("web_search_search_status", {tool["name"] for tool in listing["result"]["tools"]})
        for name, arguments in [("shell", {}), ("web_search_memory_cleanup", {"delete": True}),
                                ("web_search_guard", {"mode": "normal"})]:
            reply = control.rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                 "params": {"name": name, "arguments": arguments}})
            self.assertTrue(reply["result"]["isError"])
        self.assertIsNone(control.rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_periodic_and_manager_cleanup_do_not_run_concurrently(self):
        cleanup = MemoryCleanup()
        entered, release = threading.Event(), threading.Event()
        def collect():
            entered.set()
            self.assertTrue(release.wait(2))
            return 1
        with patch("core.memory_cleanup.gc.collect", side_effect=collect) as gc:
            worker = threading.Thread(target=cleanup.collect)
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                self.assertFalse(cleanup.collect())
                self.assertIn("runs_total 0", cleanup.render_metrics())
            finally:
                release.set()
                worker.join(2)
            gc.assert_called_once()

    def test_private_mcp_remains_accessible_when_public_work_is_paused(self):
        from scripts import serve_crawl_dashboard as dashboard
        control = ResourceControl()
        control.observe(sample(memory=6))
        handler = object.__new__(dashboard.DashboardHandler)
        handler.path = "/api/crawl"
        handler.headers = {}
        handler.read_json = Mock()
        handler.send_json = Mock()
        with patch.object(dashboard, "RESOURCE_CONTROL", control):
            handler.do_POST()
            self.assertEqual(handler.send_json.call_args.kwargs["status"], 503)
            handler.read_json.assert_not_called()
            handler.path = "/internal/manager/mcp"
            handler.do_POST()
            self.assertEqual(handler.send_json.call_args.kwargs["status"], 401)
            handler.read_json.assert_not_called()
            handler.headers = {"Authorization": "Bearer test-token"}
            handler.read_json.return_value = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            with patch.object(dashboard, "secret_for_env", return_value="test-token"):
                handler.do_POST()
            self.assertEqual(handler.send_json.call_args.kwargs.get("status", 200), 200)
            self.assertEqual(control.requests.active, 0)


class ResourceManagerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "state.json"
        self.status = {"mode": "guarded", "needs_management": True, "stable_verified": False}
        self.mcp = Mock()
        self.mcp.call.side_effect = lambda name, args=None: dict(self.status) if name == "web_search_resource_status" else {"executed": True}
        self.mcp.list_tools.return_value = manager_tools()
        self.planner = Mock(side_effect=[function_call("list_tools"), function_call("web_search_memory_cleanup")])
        self.manager = ResourceManager(self.mcp, self.planner, self.path)

    def tick(self, at):
        with patch("core.resource_manager.time.time", return_value=at):
            self.manager.tick()

    def test_awake_discovers_tools_preserves_history_and_executes_a_cleanup(self):
        self.tick(100)
        self.assertEqual(self.planner.call_count, 1)
        self.assertEqual(self.manager.history[-1]["type"], "function_call_output")
        self.tick(110)
        self.assertEqual(self.planner.call_count, 1)
        self.assertTrue(self.manager.history)
        self.tick(130)
        self.mcp.call.assert_any_call("web_search_memory_cleanup", {})
        self.assertEqual(self.manager.state["last_tool"], "web_search_memory_cleanup")
        payload = self.planner.call_args.args[0]
        self.assertFalse(payload["store"])
        self.assertFalse(payload["parallel_tool_calls"])

    def test_recovery_closes_api_and_clears_history_without_further_model_calls(self):
        self.tick(100)
        self.status = {"mode": "normal", "needs_management": False, "stable_verified": True}
        self.tick(110)
        self.tick(120)
        self.assertEqual(self.planner.call_count, 1)
        self.assertFalse(self.manager.awake)
        self.assertFalse(self.manager.history)
        self.planner.close.assert_called()
        self.assertEqual(self.manager.state["phase"], "sleeping")

    def test_recovery_during_api_request_prevents_stale_cleanup(self):
        def plan(payload):
            self.status = {"mode": "normal", "needs_management": False, "stable_verified": True}
            return function_call("web_search_memory_cleanup")
        self.planner.side_effect = plan
        self.tick(100)
        self.assertFalse(any(call.args[0] == "web_search_memory_cleanup" for call in self.mcp.call.call_args_list))
        self.assertFalse(self.manager.history)
        self.planner.close.assert_called()

    def test_api_errors_back_off_and_keep_local_cleanup_available(self):
        self.planner.side_effect = RuntimeError("upstream unavailable")
        self.tick(100)
        self.mcp.call.assert_any_call("web_search_memory_cleanup")
        self.tick(110)
        self.assertEqual(self.planner.call_count, 1)
        self.assertEqual(self.manager.next_call, 400)
        self.assertTrue(self.manager.awake)

    def test_budget_is_persisted_and_survives_manager_restart(self):
        self.manager.calls_per_hour = 1
        self.tick(100)
        restarted = ResourceManager(self.mcp, self.planner, self.path)
        restarted.calls_per_hour = 1
        with patch("core.resource_manager.time.time", return_value=150):
            restarted.tick()
        self.assertEqual(self.planner.call_count, 1)
        self.assertEqual(restarted.state["phase"], "cooldown")

    def test_cycle_budget_closes_connection_and_resumes_after_cooldown(self):
        self.manager.round_limit = 2
        self.tick(100)
        self.tick(130)
        self.tick(160)
        self.assertEqual(self.planner.call_count, 2)
        self.assertEqual(self.manager.next_call, 460)
        self.assertFalse(self.manager.history)
        self.planner.close.assert_called()

    def test_real_http_mcp_awake_cleanup_recovery_and_connection_close(self):
        from scripts import serve_crawl_dashboard as dashboard
        control = ResourceControl()
        control.cleanup = Mock()
        control.observe({**sample(memory=6), "sample_timestamp": time.time()})
        with patch.object(dashboard, "RESOURCE_CONTROL", control), patch.dict("os.environ", {"WEB_SEARCH_MANAGER_TOKEN": "test-token"}):
            server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.DashboardHandler)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            client = ManagerMCPClient(f"http://127.0.0.1:{server.server_port}")
            manager = ResourceManager(client, self.planner, self.path)
            try:
                manager.tick()
                self.assertTrue(manager.awake)
                self.assertEqual(len(manager.tools), 7)
                manager.next_call = 0
                manager.tick()
                control.cleanup.collect.assert_called_once()
                control.observe({**sample(), "sample_timestamp": time.time()})
                control._stable_since = time.monotonic() - 61
                control.observe({**sample(), "sample_timestamp": time.time()})
                manager.tick()
                self.assertFalse(manager.awake)
                self.assertEqual(self.planner.call_count, 2)
                self.assertFalse(manager.history)
                self.planner.close.assert_called()
            finally:
                manager.close()
                server.shutdown()
                server.server_close()
                worker.join(2)


if __name__ == "__main__":
    unittest.main()
