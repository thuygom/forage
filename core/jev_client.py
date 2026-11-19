"""Jev (TypeSafe System One) compatibility transport, using the standard library.

One copy lives in each service that uses it; keep the file byte-identical so
fixes propagate by copying. Typed judgments only: ``noul`` (yes/no
probability), ``choice`` (one option from a fixed set), ``score`` (position on
an ordered scale). Jev cannot produce prose.

The default_client factory selects OpenAI Decisions unless an explicit Jev model
is configured; its adapter lives in decision_client.py. Direct JevClient
construction retains the following legacy configuration:
    JEV_API_KEY or TYPESAFE_API_KEY   bearer key, checked first
    JEV_API_KEY_FILE                  explicit path to a key file
    JEV_BASE_URL     default https://api.typesafe.ai/v1/systemone
    JEV_MODEL        default jev-latest
    JEV_TIMEOUT_SECONDS  default 10

Failures raise JevError — no silent retry. Callers decide the fallback
(usually the existing LLM/heuristic path). Probabilities near 0.5 mean
undecided; escalate rather than collapsing to a forced answer.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_BASE_URL = "https://api.typesafe.ai/v1/systemone"
DEFAULT_MODEL = "jev-latest"
DEFAULT_TIMEOUT = 10.0

KEY_FILE_CANDIDATES = (
    "key/jev.key",
)


class JevError(RuntimeError):
    pass


def _load_api_key() -> str:
    for var in ("JEV_API_KEY", "TYPESAFE_API_KEY"):
        key = os.getenv(var, "").strip()
        if key:
            return key
    explicit = os.getenv("JEV_API_KEY_FILE", "").strip()
    candidates = [explicit] if explicit else []
    candidates += [str(Path.cwd() / "key" / "jev.key"), *KEY_FILE_CANDIDATES]
    for path in candidates:
        try:
            with open(path, encoding="utf-8") as handle:
                key = handle.readline().strip()
            if key:
                return key
        except OSError:
            continue
    return ""


class JevClient:
    """Compatibility client for explicit Jev models."""

    provider = "jev"
    operation = "systemone"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        timeout: float | None = None,
    ) -> None:
        self.api_key = api_key if api_key is not None else _load_api_key()
        self.base_url = (base_url or os.getenv("JEV_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.model = model or os.getenv("JEV_MODEL") or DEFAULT_MODEL
        self.timeout = timeout or float(os.getenv("JEV_TIMEOUT_SECONDS", str(DEFAULT_TIMEOUT)))
        self.last_usage: dict[str, Any] = {}

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def ask(self, state: Any, questions: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """POST one System One call; returns the raw ``answers`` mapping.

        ``questions`` values are the wire shape: {"type": "noul",
        "instructions": ...}, {"type": "choice", "instructions": ...,
        "criteria": {option: description}}, {"type": "score",
        "instructions": ..., "criteria": [level, ...]}.
        """
        self.last_usage = {}
        if not self.api_key:
            raise JevError("no Jev API key")
        payload = json.dumps(
            {"model": self.model, "state": state, "questions": questions},
            ensure_ascii=False,
        ).encode("utf-8")
        request = urllib.request.Request(
            self.base_url,
            data=payload,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise JevError(f"systemone -> HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise JevError(f"systemone -> {type(exc).__name__}") from exc
        except json.JSONDecodeError as exc:
            raise JevError("systemone -> invalid JSON") from exc
        answers = body.get("answers")
        if not isinstance(answers, dict):
            raise JevError("systemone -> missing answers")
        usage = body.get("usage")
        self.last_usage = usage if isinstance(usage, dict) else {}
        return answers

    async def ask_async(self, state: Any, questions: dict[str, dict[str, Any]]) -> dict[str, Any]:
        return await asyncio.to_thread(self.ask, state, questions)

    async def noul_async(self, state: Any, instructions: str, *, name: str = "q") -> float:
        return await asyncio.to_thread(self.noul, state, instructions, name=name)

    async def choice_async(
        self,
        state: Any,
        instructions: str,
        criteria: dict[str, Any],
        *,
        name: str = "q",
    ) -> tuple[str | None, float | None]:
        return await asyncio.to_thread(
            self.choice, state, instructions, criteria, name=name
        )

    def noul(self, state: Any, instructions: str, *, name: str = "q") -> float:
        answers = self.ask(state, {name: {"type": "noul", "instructions": instructions}})
        answer = answers.get(name) or {}
        value = answer.get("noul")
        if not isinstance(value, (int, float)):
            raise JevError(f"{self.operation} -> missing noul probability")
        return float(value)

    def choice(
        self,
        state: Any,
        instructions: str,
        criteria: dict[str, Any],
        *,
        name: str = "q",
    ) -> tuple[str | None, float | None]:
        """Returns (selected option, confidence)."""
        answers = self.ask(
            state,
            {name: {"type": "choice", "instructions": instructions, "criteria": criteria}},
        )
        answer = answers.get(name) or {}
        value = answer.get("choice")
        confidence = answer.get("confidence")
        return (
            value if isinstance(value, str) else None,
            float(confidence) if isinstance(confidence, (int, float)) else None,
        )


_DEFAULT: "JevClient | None" = None


def default_client() -> JevClient:
    """Selected typed provider: OpenAI by default, Jev for an explicit Jev model."""
    global _DEFAULT
    if _DEFAULT is None:
        try:
            from .decision_client import create_client
        except ImportError:
            from decision_client import create_client
        _DEFAULT = create_client()
    client = copy.copy(_DEFAULT)
    client.last_usage = {}
    return client
