"""A sleeping, budgeted OpenAI wrapper for the WebSearch maintenance MCP server."""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from pathlib import Path

import httpx

from .credentials import secret_for_env
from .llm_confidence import DEFAULT_MODEL, OPENAI_RESPONSES_URL
from .resource_control import MCP_PATH, MCP_VERSION, setting
from .usage import record_api_usage
from .workspace_usage import report_api_usage

log = logging.getLogger(__name__)
LIST_TOOL = {"type": "function", "name": "list_tools", "description": "Discover the private WebSearch maintenance MCP tools.",
             "strict": True, "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False}}
INSTRUCTIONS = """You manage only the WebSearch container's resource pressure.
Discover maintenance tools with list_tools first. Use only discovered tools.
The server already bounds work under pressure. Prefer memory cleanup for high memory,
then recycle idle browsers if useful. Guard or pause new work for CPU pressure.
Never request shell execution, credentials, web content, restarts, or deletion of stored data.
Running requests must finish; browser recycling is permitted only when idle.
Restore only when stable_verified is true; the measured server state is authoritative.
Choose one useful tool per turn. Do not claim that cleanup freed live or ONNX allocations.
The wrapper will monitor actual resource usage and stop API calls after recovery."""


class ManagerMCPClient:
    def __init__(self, url: str):
        self.url = url.rstrip("/")
        self.client = httpx.Client(timeout=15, trust_env=False)
        self.sequence = 0
        self.initialized = False

    def rpc(self, method, params=None):
        token = secret_for_env("WEB_SEARCH_MANAGER_TOKEN")
        if not token:
            raise RuntimeError("manager control token is unavailable")
        self.sequence += 1
        response = self.client.post(self.url + MCP_PATH, headers={"Authorization": "Bearer " + token,
                                    "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": MCP_VERSION},
                                    json={"jsonrpc": "2.0", "id": self.sequence, "method": method, "params": params or {}})
        response.raise_for_status()
        payload = response.json()
        if payload.get("error"):
            raise RuntimeError("manager MCP request failed")
        return payload["result"]

    def initialize(self):
        if not self.initialized:
            self.rpc("initialize", {"protocolVersion": MCP_VERSION, "capabilities": {},
                                    "clientInfo": {"name": "websearch-manager", "version": "1.0"}})
            response = self.client.post(self.url + MCP_PATH,
                                        headers={"Authorization": "Bearer " + secret_for_env("WEB_SEARCH_MANAGER_TOKEN"),
                                                 "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": MCP_VERSION},
                                        json={"jsonrpc": "2.0", "method": "notifications/initialized"})
            response.raise_for_status()
            self.initialized = True

    def list_tools(self):
        self.initialize()
        return self.rpc("tools/list")["tools"]

    def call(self, name, arguments=None):
        self.initialize()
        result = self.rpc("tools/call", {"name": name, "arguments": arguments or {}})
        if result.get("isError"):
            raise RuntimeError("manager MCP tool rejected the request")
        return json.loads(result["content"][0]["text"])

    def close(self):
        self.client.close()


class OpenAIPlanner:
    def __init__(self):
        self.client = None
        self.model = os.getenv("WEB_SEARCH_MANAGER_MODEL", "gpt-6-luna")

    def __call__(self, payload):
        key = secret_for_env("OPENAI_API_KEY")
        if not key:
            raise RuntimeError("OpenAI key is unavailable")
        if self.client is None:
            self.client = httpx.Client(timeout=httpx.Timeout(15, connect=5))
        started = time.monotonic()
        status = 500
        usage = {}
        try:
            response = self.client.post(os.getenv("WEB_SEARCH_MANAGER_OPENAI_RESPONSES_URL", OPENAI_RESPONSES_URL),
                                        headers={"Authorization": "Bearer " + key}, json={**payload, "model": self.model})
            status = response.status_code
            response.raise_for_status()
            result = response.json()
            usage = result.get("usage") or {}
            return result
        finally:
            details = usage.get("input_tokens_details") or {}
            out_details = usage.get("output_tokens_details") or {}
            record_api_usage("openai", "resource_manager", ok=status < 400, status_code=status,
                             metadata={"model": self.model, "usage": usage,
                                       "elapsed_seconds": round(time.monotonic() - started, 3)})
            report_api_usage(provider="openai", operation="resource_manager", model=self.model,
                             input_tokens=int(usage.get("input_tokens", 0)), output_tokens=int(usage.get("output_tokens", 0)),
                             cached_input_tokens=int(details.get("cached_tokens", 0)),
                             reasoning_tokens=int(out_details.get("reasoning_tokens", 0)),
                             total_tokens=int(usage.get("total_tokens", 0)), status=status,
                             area="agent", service="web_search", source="web_search_manager", purpose="resource_manager")

    def close(self):
        if self.client is not None:
            self.client.close()
            self.client = None


class ResourceManager:
    def __init__(self, mcp, planner, state_path: Path, notifier=None):
        self.mcp, self.planner, self.state_path = mcp, planner, state_path
        self.notifier = notifier
        self.calls_per_hour = int(setting("MAX_CALLS_PER_HOUR", 12, 1))
        self.round_limit = int(setting("MAX_ROUNDS", 4, 2))
        self.call_interval = setting("CALL_INTERVAL_SECONDS", 30, 10)
        self.cooldown = setting("COOLDOWN_SECONDS", 300, 60)
        try:
            previous = json.loads(state_path.read_text())
        except FileNotFoundError:
            previous = {}
        self.call_times = previous.get("call_times", [])
        self.api_calls = previous.get("api_calls_total", 0)
        self.wakeups = previous.get("wakeups_total", 0)
        self.next_call = previous.get("next_call_timestamp", 0)
        self.awake = bool(previous.get("awake", False))
        self.wake_event = previous.get("wake_event")
        self.history = []
        self.tools = [LIST_TOOL]
        self.rounds = 0
        self.state = {"phase": "starting"}
        self.search_status = {}

    def save(self, phase, **extra):
        self.state = {"phase": phase, "awake": self.awake, "timestamp": time.time(),
                      "api_calls_total": self.api_calls, "wakeups_total": self.wakeups,
                      "call_times": self.call_times, "next_call_timestamp": self.next_call, **extra}
        self.state["search_management"] = self.search_status
        self.state["wake_event"] = self.wake_event
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.state_path.with_suffix(".tmp")
        with temp.open("w") as handle:
            temp.chmod(0o600)
            json.dump(self.state, handle)
        temp.replace(self.state_path)

    def close_episode(self):
        self.planner.close()
        self.history.clear()
        self.tools = [LIST_TOOL]
        self.rounds = 0

    def tick(self):
        now = time.time()
        self.call_times = [stamp for stamp in self.call_times if stamp > now - 3600]
        status = self.mcp.call("web_search_resource_status")
        self.mcp.call("web_search_search_tick")
        self.search_status = self.mcp.call("web_search_search_status")
        if status.get("stable_verified") and status.get("needs_management"):
            restored = self.mcp.call("web_search_restore")
            if restored.get("executed"):
                status = restored["status"]
        if not status.get("needs_management"):
            if self.awake:
                log.info("WebSearch recovered; closing manager API connection")
            self.awake = False
            self.close_episode()
            self.save("sleeping", resources=status)
            return
        if not self.awake:
            self.awake = True
            self.wakeups += 1
            self.wake_event = {"id": str(uuid.uuid4()), "kind": "awake", "time": now, "resources": status}
            self.save("awake", resources=status)
            log.warning("WebSearch manager awake: mode=%s", status["mode"])
        if self.notifier is not None and self.wake_event is not None:
            try:
                self.notifier.enqueue(self.wake_event)
            except Exception as exc:
                log.warning("Wake notification enqueue failed: %s", type(exc).__name__)
        # API rate limits and failures never disable the deterministic guard.
        if len(self.call_times) >= self.calls_per_hour:
            self.close_episode()
            self.save("cooldown", resources=status)
            return
        if now < self.next_call:
            self.save("waiting", resources=status)
            return
        if self.rounds >= self.round_limit:
            self.next_call = now + self.cooldown
            self.close_episode()
            self.save("cooldown", resources=status)
            return
        self.history.append({"role": "user", "content": json.dumps({"resources": status})})
        self.api_calls += 1
        self.call_times.append(now)
        self.rounds += 1
        self.next_call = now + self.call_interval
        self.save("awake", resources=status)  # Persist budget before making a paid request.
        try:
            response = self.planner({"instructions": INSTRUCTIONS, "input": self.history, "tools": self.tools,
                                     "tool_choice": {"type": "function", "name": "list_tools"} if len(self.tools) == 1 else "auto",
                                     "parallel_tool_calls": False, "store": False, "max_output_tokens": 1200,
                                     "include": ["reasoning.encrypted_content"], "reasoning": {"effort": "low"}})
            # Resource recovery during an API request stops stale actions as well as further API calls.
            latest = self.mcp.call("web_search_resource_status")
            if latest.get("stable_verified") or not latest.get("needs_management"):
                self.close_episode()
                self.save("recovering", resources=latest)
                return
            output = response.get("output") or []
            calls = [item for item in output if item.get("type") == "function_call"]
            if len(calls) != 1:
                raise ValueError("manager must select exactly one maintenance tool")
            call = calls[0]
            name, arguments = call["name"], json.loads(call["arguments"])
            allowed = {tool["name"] for tool in self.tools}
            if name not in allowed:
                raise ValueError("manager selected a tool outside its allowlist")
            if name == "list_tools":
                if arguments != {}:
                    raise ValueError("list_tools accepts no arguments")
                output_value = self.mcp.list_tools()
                self.tools = [{"type": "function", "name": spec["name"], "description": spec["description"],
                               "parameters": spec["inputSchema"], "strict": True} for spec in output_value]
            else:
                output_value = self.mcp.call(name, arguments)
            self.history.extend(output)
            self.history.append({"type": "function_call_output", "call_id": call["call_id"], "output": json.dumps(output_value)})
            self.save("awake", resources=latest, last_tool=name)
        except Exception as exc:
            # Only the exception class is logged: API bodies and keys are never persisted.
            log.warning("Manager API/tool round failed: %s", type(exc).__name__)
            self.next_call = now + self.cooldown
            self.close_episode()
            self.mcp.call("web_search_memory_cleanup")
            self.save("cooldown", resources=status, last_error_type=type(exc).__name__)

    def close(self):
        self.close_episode()
        self.mcp.close()
