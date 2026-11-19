"""Bound server callbacks into measured tools; preserve dependency and cancellation contracts.

No model-generated arguments, imports, shell, retries, or result caching here.
"""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import contextmanager
import contextvars
from dataclasses import dataclass
from functools import wraps
import inspect
import threading
import time

_TRACE = contextvars.ContextVar("evidence_tool_trace", default=None)
_RECENT = deque(maxlen=32)
_RECENT_LOCK = threading.Lock()


@contextmanager
def trace():
    previous = _TRACE.get()
    if previous is not None:
        yield previous
        return
    value = {"started": time.perf_counter(), "spans": [], "plans": [], "lock": threading.Lock()}
    token = _TRACE.set(value)
    try:
        yield value
    finally:
        _TRACE.reset(token)


@contextmanager
def span(name, *, after=(), resource="cpu"):
    run = _TRACE.get()
    started = time.perf_counter()
    entry = {"name": name, "depends_on": list(after), "resource": resource, "status": "success"}
    try:
        yield
    except BaseException as exc:
        entry.update(status="cancelled" if isinstance(exc, asyncio.CancelledError) else "error",
                     error_type=type(exc).__name__)
        raise
    finally:
        if run is not None:
            entry.update(start_ms=(started-run["started"])*1000, end_ms=(time.perf_counter()-run["started"])*1000)
            entry["duration_ms"] = entry["end_ms"] - entry["start_ms"]
            with run["lock"]:
                run["spans"].append(entry)


def instrument(name, *, after=(), resource="cpu", root=False):
    """Record metadata only. A root adds diagnostics without serializing arguments/results."""
    def decorate(function):
        @wraps(function)
        async def async_call(*args, **kwargs):
            outermost = _TRACE.get() is None
            with trace() as run:
                try:
                    with span(name, after=after, resource=resource):
                        result = await function(*args, **kwargs)
                finally:
                    if outermost:
                        remember(run)
            if root and isinstance(result, dict):
                result["execution"] = snapshot(run)
            return result

        @wraps(function)
        def sync_call(*args, **kwargs):
            outermost = _TRACE.get() is None
            with trace() as run:
                try:
                    with span(name, after=after, resource=resource):
                        result = function(*args, **kwargs)
                finally:
                    if outermost:
                        remember(run)
            if root and isinstance(result, dict):
                result["execution"] = snapshot(run)
            return result
        return async_call if inspect.iscoroutinefunction(function) else sync_call
    return decorate


def snapshot(run):
    return {"version": "evidence-tools/v1", "spans": list(run["spans"]), "plans": list(run["plans"])}


def remember(run):
    with _RECENT_LOCK:
        _RECENT.append(snapshot(run))


def recent_execution():
    with _RECENT_LOCK:
        return _RECENT[-1] if _RECENT else {"version": "evidence-tools/v1", "spans": [], "plans": []}


def submit(executor, callback, /, *args, **kwargs):
    """Existing thread pools retain the request's trace and authorization context."""
    return executor.submit(contextvars.copy_context().run, callback, *args, **kwargs)


@dataclass(frozen=True)
class Tool:
    name: str
    run: object
    after: tuple[str, ...] = ()
    resource: str = "io"


async def execute(tools, *, concurrency=3):
    """Run a validated DAG, starting a ready child without waiting for unrelated peers."""
    registry = {tool.name: tool for tool in tools}
    if len(registry) != len(tools) or type(concurrency) is not int or concurrency < 1:
        raise ValueError("Invalid tool graph")
    remaining = set(registry)
    while remaining:
        ready = {name for name in remaining if not set(registry[name].after) & remaining}
        if not ready or any(set(registry[name].after) - registry.keys() for name in ready):
            raise ValueError("Missing or cyclic tool dependency")
        remaining -= ready
    results, pending, running = {}, list(registry), {}
    started, durations = time.perf_counter(), {}

    async def invoke(tool):
        tool_started = time.perf_counter()
        with span(tool.name, after=tool.after, resource=tool.resource):
            try:
                if inspect.iscoroutinefunction(tool.run):
                    return await tool.run()
                task = asyncio.create_task(asyncio.to_thread(tool.run))
                try:
                    result = await asyncio.shield(task)
                except asyncio.CancelledError:
                    # Provider threads may remain billable; drain before any fallback.
                    await asyncio.gather(task, return_exceptions=True)
                    raise
                return await result if inspect.isawaitable(result) else result
            finally:
                durations[tool.name] = (time.perf_counter() - tool_started) * 1000

    try:
        while pending or running:
            for name in list(pending):
                if len(running) >= concurrency:
                    break
                if set(registry[name].after) <= results.keys():
                    running[asyncio.create_task(invoke(registry[name]))] = name
                    pending.remove(name)
            if not running:
                raise ValueError("Unresolved tool dependencies")
            done, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                results[running.pop(task)] = task.result()
    finally:
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        run = _TRACE.get()
        if run is not None:
            elapsed = (time.perf_counter() - started) * 1000
            run["plans"].append({"tools": list(registry), "concurrency": concurrency,
                "completed": list(results), "serial_work_ms": sum(durations.values()),
                "observed_wall_ms": elapsed, "observed_overlap_ms": sum(durations.values()) - elapsed,
                "kind": "observed_stage_timing", "quality_equivalence": "requires_separate_checks"})
    return results
