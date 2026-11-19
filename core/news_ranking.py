"""Fuse complete provider/query rankings before any article selection."""
from collections.abc import Mapping, Sequence

from .utils import canonicalize_url

RRF_K = 60


def reciprocal_rank_fusion(
    rankings: Mapping[tuple[str, str], Sequence[Mapping[str, object]]],
) -> list[dict[str, object]]:
    records: dict[str, dict[str, object]] = {}
    scores: dict[str, float] = {}
    matches: dict[str, list[dict[str, object]]] = {}
    # Sorting source keys makes ties independent of worker completion order.
    for (provider, query), rows in sorted(rankings.items()):
        seen = set()
        for rank, row in enumerate(rows, 1):
            key = canonicalize_url(str(row.get("url") or ""))
            if not key or key in seen:
                continue
            seen.add(key)
            if key not in records or len(str(row.get("snippet") or "")) > len(str(records[key].get("snippet") or "")):
                records[key] = dict(row)
            scores[key] = scores.get(key, 0.0) + 1.0 / (RRF_K + rank)
            matches.setdefault(key, []).append({"provider": provider, "query": query, "rank": rank})
    ordered = sorted(records, key=lambda key: (-scores[key], min(m["rank"] for m in matches[key]), key))
    return [dict(records[key], search_ranking={"method": "rrf", "k": RRF_K,
                 "rank": rank, "score": scores[key], "matches": matches[key]})
            for rank, key in enumerate(ordered, 1)]
