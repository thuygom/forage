"""Automatic paid-API cost instrumentation.

Importing this module patches the HTTP paths that reach billable providers, so
a call site does not have to be found and edited to be counted. New code that
calls OpenAI (or any registered provider) is measured the day it ships.

    import workspace_usage_auto  # noqa: F401  -- one line at service startup

What is patched, and what each layer can actually see:

  openai SDK     responses / chat.completions / embeddings, sync and async.
                 Full token accounting; this is the accurate layer.
  requests       Session.request to a registered host. Body is buffered by the
                 library, so tokens are read back without disturbing the caller.
  httpx          Client.send / AsyncClient.send, same deal, non-streaming only.
  urllib         urlopen to a registered host. Counts the call; for TypeSafe
                 Jev JSON responses, reads usage while passing bytes through.

Deliberately visible, not clever:

  - `WORKSPACE_USAGE_DISABLED=1` turns the whole thing off, including this.
  - `WORKSPACE_USAGE_AUTOPATCH=0` keeps manual reporting but installs no patches.
  - `install()` is idempotent and reports what it patched through
    `workspace_usage_autopatch_installed`, so the dashboard shows which services
    are actually covered rather than assumed to be.

Nothing here changes a request, a response, or an exception. A failure to
measure is swallowed; a failure in the caller's own call is re-raised untouched.
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import os
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Mapping

# Vendored beside workspace_usage.py, which may sit inside a package (core/,
# a package directory) or flat next to the app module.
try:  # package layout
    from .workspace_usage import ENABLED, ENDPOINT, report_api_usage
except ImportError:  # flat layout
    from workspace_usage import ENABLED, ENDPOINT, report_api_usage

AUTOPATCH = os.getenv("WORKSPACE_USAGE_AUTOPATCH", "1").strip().lower() not in {"0", "false", "no", "off"}
# Providers a service already reports by hand. Auto-patch must stay off for
# these or the same call is counted twice and the cost figures double. A
# manually instrumented service sets, e.g., WORKSPACE_USAGE_AUTOPATCH_SKIP=openai
# so it still auto-catches any NEW provider it starts calling.
SKIP_PROVIDERS = {"serper", "firecrawl", "watercrawl", "apify", "naver", "youtube"} | {
    part.strip().lower()
    for part in os.getenv("WORKSPACE_USAGE_AUTOPATCH_SKIP", "").replace(";", ",").split(",")
    if part.strip()
}
PROVIDERS_URL = os.getenv(
    "WORKSPACE_USAGE_PROVIDERS_URL",
    ENDPOINT.rsplit("/usage/", 1)[0] + "/usage/providers",
)
PROVIDERS_TIMEOUT = float(os.getenv("WORKSPACE_USAGE_PROVIDERS_TIMEOUT", "2"))

# Fallback only. The hub serves the authoritative map from config/api_pricing.json
# so adding a provider stays a config change instead of a re-vendor of every service.
DEFAULT_HOSTS: dict[str, str] = {
    "api.openai.com": "openai",
    "api.anthropic.com": "anthropic",
    "api.deepseek.com": "deepseek",
    "api.moonshot.cn": "moonshot",
    "api.elevenlabs.io": "elevenlabs",
    "google.serper.dev": "serper",
    "api.firecrawl.dev": "firecrawl",
    "api.apify.com": "apify",
    "openapi.naver.com": "naver",
    "www.googleapis.com": "youtube",
    "youtube.googleapis.com": "youtube",
    "api.typesafe.ai": "jev",
}

# Anything not resolvable to a public provider is on-box inference: real GPU
# cost, no invoice. Tracked separately so it is never mistaken for spend.
LOCAL_PROVIDER = "vllm_local"

# An SDK call is one billable request, but the SDK issues it over httpx, which
# is patched too. Without this guard every OpenAI call is counted twice and the
# cost figures come out doubled. The SDK layer wins because it is the only one
# that sees retries as a single logical call.
_IN_SDK_CALL: contextvars.ContextVar[bool] = contextvars.ContextVar("workspace_usage_in_sdk_call", default=False)


@contextlib.contextmanager
def _sdk_call():
    token = _IN_SDK_CALL.set(True)
    try:
        yield
    finally:
        _IN_SDK_CALL.reset(token)


def _transport_suppressed() -> bool:
    return _IN_SDK_CALL.get()


_HOSTS: dict[str, str] = dict(DEFAULT_HOSTS)
_INSTALLED: dict[str, bool] = {}
_AREA = os.getenv("WORKSPACE_USAGE_AREA", "agent")
_SERVICE = os.getenv("WORKSPACE_USAGE_SERVICE", "unknown")


def refresh_hosts() -> dict[str, str]:
    """Pull the host->provider map from the hub, keeping defaults on failure."""
    try:
        with urllib.request.urlopen(PROVIDERS_URL, timeout=PROVIDERS_TIMEOUT) as response:
            payload = json.loads(response.read(200_000).decode("utf-8"))
        hosts = payload.get("hosts")
        if isinstance(hosts, dict) and hosts:
            _HOSTS.clear()
            _HOSTS.update({str(k).lower(): str(v) for k, v in hosts.items()})
    except Exception:
        pass
    return dict(_HOSTS)


def provider_for_host(host: str) -> str | None:
    host = str(host or "").split(":", 1)[0].lower()
    if not host:
        return None
    if host in _HOSTS:
        provider = _HOSTS[host]
    elif host in {"localhost", "127.0.0.1", "0.0.0.0", "::1"} or host.startswith("vllm") or "vllm" in host:
        # A base_url pointed at a sidecar or localhost is on-box inference.
        provider = LOCAL_PROVIDER
    else:
        return None
    # A provider the service already reports by hand is not auto-counted, so the
    # cost is recorded exactly once.
    return None if provider in SKIP_PROVIDERS else provider


def provider_for_url(url: object) -> str | None:
    try:
        return provider_for_host(urllib.parse.urlsplit(str(url)).hostname or "")
    except ValueError:
        return None


def _operation_for_path(path: str) -> str:
    path = str(path or "")
    for marker, operation in (
        ("/responses", "responses"),
        ("/chat/completions", "chat_completions"),
        ("/embeddings", "embeddings"),
        ("/speech-to-text", "speech_to_text"),
        ("/text-to-speech", "text_to_speech"),
        ("/audio/transcriptions", "transcriptions"),
        ("/messages", "messages"),
    ):
        if marker in path:
            return operation
    return path.rsplit("/", 1)[-1][:64] or "request"


def _int(value: object) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _tokens_from_usage(usage: object) -> dict[str, int]:
    """Normalize a usage object or dict from any provider shape."""
    if usage is None:
        return {}

    def pick(*names: str) -> int:
        for name in names:
            if isinstance(usage, Mapping):
                if name in usage:
                    return _int(usage[name])
            elif hasattr(usage, name):
                return _int(getattr(usage, name))
        return 0

    def nested(group: str, name: str) -> int:
        child = usage.get(group) if isinstance(usage, Mapping) else getattr(usage, group, None)
        if child is None:
            return 0
        if isinstance(child, Mapping):
            return _int(child.get(name))
        return _int(getattr(child, name, 0))

    tokens = {
        "input_tokens": pick("input_tokens", "prompt_tokens"),
        "output_tokens": pick("output_tokens", "completion_tokens"),
        "total_tokens": pick("total_tokens"),
        "cached_input_tokens": pick("cached_input_tokens") or nested("input_tokens_details", "cached_tokens")
        or nested("prompt_tokens_details", "cached_tokens"),
        "cache_write_tokens": pick("cache_write_tokens", "cache_write_input_tokens")
        or nested("input_tokens_details", "cache_write_tokens")
        or nested("input_tokens_details", "cache_creation_tokens"),
        "reasoning_tokens": pick("reasoning_tokens") or nested("output_tokens_details", "reasoning_tokens")
        or nested("completion_tokens_details", "reasoning_tokens"),
    }
    if not tokens["total_tokens"]:
        tokens["total_tokens"] = tokens["input_tokens"] + tokens["output_tokens"]
    return tokens


def _model_of(response: object, fallback: object = "") -> str:
    model = getattr(response, "model", None)
    if not model and isinstance(response, Mapping):
        model = response.get("model")
    return str(model or fallback or "")


def _status_of(exc: BaseException) -> int:
    for attribute in ("status_code", "status"):
        value = getattr(exc, attribute, None)
        if isinstance(value, int):
            return value
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    return status if isinstance(status, int) else 0


def _emit(
    provider: str,
    operation: str,
    status: int,
    started: float,
    *,
    model: str = "",
    usage: object = None,
    units: float | None = None,
    unit_type: str = "",
    source: str = "autopatch",
) -> None:
    tokens = _tokens_from_usage(usage)
    kwargs: dict[str, Any] = {
        "provider": provider,
        "operation": operation,
        "status": status,
        "model": model,
        "latency_ms": int((time.perf_counter() - started) * 1000),
        "area": _AREA,
        "service": _SERVICE,
        "source": source,
        "purpose": operation,
        **tokens,
    }
    if units is not None:
        kwargs["units"] = units
        kwargs["unit_type"] = unit_type or "calls"
    if provider == LOCAL_PROVIDER:
        # On-box inference is never billed, whatever the model name suggests.
        kwargs["cost_usd"] = 0.0
    report_api_usage(**kwargs)


# --------------------------------------------------------------------------- openai SDK


def _client_provider(instance: object) -> str | None:
    client = getattr(instance, "_client", None)
    resolved = provider_for_url(getattr(client, "base_url", ""))
    if resolved is not None:
        return resolved
    # base_url did not resolve to a known host: assume the default OpenAI
    # endpoint, unless the service reports OpenAI by hand.
    return None if "openai" in SKIP_PROVIDERS else "openai"


def _patch_openai() -> bool:
    try:
        import openai  # noqa: F401
        from openai.resources.chat import completions as chat_completions
        from openai.resources import embeddings as embeddings_module
    except Exception:
        return False

    try:
        from openai.resources import responses as responses_module
    except Exception:
        responses_module = None

    targets: list[tuple[type, str, str, bool]] = [
        (chat_completions.Completions, "create", "chat_completions", False),
        (chat_completions.AsyncCompletions, "create", "chat_completions", True),
        (embeddings_module.Embeddings, "create", "embeddings", False),
        (embeddings_module.AsyncEmbeddings, "create", "embeddings", True),
    ]
    if responses_module is not None:
        targets += [
            (responses_module.Responses, "create", "responses", False),
            (responses_module.AsyncResponses, "create", "responses", True),
        ]

    patched = False
    for owner, attribute, operation, is_async in targets:
        original = getattr(owner, attribute, None)
        if original is None or getattr(original, "_workspace_usage_patched", False):
            continue

        if is_async:

            async def wrapper(self, *args, __original=original, __operation=operation, **kwargs):
                provider = _client_provider(self)
                if provider is None:  # reported by hand; do not double-count
                    return await __original(self, *args, **kwargs)
                started = time.perf_counter()
                try:
                    with _sdk_call():
                        response = await __original(self, *args, **kwargs)
                except BaseException as exc:
                    _emit(provider, __operation, _status_of(exc), started, model=str(kwargs.get("model") or ""))
                    raise
                _emit(
                    provider,
                    __operation,
                    200,
                    started,
                    model=_model_of(response, kwargs.get("model")),
                    usage=getattr(response, "usage", None),
                )
                return response

        else:

            def wrapper(self, *args, __original=original, __operation=operation, **kwargs):
                provider = _client_provider(self)
                if provider is None:  # reported by hand; do not double-count
                    return __original(self, *args, **kwargs)
                started = time.perf_counter()
                try:
                    with _sdk_call():
                        response = __original(self, *args, **kwargs)
                except BaseException as exc:
                    _emit(provider, __operation, _status_of(exc), started, model=str(kwargs.get("model") or ""))
                    raise
                _emit(
                    provider,
                    __operation,
                    200,
                    started,
                    model=_model_of(response, kwargs.get("model")),
                    usage=getattr(response, "usage", None),
                )
                return response

        wrapper._workspace_usage_patched = True  # type: ignore[attr-defined]
        wrapper.__name__ = getattr(original, "__name__", attribute)
        wrapper.__doc__ = getattr(original, "__doc__", None)
        setattr(owner, attribute, wrapper)
        patched = True
    return patched


# --------------------------------------------------------------------------- requests


def _json_usage(read_body) -> tuple[object, str]:
    """Usage and model off an already-buffered JSON body, or (None, "")."""
    try:
        payload = read_body()
    except Exception:
        return None, ""
    if not isinstance(payload, Mapping):
        return None, ""
    return payload.get("usage"), str(payload.get("model") or "")


def _patch_requests() -> bool:
    try:
        import requests
    except Exception:
        return False
    original = getattr(requests.Session, "request", None)
    if original is None or getattr(original, "_workspace_usage_patched", False):
        return False

    def wrapper(self, method, url, *args, __original=original, **kwargs):
        provider = None if _transport_suppressed() else provider_for_url(url)
        if provider is None:
            return __original(self, method, url, *args, **kwargs)
        operation = _operation_for_path(urllib.parse.urlsplit(str(url)).path)
        started = time.perf_counter()
        try:
            response = __original(self, method, url, *args, **kwargs)
        except BaseException as exc:
            _emit(provider, operation, _status_of(exc), started, units=1)
            raise
        # requests buffers non-streamed bodies, so reading JSON here is free and
        # leaves response.text/.json() intact for the caller.
        usage, model = (None, "")
        if not kwargs.get("stream"):
            usage, model = _json_usage(response.json)
        _emit(provider, operation, int(response.status_code), started, model=model, usage=usage,
              units=None if usage else 1)
        return response

    wrapper._workspace_usage_patched = True  # type: ignore[attr-defined]
    requests.Session.request = wrapper  # type: ignore[assignment]
    return True


# --------------------------------------------------------------------------- httpx


def _patch_httpx() -> bool:
    try:
        import httpx
    except Exception:
        return False

    patched = False
    for owner, is_async in ((httpx.Client, False), (httpx.AsyncClient, True)):
        original = getattr(owner, "send", None)
        if original is None or getattr(original, "_workspace_usage_patched", False):
            continue

        if is_async:

            async def wrapper(self, request, *args, __original=original, **kwargs):
                provider = None if _transport_suppressed() else provider_for_host(request.url.host)
                if provider is None:
                    return await __original(self, request, *args, **kwargs)
                operation = _operation_for_path(request.url.path)
                started = time.perf_counter()
                try:
                    response = await __original(self, request, *args, **kwargs)
                except BaseException as exc:
                    _emit(provider, operation, _status_of(exc), started, units=1)
                    raise
                usage, model = (None, "")
                if not kwargs.get("stream"):
                    usage, model = _json_usage(response.json)
                _emit(provider, operation, int(response.status_code), started, model=model, usage=usage,
                      units=None if usage else 1)
                return response

        else:

            def wrapper(self, request, *args, __original=original, **kwargs):
                provider = None if _transport_suppressed() else provider_for_host(request.url.host)
                if provider is None:
                    return __original(self, request, *args, **kwargs)
                operation = _operation_for_path(request.url.path)
                started = time.perf_counter()
                try:
                    response = __original(self, request, *args, **kwargs)
                except BaseException as exc:
                    _emit(provider, operation, _status_of(exc), started, units=1)
                    raise
                usage, model = (None, "")
                if not kwargs.get("stream"):
                    usage, model = _json_usage(response.json)
                _emit(provider, operation, int(response.status_code), started, model=model, usage=usage,
                      units=None if usage else 1)
                return response

        wrapper._workspace_usage_patched = True  # type: ignore[attr-defined]
        owner.send = wrapper  # type: ignore[assignment]
        patched = True
    return patched


# --------------------------------------------------------------------------- urllib


class _UsageResponseProxy:
    """Capture a TypeSafe JSON usage body while leaving reads to its caller."""

    def __init__(self, response, operation: str, started: float, model: str = "", provider: str = "jev") -> None:
        self._response = response
        self._provider = provider
        self._operation = operation
        self._started = started
        self._fallback_model = model
        self._chunks: list[bytes] = []
        self._reported = False

    def read(self, size: int = -1):
        data = self._response.read(size)
        if isinstance(data, (bytes, bytearray)):
            self._chunks.append(bytes(data))
        if size is None or size < 0 or not data:
            self._report()
        return data

    def _report(self) -> None:
        if self._reported:
            return
        self._reported = True
        payload: Mapping[str, Any] = {}
        try:
            value = json.loads(b"".join(self._chunks).decode("utf-8"))
            if isinstance(value, Mapping):
                payload = value
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass
        usage = payload.get("usage")
        tokens = _tokens_from_usage(usage)
        has_token_usage = any(tokens.get(key, 0) for key in (
            "input_tokens", "cached_input_tokens", "cache_write_tokens", "output_tokens",
        ))
        _emit(
            self._provider,
            self._operation,
            int(getattr(self._response, "status", 0) or 0),
            self._started,
            model=str(payload.get("model") or self._fallback_model),
            usage=usage,
            units=float(tokens.get("input_tokens", 0)) if has_token_usage else 1,
            unit_type="tokens" if has_token_usage else "calls",
        )

    def close(self):
        self._report()
        return self._response.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()
        return False

    def __getattr__(self, name: str):
        return getattr(self._response, name)


def _patch_urllib() -> bool:
    original = getattr(urllib.request.OpenerDirector, "open", None)
    if original is None or getattr(original, "_workspace_usage_patched", False):
        return False

    def wrapper(self, fullurl, *args, __original=original, **kwargs):
        url = getattr(fullurl, "full_url", fullurl)
        provider = None if _transport_suppressed() else provider_for_url(url)
        if provider is None:
            return __original(self, fullurl, *args, **kwargs)
        operation = _operation_for_path(urllib.parse.urlsplit(str(url)).path)
        started = time.perf_counter()
        try:
            response = __original(self, fullurl, *args, **kwargs)
        except BaseException as exc:
            _emit(provider, operation, _status_of(exc), started, units=1)
            raise
        if provider in {"jev", "openai"}:
            fallback_model = ""
            try:
                request_data = getattr(fullurl, "data", None)
                request_payload = json.loads(request_data.decode("utf-8")) if request_data else {}
                if isinstance(request_payload, Mapping):
                    fallback_model = str(request_payload.get("model") or "")
            except (AttributeError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
                pass
            return _UsageResponseProxy(response, operation, started, fallback_model, provider)
        # The body is a live stream owned by the caller. Counting the call is
        # all this layer can honestly do; token counts come from the SDK patch
        # or from explicit report_api_usage at the call site.
        _emit(provider, operation, int(getattr(response, "status", 0) or 0), started, units=1)
        return response

    wrapper._workspace_usage_patched = True  # type: ignore[attr-defined]
    urllib.request.OpenerDirector.open = wrapper  # type: ignore[assignment]
    return True


# --------------------------------------------------------------------------- install


def install(area: str = "", service: str = "") -> dict[str, bool]:
    """Patch every reachable HTTP layer. Idempotent, never raises."""
    global _AREA, _SERVICE
    if area:
        _AREA = area
    if service:
        _SERVICE = service
    if not ENABLED or not AUTOPATCH or _INSTALLED:
        return dict(_INSTALLED)
    try:
        refresh_hosts()
    except Exception:
        pass
    for name, patcher in (
        ("openai", _patch_openai),
        ("requests", _patch_requests),
        ("httpx", _patch_httpx),
        ("urllib", _patch_urllib),
    ):
        try:
            _INSTALLED[name] = bool(patcher())
        except Exception:
            _INSTALLED[name] = False
    threading.Thread(target=_announce_coverage, name="workspace-usage-coverage", daemon=True).start()
    return dict(_INSTALLED)


def _announce_coverage() -> None:
    """Tell the hub which layers were patched, so coverage is visible.

    Without this, a service whose patch silently failed to install looks exactly
    like one that simply made no paid calls. An audit needs to tell those apart.
    """
    while True:
        try:
            url = ENDPOINT.rsplit("/usage/", 1)[0] + "/usage/autopatch"
            body = json.dumps({"area": _AREA, "service": _SERVICE, "patches": _INSTALLED}).encode("utf-8")
            request = urllib.request.Request(
                url, data=body, headers={"Content-Type": "application/json"}, method="POST"
            )
            with urllib.request.urlopen(request, timeout=PROVIDERS_TIMEOUT) as response:
                response.read(1024)
        except Exception:
            pass
        time.sleep(60)


def installed() -> dict[str, bool]:
    return dict(_INSTALLED)


if ENABLED and AUTOPATCH:
    install()

__all__ = ["install", "installed", "refresh_hosts", "provider_for_url", "provider_for_host"]
