from __future__ import annotations

import os
from dataclasses import dataclass, field

from . import jev_client
from .crawlers import create_crawler
from .schema import CrawlResult, EvidenceRecord
from .search import create_search_client

JEV_PRUNE_MAX_RESULTS = 50


def _jev_prune_enabled() -> bool:
    return os.getenv("WEB_SEARCH_JEV_PRUNE", "").strip().lower() in {"1", "true", "on", "yes"}


def _jev_keep_flags(query: str, items: list[tuple[str, str, str]]) -> list[bool] | None:
    """One typed decision call, one probability per (title, url, snippet) result against the query.

    Returns a keep flag per item, or None on any failure so callers keep the
    original list (fail-open). WEB_SEARCH_JEV_THRESHOLD defaults to 0.3 —
    keep-biased, only clearly-irrelevant hits are dropped.
    """
    client = jev_client.default_client()
    if not client.available or not items or len(items) > JEV_PRUNE_MAX_RESULTS:
        return None
    threshold = float(os.getenv("WEB_SEARCH_JEV_THRESHOLD", "0.3") or 0.3)
    state = {
        "query": query,
        "results": [
            {"index": index, "title": title, "url": url, "snippet": snippet}
            for index, (title, url, snippet) in enumerate(items)
        ],
    }
    questions = {
        f"r{index}": {
            "type": "noul",
            "instructions": (
                f"results[{index}]가 query에 대한 관련 증거일 가능성이 있는가. "
                "주제가 엇갈리거나 같은 이름의 다른 대상이면 no."
            ),
        }
        for index in range(len(items))
    }
    try:
        answers = client.ask(state, questions)
    except jev_client.JevError:
        return None
    flags = []
    for index in range(len(items)):
        answer = answers.get(f"r{index}") or {}
        prob = answer.get("noul")
        flags.append(not (isinstance(prob, (int, float)) and prob < threshold))
    return flags


def _jev_prune(query: str, records: list[EvidenceRecord]) -> tuple[list[EvidenceRecord], list[EvidenceRecord]]:
    """Drop clearly-irrelevant search hits before crawling via one typed decision call.

    Opt-in via WEB_SEARCH_JEV_PRUNE; any failure returns the input untouched.
    """
    flags = _jev_keep_flags(
        query, [(record.title, record.url, record.snippet) for record in records])
    if flags is None:
        return records, []
    kept = [record for record, keep in zip(records, flags) if keep]
    pruned = [record for record, keep in zip(records, flags) if not keep]
    return kept, pruned


@dataclass(slots=True)
class EnrichmentResult:
    query: str
    provider: str
    crawler: str
    search_results: list[EvidenceRecord] = field(default_factory=list)
    crawl_results: list[CrawlResult] = field(default_factory=list)
    pruned_search_results: list[EvidenceRecord] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "query": self.query,
            "provider": self.provider,
            "crawler": self.crawler,
            "search_results": [record.to_dict() for record in self.search_results],
            "crawl_results": [result.to_dict() for result in self.crawl_results],
            "crawl_evidence": [result.to_evidence(query=self.query).to_dict() for result in self.crawl_results],
            "pruned_search_results": [record.to_dict() for record in self.pruned_search_results],
        }


def search_and_crawl(
    query: str,
    *,
    provider: str,
    limit: int = 5,
    crawler_name: str = "auto",
    query_intent: str | None = None,
    respect_robots: bool = True,
    allow_selenium_fallback: bool = False,
    base_delay_seconds: float = 2.0,
    government_delay_seconds: float = 10.0,
    stagehand_instruction: str | None = None,
) -> EnrichmentResult:
    search_client = create_search_client(provider)
    crawler = create_crawler(
        crawler_name,
        respect_robots=respect_robots,
        allow_selenium_fallback=allow_selenium_fallback,
        base_delay_seconds=base_delay_seconds,
        government_delay_seconds=government_delay_seconds,
        stagehand_instruction=stagehand_instruction,
    )
    search_results = search_client.search(query, limit=limit, query_intent=query_intent)
    pruned_results: list[EvidenceRecord] = []
    if _jev_prune_enabled():
        search_results, pruned_results = _jev_prune(query, search_results)
    crawl_results: list[CrawlResult] = []
    seen: set[str] = set()
    for record in search_results:
        if record.canonical_url in seen:
            continue
        seen.add(record.canonical_url)
        crawl_results.append(crawler.crawl(record.url))
    return EnrichmentResult(
        query=query,
        provider=provider,
        crawler=crawler_name,
        search_results=search_results,
        crawl_results=crawl_results,
        pruned_search_results=pruned_results,
    )
