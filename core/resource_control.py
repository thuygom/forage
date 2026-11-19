"""Container resource sampling, admission limits, and private manager MCP tools."""
from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from .crawl_health import CRAWL_HEALTH
from .credentials import PROJECT_ROOT, secret_for_env

log = logging.getLogger(__name__)
GIB = 1024 ** 3
MCP_PATH = "/internal/manager/mcp"
MCP_VERSION = "2025-06-18"


def setting(name: str, default: float, minimum: float = 0.1) -> float:
    value = float(os.getenv("WEB_SEARCH_MANAGER_" + name, str(default)))
    if not minimum <= value < float("inf"):
        raise ValueError("invalid manager setting: " + name)
    return value


class WorkGate:
    def __init__(self, limit: int):
        self.limit = limit
        self.active = 0
        self._maintenance = False
        self._condition = threading.Condition()

    def acquire(self, blocking=True, timeout=None):
        with self._condition:
            available = lambda: not self._maintenance and self.active < self.limit
            if not available() and (not blocking or not self._condition.wait_for(available, timeout)):
                return False
            self.active += 1
            return True

    def release(self):
        with self._condition:
            if self.active <= 0:
                raise ValueError("unbalanced admission release")
            self.active -= 1
            self._condition.notify_all()

    def configure(self, limit: int):
        with self._condition:
            self.limit = limit
            self._condition.notify_all()

    def snapshot(self):
        with self._condition:
            return {"active": self.active, "limit": self.limit}

    @contextmanager
    def maintenance(self):
        with self._condition:
            idle = self.active == 0 and not self._maintenance
            if idle:
                self._maintenance = True
        try:
            yield idle
        finally:
            if idle:
                with self._condition:
                    self._maintenance = False
                    self._condition.notify_all()


class CgroupSampler:
    def __init__(self, root=Path("/sys/fs/cgroup")):
        self.root = root
        self.previous = None

    def sample(self):
        now = time.monotonic()
        try:
            memory = int((self.root / "memory.current").read_text())
            memory_stat = dict(line.split() for line in (self.root / "memory.stat").read_text().splitlines())
            quota, period = (self.root / "cpu.max").read_text().split()
            cores = int(quota) / int(period) if quota != "max" else (os.cpu_count() or 1)
            cpu = dict(line.split() for line in (self.root / "cpu.stat").read_text().splitlines())
            used = int(cpu["usage_usec"]) / 1_000_000
            ratio = None
            if self.previous is not None:
                elapsed = now - self.previous[0]
                if elapsed > 0 and used >= self.previous[1]:
                    ratio = (used - self.previous[1]) / elapsed / cores
            self.previous = (now, used)
            return {"sample_valid": ratio is not None, "memory_current_bytes": memory,
                    "memory_working_set_bytes": max(0, memory - int(memory_stat.get("inactive_file", 0))),
                    "cpu_quota_cores": cores, "cpu_ratio": ratio, "sample_timestamp": time.time()}
        except (OSError, ValueError, KeyError, ZeroDivisionError):
            self.previous = None
            return {"sample_valid": False, "sample_timestamp": time.time()}


def manager_tools():
    tools = [
        ("web_search_search_status", "Read search-management credit budget and decision usage; never calls a model or provider.", {}),
        ("web_search_search_tick", "Advance one existing Firecrawl job. Never starts a crawl, reserves credits or calls a model.", {}),
        ("web_search_resource_status", "Read container CPU, memory, admission limits and verified stability.", {}),
        ("web_search_guard", "Reduce new work to guarded mode, or pause new work. Running requests finish normally.",
         {"mode": {"type": "string", "enum": ["guarded", "paused"]}}),
        ("web_search_memory_cleanup", "Collect unreachable Python objects and trim free allocator pages; rate limited.", {}),
        ("web_search_recycle_idle_browsers", "Recycle the idle local stealth browser pool only when all browser work is idle.", {}),
        ("web_search_restore", "Restore normal admission only after measured CPU and memory stay below recovery thresholds for 60 seconds.", {}),
    ]
    return [{"name": name, "description": description,
             "inputSchema": {"type": "object", "properties": properties,
                             "required": list(properties), "additionalProperties": False}}
            for name, description, properties in tools]


