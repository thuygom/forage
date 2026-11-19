"""Forward billable provider calls to the workspace observability hub.

`core.usage.record_api_usage` already sees every external call this agent
makes, but it records them under crawler-level names (`crawler_firecrawl`,
`naver_news`, `serper_cache`, ...) in a local JSONL ledger with no identity and
no cost. This module is the one place that maps those names onto the billing
providers, works out how many billable units the call consumed, and ships the
event -- with the requesting user and account attached -- to the hub.

Only providers that actually cost money are forwarded. Local crawlers
(playwright, selenium, stealth browser) stay in the local ledger and in the
`web_search_agent_provider_*` metrics, where they belong.
"""
from __future__ import annotations

from typing import Mapping

from .workspace_usage import report_api_usage, usage_context  # noqa: F401  (re-exported)

AREA = "agent"
SERVICE = "web_search"

# local provider name -> (billing provider, operation, how to count billable units)
#   "units"   : the units the caller already declared (default 1 per call)
#   "results" : billed per returned item
#   "free"    : reached the provider but nothing is charged (cache hit)
PROVIDER_MAP: dict[str, tuple[str, str, str]] = {
    # Gateway crawler_* events describe the same operation, including cache
    # hits. Only the actual adapter events below represent external calls.
    "serper": ("serper", "search", "units"),
    "serper_cache": ("serper", "cache_hit", "free"),
    "firecrawl": ("firecrawl", "scrape", "units"),
    "firecrawl_search": ("firecrawl", "search", "firecrawl_search_credits"),
    "watercrawl": ("watercrawl", "scrape", "units"),
    "watercrawl_search": ("watercrawl", "search", "units"),
    "apify_linkedin": ("apify", "linkedin_profile", "results"),
    "apify_linkedin_profile_search": ("apify", "linkedin_search", "results"),
    "naver_web": ("naver", "web_search", "units"),
    "naver_news": ("naver", "news_search", "units"),
    "naver_book": ("naver", "book_search", "units"),
    "youtube": ("youtube", "search", "units"),
}


def billable(provider: str) -> tuple[str, str, str] | None:
    return PROVIDER_MAP.get(str(provider or "").strip().lower())


def report(event: Mapping[str, object]) -> None:
    """Ship one `record_api_usage` event to the hub, if it costs money."""
    if event.get("provider") == "stagehand":
        metadata = event.get("metadata") or {}
        if not metadata.get("llm_calls"):
            return
        model = str(metadata.get("model") or "")
        if not model.startswith("openai/"):
            return
        usage = metadata.get("llm_usage") or {}
        report_api_usage(
            provider="openai", operation="stagehand_extract", model=model.removeprefix("openai/"),
            input_tokens=int(usage.get("input_tokens") or 0), output_tokens=int(usage.get("output_tokens") or 0),
            cached_input_tokens=int(usage.get("cached_input_tokens") or 0), reasoning_tokens=int(usage.get("reasoning_tokens") or 0),
            total_tokens=int(usage.get("total_tokens") or 0),
            status=200 if event.get("ok") else 500, area=AREA, service=SERVICE,
            source="web_search_agent", purpose="stagehand_extract",
        )
        return
    mapped = billable(str(event.get("provider") or ""))
    if mapped is None:
        return
    provider, default_operation, unit_rule = mapped

    units = 0.0
    cost_usd: float | None = None
    if unit_rule == "free":
        # Served from cache: the provider was never called, so it is billed at
        # zero rather than left for the hub to price as a search.
        cost_usd = 0.0
    elif unit_rule == "results":
        units = float(event.get("result_count") or 0)
    elif unit_rule == "firecrawl_search_credits":
        result_count = max(0, int(event.get("result_count") or 0))
        units = float(2 * ((result_count + 9) // 10))
    else:
        units = float(event.get("units") or 1)

    metadata = event.get("metadata")
    metadata = metadata if isinstance(metadata, Mapping) else {}
    status = event.get("status_code")
    if status is None:
        status = 200 if event.get("ok") else 500

    report_api_usage(
        provider=provider,
        # The mapped name is the billing operation; the caller's finer-grained
        # operation stays in the local ledger and keeps label cardinality down.
        operation=default_operation,
        status=int(status),
        units=units,
        cost_usd=cost_usd,
        model=str(metadata.get("model") or ""),
        area=AREA,
        service=SERVICE,
        source="web_search_agent",
        purpose=str(event.get("operation") or default_operation),
    )
