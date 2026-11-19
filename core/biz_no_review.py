"""Bounded tool decisions over typed evidence, never scraped text or new numbers."""
from __future__ import annotations

import json
import math
import os
import re
import time
from typing import Any

import httpx

from .decision_client import _load_api_key
from .workspace_usage import report_api_usage

MODEL = "gpt-6-luna"
MAX_REQUEST_BYTES = 12_000
MAX_OUTPUT_TOKENS = 512
MAX_CALLS = 2
BUDGET_KRW = 30.0
# 2026-10-27 Standard prices. Include input cache-write pricing conservatively.
INPUT_USD_PER_MILLION = 0.125
OUTPUT_USD_PER_MILLION = 0.50
SERPER_RESERVE_USD = 0.004  # Finder has at most 3 initial + 1 fallback query.
SOURCE_TYPES = {"official_registry", "official_domain", "official_document", "directory", "web"}
INSTRUCTIONS = """You control a bounded Korean business-number lookup workflow.
Input contains typed facts computed by deterministic tools, not web documents.
Choose exactly one allowed tool. Never generate a business number, URL or search query.
For routing: search_bizno_directory is a remaining independent lookup when no validated
candidate exists. Choose finish_search if no useful lookup remains.
For review: recommend_candidate only if the cited sources bind that candidate's number
to the target company. Check registry/name, company-domain, dedicated directory identity,
phone and address signals. A checksum only validates numeric form, never company identity.
Context-only mentions and a site's own operator number are insufficient. Conflicting
strong identifiers or unsupported identity require abstain. Recommendation means manual
review only; deterministic cross-source rules alone may grant automatic acceptance."""


def new_budget() -> dict[str, Any]:
    try:
        fx = float(os.getenv("WEB_SEARCH_BIZNO_USD_KRW", "1800"))
        if not math.isfinite(fx):
            raise ValueError("invalid exchange rate")
        fx = max(1800.0, fx)
    except ValueError:
        fx = 0.0
    return {"budget_krw": BUDGET_KRW, "usd_krw": fx, "calls": 0,
            "search_reserve_usd": SERPER_RESERVE_USD, "llm_reserved_usd": 0.0}


def _tool(name: str, description: str, properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "function", "name": name, "description": description, "strict": True,
            "parameters": {"type": "object", "properties": properties,
                           "required": list(properties), "additionalProperties": False}}