class ResourceControl:
    def __init__(self, sampler=None):
        self.sampler = sampler or CgroupSampler()
        self.normal_requests = int(setting("MAX_REQUESTS", 8, 1))
        self.normal_browsers = int(setting("MAX_BROWSERS", 3, 1))
        self.requests = WorkGate(self.normal_requests)
        self.browsers = WorkGate(self.normal_browsers)
        self.memory_high = setting("MEMORY_HIGH_GIB", 4) * GIB
        self.memory_critical = setting("MEMORY_CRITICAL_GIB", 6) * GIB
        self.memory_low = setting("MEMORY_LOW_GIB", 3.2) * GIB
        self.cpu_high = setting("CPU_HIGH_RATIO", .8)
        self.cpu_low = setting("CPU_LOW_RATIO", .5)
        self.stable_seconds = setting("STABLE_SECONDS", 60, 10)
        if not self.memory_low < self.memory_high < self.memory_critical or not self.cpu_low < self.cpu_high <= 1:
            raise ValueError("manager thresholds must have recovery hysteresis")
        self.cleanup = None
        self._lock = threading.RLock()
        self._actions = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="resource-control", daemon=True)
        self.mode = "normal"
        self.sample = {"sample_valid": False}
        self._high_samples = 0
        self._stable_since = None
        self._last_sample = None
        self._lease_until = 0
        self._last_cleanup = -float("inf")
        self._last_recycle = -float("inf")
        self.rejections = 0
        self.tool_calls = 0

    def _set_mode(self, mode):
        self.mode = mode
        self.requests.configure({"normal": self.normal_requests, "guarded": min(2, self.normal_requests), "paused": 0}[mode])
        self.browsers.configure({"normal": self.normal_browsers, "guarded": 1, "paused": 0}[mode])

    def observe(self, sample):
        now = time.monotonic()
        with self._lock:
            self.sample = sample
            if self._last_sample is not None and now - self._last_sample > 15:
                self._stable_since = None
            self._last_sample = now
            if sample.get("memory_working_set_bytes", 0) >= self.memory_critical:
                self._set_mode("paused")
            if not sample.get("sample_valid"):
                self._stable_since = None
                return
            memory, cpu = sample["memory_working_set_bytes"], sample["cpu_ratio"]
            high = memory >= self.memory_high or cpu >= self.cpu_high
            low = memory <= self.memory_low and cpu <= self.cpu_low
            self._high_samples = self._high_samples + 1 if high else 0
            if memory >= self.memory_critical:
                self._set_mode("paused")
            elif self._high_samples >= 3 and self.mode == "normal":
                self._set_mode("guarded")
            self._stable_since = (self._stable_since if self._stable_since is not None else now) if low else None
            if self._stable_since is not None and now - self._stable_since >= self.stable_seconds and now >= self._lease_until:
                self._set_mode("normal")

    def status(self):
        with self._lock:
            now = time.monotonic()
            fresh = time.time() - self.sample.get("sample_timestamp", 0) < 20
            stable = bool(fresh and self.sample.get("sample_valid") and self._stable_since is not None
                          and now - self._stable_since >= self.stable_seconds)
            return {**self.sample, "sample_valid": bool(fresh and self.sample.get("sample_valid")),
                    "mode": self.mode, "needs_management": self.mode != "normal",
                    "stable_verified": stable, "requests": self.requests.snapshot(),
                    "crawl_health": CRAWL_HEALTH.status(),
                    "browsers": self.browsers.snapshot(), "rejections_total": self.rejections,
                    "tool_calls_total": self.tool_calls,
                    "thresholds": {"memory_high_bytes": self.memory_high, "memory_low_bytes": self.memory_low,
                                   "memory_critical_bytes": self.memory_critical,
                                   "cpu_high_ratio": self.cpu_high, "cpu_low_ratio": self.cpu_low,
                                   "stable_seconds": self.stable_seconds}}

    @staticmethod
    def manager_state():
        try:
            state = json.loads(Path(os.getenv("WEB_SEARCH_MANAGER_STATE_PATH", "/manager-state/state.json")).read_text())
            keys = ["phase", "awake", "timestamp", "api_calls_total", "wakeups_total", "last_tool", "last_error_type"]
            return {key: state[key] for key in keys if key in state}
        except (OSError, ValueError, TypeError):
            return {"phase": "starting"}

    def execute(self, name, arguments):
        specs = {tool["name"]: tool for tool in manager_tools()}
        if name not in specs or not isinstance(arguments, dict):
            raise ValueError("unknown manager tool or invalid arguments")
        schema = specs[name]["inputSchema"]
        if set(arguments) != set(schema["required"]):
            raise ValueError("unexpected or missing manager tool arguments")
        if name == "web_search_resource_status":
            return self.status()
        if name == "web_search_search_status":
            from .firecrawl_budget import local_status
            return local_status()
        if name == "web_search_search_tick":
            from .search_manager import advance_pending
            return advance_pending()
        if not self._actions.acquire(blocking=False):
            return {"executed": False, "reason": "maintenance already running"}
        try:
            now = time.monotonic()
            with self._lock:
                self.tool_calls += 1
            if name == "web_search_guard":
                mode = arguments["mode"]
                if mode not in {"guarded", "paused"}:
                    raise ValueError("invalid guard mode")
                with self._lock:
                    # A model cannot lower deterministic critical protection.
                    if self.mode != "paused" or mode == "paused":
                        self._set_mode(mode)
                    self._lease_until = now + 90
            elif name == "web_search_restore":
                with self._lock:
                    if not self.status()["stable_verified"]:
                        return {"executed": False, "reason": "stability has not been measured"}
                    self._lease_until = 0
                    self._set_mode("normal")
            elif name == "web_search_memory_cleanup":
                if self.cleanup is None or now - self._last_cleanup < 30:
                    return {"executed": False, "reason": "cleanup unavailable or cooling down"}
                self._last_cleanup = now
                if self.cleanup.collect() is False:
                    return {"executed": False, "reason": "cleanup already running"}
            elif name == "web_search_recycle_idle_browsers":
                if now - self._last_recycle < 60:
                    return {"executed": False, "reason": "browser recycle cooling down"}
                with self.browsers.maintenance() as idle:
                    if not idle:
                        return {"executed": False, "reason": "browser requests are active"}
                    from .crawlers import _STEALTH_COORDINATOR
                    self._last_recycle = now
                    _STEALTH_COORDINATOR._run_maintenance("resource_manager", {})
            return {"executed": True, "status": self.status()}
        finally:
            self._actions.release()

    def rpc(self, message):
        request_id, method = message.get("id"), message.get("method")
        if message.get("jsonrpc") != "2.0":
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32600, "message": "Invalid Request"}}
        if "id" not in message:
            return None
        try:
            if method == "initialize":
                result = {"protocolVersion": MCP_VERSION, "capabilities": {"tools": {}},
                          "serverInfo": {"name": "websearch-resource-control", "version": "1.0"}}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": manager_tools()}
            elif method == "tools/call":
                params = message.get("params", {})
                try:
                    output = self.execute(params.get("name"), params.get("arguments", {}))
                    result = {"content": [{"type": "text", "text": json.dumps(output)}], "isError": False}
                except ValueError as exc:
                    result = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
            else:
                return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "Method not found"}}
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        except Exception:
            log.exception("Manager tool failed")
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32603, "message": "Manager tool failed"}}

    def render_metrics(self):
        status = self.status()
        values = {"sample_valid": int(status["sample_valid"]), "guarded": int(self.mode != "normal"),
                  "paused": int(self.mode == "paused"), "stable_verified": int(status["stable_verified"]),
                  "requests_active": status["requests"]["active"], "requests_limit": status["requests"]["limit"],
                  "browsers_active": status["browsers"]["active"], "browsers_limit": status["browsers"]["limit"],
                  "rejections_total": self.rejections, "tool_calls_total": self.tool_calls}
        crawl = status["crawl_health"]
        values.update(crawl_direct_paused_seconds=crawl["direct_paused_seconds"], crawl_resting_hosts=len(crawl["resting_hosts"]),
                      crawl_blocks_total=crawl["blocks_total"], crawl_rests_total=crawl["rests_total"],
                      crawl_global_rests_total=crawl["global_rests_total"])
        manager = self.manager_state()
        values["awake"] = int(bool(manager.get("awake")) and time.time() - manager.get("timestamp", 0) < 60)
        values["api_calls_total"] = manager.get("api_calls_total", 0)
        values["wakeups_total"] = manager.get("wakeups_total", 0)
        for key in ["memory_current_bytes", "memory_working_set_bytes", "cpu_ratio", "cpu_quota_cores"]:
            if status.get(key) is not None:
                values[key] = status[key]
        lines = []
        for key, value in values.items():
            name = "web_search_agent_resource_manager_" + key
            lines.extend([f"# HELP {name} WebSearch resource manager {key.replace('_', ' ')}.",
                          f"# TYPE {name} {'counter' if key.endswith('_total') else 'gauge'}", f"{name} {value}"])
        return "\n".join(lines) + "\n"

    def _run(self):
        while not self._stop.is_set():
            try:
                self.observe(self.sampler.sample())
            except Exception:
                log.exception("Resource sampling failed")
            self._stop.wait(5)

    def start(self, cleanup):
        self.cleanup = cleanup
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=6)


def ensure_manager_token():
    if secret_for_env("WEB_SEARCH_MANAGER_TOKEN"):
        return
    path = Path(os.getenv("WEB_SEARCH_MANAGER_TOKEN_FILE", str(PROJECT_ROOT / "key" / "websearch_manager.key")))
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise ValueError("manager token file exists but is empty")
    with os.fdopen(fd, "w") as handle:
        handle.write(secrets.token_urlsafe(48) + "\n")


RESOURCE_CONTROL = ResourceControl()
