from __future__ import annotations
from ..tool_runtime import instrument

import time
from typing import Any

from ..credentials import secret_for_env
from ..schema import EvidenceRecord
from ..usage import record_api_usage
from ..utils import strip_html
from .base import require_secret




def find_firecrawl_web_results(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        candidates = [
            (payload.get("data") or {}).get("web") if isinstance(payload.get("data"), dict) else None,
            payload.get("web"),
            payload.get("results"),
            payload.get("data"),
        ]
        for candidate in candidates:
            if isinstance(candidate, list):
                return [item for item in candidate if isinstance(item, dict)]
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    return []


class FirecrawlSearchClient:
    provider = "firecrawl_search"

    def __init__(self, *, timeout: float = 120) -> None:
        self.api_key = require_secret(secret_for_env("FIRECRAWL_API_KEY"), "FIRECRAWL_API_KEY")
        self.timeout = timeout

    @instrument("search.firecrawl", resource="io")
    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        start: int = 1,
        query_intent: str | None = None,
    ) -> list[EvidenceRecord]:
        started = time.monotonic()
        requested_limit = max(1, min(limit, 50))
        from ..firecrawl_budget import reserve_credits
        reserve_credits(2 * ((requested_limit + 9) // 10), "search")
        from ..search_manager import _request
        import httpx
        try:
            with httpx.Client(headers={"Authorization": "Bearer " + self.api_key},
                              trust_env=False, follow_redirects=False) as client:
                payload = _request(client, "POST", "/search", deadline=time.monotonic() + self.timeout,
                                   body={"query": query, "limit": requested_limit, "sources": ["web"]})
        except Exception as exc:
            record_api_usage(self.provider, "search", ok=False,
                metadata={"error_type": type(exc).__name__, "managed_service": "firecrawl"},
                search_audit={"query": query, "query_intent": query_intent,
                    "requested_limit": requested_limit, "start": start,
                    "duration_ms": round((time.monotonic() - started) * 1000)})
            raise

        web_results = find_firecrawl_web_results(payload)
        records = []
        for item in web_results:
            url = str(item.get("url") or item.get("link") or "").strip()
            if not url:
                continue
            records.append(
                EvidenceRecord.build(
                    source=self.provider,
                    source_type="search_engine_result",
                    title=strip_html(str(item.get("title") or item.get("name") or url)),
                    url=url,
                    snippet=strip_html(str(item.get("description") or item.get("snippet") or item.get("markdown") or ""))[:2000],
                    raw_payload_json=item,
                    published_at=item.get("publishedDate") or item.get("published_at"),
                    query=query,
                    query_intent=query_intent,
                    confidence=0.3,
                    confidence_reason="Firecrawl search metadata; check credits/retention before bulk use",
                )
            )
        record_api_usage(
            self.provider,
            "search",
            ok=True,
            result_count=len(records),
            metadata={"managed_service": "firecrawl"},
            search_audit={
                "query": query,
                "query_intent": query_intent,
                "requested_limit": requested_limit,
                "start": start,
                "result_urls": [record.url for record in records],
                "duration_ms": round((time.monotonic() - started) * 1000),
            },
        )
        return records
