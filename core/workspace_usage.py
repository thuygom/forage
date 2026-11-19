"""Fire-and-forget paid-API usage reporter.

Vendored into each instrumented service. Stdlib only, never blocks the caller,
never raises into the caller: a broken observability hub must not take down a
service that is merely trying to tell it about a search call.

    from workspace_usage import report_api_usage, usage_context

    with usage_context(user_id=..., account_id=..., tenant_id=...):
        ...
        report_api_usage(provider="serper", operation="search", status=200,
                         units=1, latency_ms=elapsed_ms)

`usage_context` is a contextvar, so it follows async tasks and
`asyncio.to_thread` automatically. For a bare `threading.Thread`, pass the
fields to `report_api_usage` explicitly or wrap the target with
`copy_usage_context`.
"""
from __future__ import annotations

import atexit
import contextlib
import contextvars
import json
import os
import queue
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Iterator, Mapping

# No hub is contacted unless WORKSPACE_USAGE_ENDPOINT is set.
ENDPOINT = os.getenv("WORKSPACE_USAGE_ENDPOINT", "").strip()
ENABLED = bool(ENDPOINT) and os.getenv("WORKSPACE_USAGE_DISABLED", "").strip().lower() not in {"1", "true", "yes", "on"}
TIMEOUT = float(os.getenv("WORKSPACE_USAGE_TIMEOUT", "2"))
QUEUE_MAX = int(os.getenv("WORKSPACE_USAGE_QUEUE_MAX", "2000"))
BATCH_MAX = int(os.getenv("WORKSPACE_USAGE_BATCH_MAX", "50"))
FLUSH_SECONDS = float(os.getenv("WORKSPACE_USAGE_FLUSH_SECONDS", "2"))
DEFAULT_AREA = os.getenv("WORKSPACE_USAGE_AREA", "agent")
DEFAULT_SERVICE = os.getenv("WORKSPACE_USAGE_SERVICE", "unknown")

# Identity fields only. Prompts, queries, URLs and transcripts never belong in
# the usage ledger; see README_KO "AI 호출 metric 표준".
CONTEXT_FIELDS = (
    "tenant_id",
    "tenant_label",
    "user_id",
    "user_label",
    "account_id",
    "workflow",
    "purpose",
    "source",
    "route_path",
)

_CONTEXT: contextvars.ContextVar[dict[str, str]] = contextvars.ContextVar("workspace_usage_context", default={})
_QUEUE: "queue.Queue[dict[str, Any]]" = queue.Queue(maxsize=QUEUE_MAX)
_WORKER_LOCK = threading.Lock()
_WORKER: threading.Thread | None = None


def _text(value: object, limit: int = 128) -> str:
    if value in (None, "", [], {}):
        return ""
    cleaned = "".join(ch for ch in str(value).strip() if ch.isprintable())
    return cleaned[:limit]


def current_usage_context() -> dict[str, str]:
    return dict(_CONTEXT.get())


@contextlib.contextmanager
def usage_context(**fields: object) -> Iterator[None]:
    """Bind identity fields for every usage event reported inside the block."""
    merged = dict(_CONTEXT.get())
    merged.update({key: _text(value) for key, value in fields.items() if key in CONTEXT_FIELDS and _text(value)})
    token = _CONTEXT.set(merged)
    try:
        yield
    finally:
        _CONTEXT.reset(token)


def set_usage_context(fields: Mapping[str, object]) -> object:
    """Bind identity fields without a `with` block; pass the token to reset.

    For request handlers whose dispatch is a long chain of early returns, and
    for connection-reusing servers where a leaked context would be attributed
    to the next request on the same thread.
    """
    merged = dict(_CONTEXT.get())
    merged.update({key: _text(value) for key, value in fields.items() if key in CONTEXT_FIELDS and _text(value)})
    return _CONTEXT.set(merged)


def reset_usage_context(token: object) -> None:
    try:
        _CONTEXT.reset(token)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        _CONTEXT.set({})


def bind_usage_context(payload: Mapping[str, object] | None, **overrides: object) -> dict[str, str]:
    """Pull the usual identity keys out of an inbound request payload."""
    aliases = {
        "tenant_id": ("tenant_id", "tenantId", "tenant", "company_id", "companyId"),
        "tenant_label": ("tenant_label", "tenantLabel", "tenant_name", "tenantName"),
        "user_id": ("user_id", "userId", "user", "username", "email"),
        "user_label": ("user_label", "userLabel", "user_name", "userName", "display_name", "displayName"),
        "account_id": ("account_id", "accountId"),
        "workflow": ("workflow", "mode", "client_mode"),
    }
    sources: list[Mapping[str, object]] = []
    if isinstance(payload, Mapping):
        sources.append(payload)
        for key in ("inputs", "params", "payload", "metadata", "meta", "context", "usage_context", "request"):
            child = payload.get(key)
            if isinstance(child, Mapping):
                sources.append(child)
    flat = {str(key).lower(): value for source in sources for key, value in source.items()}
    fields = {field: _text(overrides.get(field)) for field in CONTEXT_FIELDS if _text(overrides.get(field))}
    for field, names in aliases.items():
        if fields.get(field):
            continue
        for name in names:
            if _text(flat.get(name.lower())):
                fields[field] = _text(flat[name.lower()])
                break
    return fields