def _decide(facts: dict[str, Any], tools: list[dict[str, Any]], budget: dict[str, Any], *,
            instructions: str | None = None, effort: str = "none", max_output_tokens: int = MAX_OUTPUT_TOKENS,
            purpose: str = "bizno_tool_decision") -> dict[str, Any]:
    result: dict[str, Any] = {"model": MODEL, "status": "skipped", "calls": 0}
    if os.getenv("WEB_SEARCH_BIZNO_LLM_DISABLED", "").lower() in {"1", "true", "yes"}:
        return {**result, "reason": "disabled"}
    key = _load_api_key()
    if not key:
        return {**result, "reason": "missing_key"}
    body = {"model": MODEL, "instructions": instructions or INSTRUCTIONS, "input": json.dumps(facts),
            "tools": tools, "tool_choice": "required", "parallel_tool_calls": False,
            "store": False, "reasoning": {"effort": effort}, "service_tier": "default",
            "max_output_tokens": max_output_tokens}
    encoded = json.dumps(body).encode("utf-8")
    # UTF-8 bytes bound text tokens conservatively, plus framing-token allowance.
    reserve = ((len(encoded) + 1024) * INPUT_USD_PER_MILLION + max_output_tokens * OUTPUT_USD_PER_MILLION) / 1_000_000
    ceiling = (SERPER_RESERVE_USD + budget["llm_reserved_usd"] + reserve) * budget["usd_krw"] * 1.1
    if not budget["usd_krw"] or len(encoded) > MAX_REQUEST_BYTES or budget["calls"] >= MAX_CALLS or ceiling > BUDGET_KRW:
        return {**result, "reason": "budget_limit"}
    # Keep the full reservation even on timeout: remote work may still be billed.
    budget["calls"] += 1
    budget["llm_reserved_usd"] += reserve
    budget["estimated_total_ceiling_krw"] = round(ceiling, 4)
    result["calls"] = 1
    started = time.monotonic()
    usage: dict[str, int] = {}
    http_status = 0
    try:
        with httpx.Client(timeout=12.0, transport=httpx.HTTPTransport(retries=0)) as client:
            response = client.post("https://api.openai.com/v1/responses", content=encoded,
                                   headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        http_status = response.status_code
        response.raise_for_status()
        data = response.json()
        raw_usage = data.get("usage")
        usage = {k: v for k, v in (raw_usage.items() if isinstance(raw_usage, dict) else [])
                 if k in {"input_tokens", "output_tokens", "total_tokens"} and type(v) is int and v >= 0}
        result["usage"] = usage
        result["estimated_llm_cost_usd"] = round((usage.get("input_tokens", 0) * INPUT_USD_PER_MILLION + usage.get("output_tokens", 0) * OUTPUT_USD_PER_MILLION) / 1_000_000, 8)
        calls = [item for item in data.get("output", []) if item.get("type") == "function_call"]
        if data.get("status") != "completed" or not str(data.get("model", "")).startswith(MODEL) or len(calls) != 1:
            raise ValueError("incomplete or invalid tool call")
        call = calls[0]
        if call.get("name") not in {tool["name"] for tool in tools}:
            raise ValueError("unknown tool")
        arguments = json.loads(call["arguments"])
        if not isinstance(arguments, dict):
            raise ValueError("invalid arguments")
        result.update(status="completed", tool=call["name"], arguments=arguments)
    except Exception as exc:
        result.update(status="error", reason=type(exc).__name__)
    finally:
        result["elapsed_seconds"] = round(time.monotonic() - started, 3)
        report_api_usage(provider="openai", operation="responses", model=MODEL, status=http_status,
                         input_tokens=usage.get("input_tokens", 0), output_tokens=usage.get("output_tokens", 0),
                         total_tokens=usage.get("total_tokens", 0), service_tier="default",
                         latency_ms=int(result["elapsed_seconds"] * 1000), purpose=purpose)
    return result


def choose_next_tool(*, result_count: int, has_alias: bool, registry_matched: bool,
                     budget: dict[str, Any]) -> dict[str, Any]:
    result = _decide({"stage": "routing", "validated_candidates": 0,
                      "search_result_count": int(result_count), "alias_extracted": bool(has_alias),
                      "registry_matched": bool(registry_matched), "directory_lookup_remaining": True},
                     [_tool("search_bizno_directory", "Run one predefined Bizno directory search.", {}),
                      _tool("finish_search", "Stop without inventing a candidate.", {})], budget)
    if result.get("status") == "completed" and result.get("arguments") != {}:
        result.update(status="error", reason="invalid_arguments")
    # Existing deterministic fallback stays available when AI is unavailable.
    result["selected_tool"] = result.get("tool") if result["status"] == "completed" else "search_bizno_directory"
    result.pop("arguments", None)
    return result


def review_candidates(candidates: list[dict[str, Any]], budget: dict[str, Any]) -> dict[str, Any]:
    from .biz_no_finder import valid_business_number

    if not 1 <= len(candidates) <= 6:
        return {"status": "skipped", "reason": "candidate_limit", "calls": 0}
    facts = []
    sources_by_id = {}
    for index, candidate in enumerate(candidates):
        sources = []
        # All sources are summarized; over-size input is skipped, never silently truncated.
        for offset, source in enumerate(candidate["sources"]):
            sid = f"c{index}s{offset}"
            category = source.get("category")
            category = category if category in SOURCE_TYPES else "unknown"
            binding = source.get("identity_binding")
            registry_bound = category == "official_registry" and bool(source.get("company_name_match"))
            bound = registry_bound or binding in {"company_domain", "directory_entity_page"}
            sources_by_id[sid] = (index, source, bound)
            kinds = source.get("evidence") or []
            sources.append({"id": sid, "category": category, "identity_bound": bound,
                            "registration_label": "business_number_label" in kinds,
                            "directory_number_url": "business_directory_url" in kinds,
                            **{key: bool(source.get(key)) for key in ("company_name_match", "input_domain_match", "phone_or_fax_match", "strong_address_match")}})
        facts.append({"id": index, "checksum_valid": valid_business_number(candidate["business_registration_number"]), "sources": sources})
    result = _decide({"stage": "identity_review", "candidates": facts}, [
        _tool("recommend_candidate", "Recommend an existing candidate for human review only.", {
            "candidate_id": {"type": "integer", "enum": list(range(len(candidates)))},
            "source_ids": {"type": "array", "items": {"type": "string", "enum": list(sources_by_id)}}}),
        _tool("abstain", "Evidence does not support one company-bound candidate.", {
            "reason": {"type": "string", "enum": ["insufficient_evidence", "conflicting_evidence"]}})], budget)
    result["recommended_candidate"] = None
    if result["status"] == "completed":
        args = result.pop("arguments")
        try:
            if result["tool"] == "recommend_candidate":
                selected, ids = args.get("candidate_id"), args.get("source_ids")
                if set(args) != {"candidate_id", "source_ids"} or type(selected) is not int or selected not in range(len(candidates)) or not isinstance(ids, list) or not ids:
                    raise ValueError("invalid recommendation")
                if not facts[selected]["checksum_valid"] or any(not isinstance(sid, str) or sid not in sources_by_id or sources_by_id[sid][0] != selected for sid in ids):
                    raise ValueError("unverified candidate or sources")
                if not any(sources_by_id[sid][2] for sid in ids):
                    raise ValueError("context-only evidence")
                result.update(recommended_candidate=candidates[selected]["business_registration_number"],
                              source_urls=[sources_by_id[sid][1].get("url") for sid in ids], reason="identity_supported")
            elif set(args) != {"reason"} or args["reason"] not in {"insufficient_evidence", "conflicting_evidence"}:
                raise ValueError("invalid abstention")
            else:
                result.update(reason=args["reason"], source_urls=[])
        except (ValueError, TypeError, KeyError):
            result.update(status="error", reason="invalid_evidence", recommended_candidate=None)
    return result