def copy_usage_context(target):
    """Wrap a callable so a plain threading.Thread keeps the current context."""
    context = contextvars.copy_context()

    def runner(*args, **kwargs):
        return context.run(target, *args, **kwargs)

    return runner


class UsageContextThreadPoolExecutor(ThreadPoolExecutor):
    """Preserve the caller's usage identity in pooled worker threads."""

    def submit(self, fn, /, *args, **kwargs):
        context = contextvars.copy_context()
        return super().submit(context.run, fn, *args, **kwargs)


def _post(events: list[dict[str, Any]]) -> bool:
    request = urllib.request.Request(
        ENDPOINT, data=json.dumps({"events": events}).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            result = json.loads(response.read(4096))
            return int(result.get("accepted", 0)) == len(events)
    except (urllib.error.URLError, OSError, ValueError, TimeoutError):
        return False


def _worker() -> None:
    while True:
        batch = [_QUEUE.get()]
        try:
            while len(batch) < BATCH_MAX:
                try:
                    batch.append(_QUEUE.get_nowait())
                except queue.Empty:
                    break
            while not _post(batch):
                time.sleep(2)
        except Exception:
            pass
        finally:
            for _ in batch:
                _QUEUE.task_done()


def _ensure_worker() -> None:
    global _WORKER
    if _WORKER is not None and _WORKER.is_alive():
        return
    with _WORKER_LOCK:
        if _WORKER is None or not _WORKER.is_alive():
            _WORKER = threading.Thread(target=_worker, name="workspace-usage", daemon=True)
            _WORKER.start()


def report_api_usage(
    *,
    provider: str,
    operation: str = "",
    status: int = 200,
    units: float = 0.0,
    unit_type: str = "",
    model: str = "",
    input_tokens: int = 0,
    cached_input_tokens: int = 0,
    cache_write_tokens: int = 0,
    output_tokens: int = 0,
    reasoning_tokens: int = 0,
    total_tokens: int = 0,
    service_tier: str = "",
    cost_usd: float | None = None,
    latency_ms: int = 0,
    area: str = "",
    service: str = "",
    event_key: str = "",
    **context: object,
) -> None:
    """Queue one paid-API call for the observability hub. Never raises."""
    if not ENABLED:
        return
    try:
        fields = current_usage_context()
        fields.update({key: _text(value) for key, value in context.items() if key in CONTEXT_FIELDS and _text(value)})
        event: dict[str, Any] = {
            "event_key": _text(event_key, 160) or f"{provider}:{uuid.uuid4()}",
            "ts": datetime.now(timezone.utc).isoformat(),
            "area": _text(area) or DEFAULT_AREA,
            "service": _text(service) or DEFAULT_SERVICE,
            "provider": _text(provider, 64),
            "operation": _text(operation, 64),
            "status": int(status),
            "units": float(units),
            "unit_type": _text(unit_type, 32),
            "model": _text(model, 80),
            "input_tokens": int(input_tokens),
            "cached_input_tokens": int(cached_input_tokens),
            "cache_write_tokens": int(cache_write_tokens),
            "output_tokens": int(output_tokens),
            "reasoning_tokens": int(reasoning_tokens),
            "total_tokens": int(total_tokens),
            "service_tier": _text(service_tier, 32) or "default",
            "latency_ms": int(latency_ms),
            **fields,
        }
        if cost_usd is not None:
            event["cost_usd"] = float(cost_usd)
        _QUEUE.put_nowait(event)
        _ensure_worker()
    except Exception:
        # Usage reporting is best-effort by contract.
        pass


def flush(timeout: float = 3.0) -> None:
    if _WORKER is None or not _WORKER.is_alive():
        return
    waiter = threading.Thread(target=_QUEUE.join, daemon=True)
    waiter.start()
    waiter.join(timeout)


atexit.register(flush)

__all__ = [
    "report_api_usage",
    "usage_context",
    "set_usage_context",
    "reset_usage_context",
    "bind_usage_context",
    "copy_usage_context",
    "current_usage_context",
    "flush",
]
