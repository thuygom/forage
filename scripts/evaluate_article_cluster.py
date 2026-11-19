#!/usr/bin/env python3
"""Evaluate ArticleCluster against a small, manually labelled JSON fixture.

The input deliberately contains the gold label beside each article.  The
label is removed before clustering so it cannot affect the prediction.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import sys
from typing import Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.article_cluster import MAX_ARTICLES, cluster_news_items  # noqa: E402


SCHEMA_VERSION = "article_cluster_eval/v1"
DEFAULT_GOLD_FIELD = "gold_event_id"


def _ratio(numerator: int, denominator: int) -> float:
    return round(numerator / denominator, 6) if denominator else 0.0


def pairwise_metrics(gold_labels: Sequence[str], predicted_labels: Sequence[str]) -> dict[str, float | int]:
    """Return pairwise same-event metrics for aligned article labels."""
    if len(gold_labels) != len(predicted_labels):
        raise ValueError("gold and predicted labels must have the same length")

    true_positive = false_positive = false_negative = true_negative = 0
    for left in range(len(gold_labels)):
        for right in range(left + 1, len(gold_labels)):
            gold_same = gold_labels[left] == gold_labels[right]
            predicted_same = predicted_labels[left] == predicted_labels[right]
            if gold_same and predicted_same:
                true_positive += 1
            elif not gold_same and predicted_same:
                false_positive += 1
            elif gold_same and not predicted_same:
                false_negative += 1
            else:
                true_negative += 1

    precision = _ratio(true_positive, true_positive + false_positive)
    recall = _ratio(true_positive, true_positive + false_negative)
    f1 = _ratio(2 * precision * recall, precision + recall) if precision + recall else 0.0
    return {
        "pair_count": len(gold_labels) * max(0, len(gold_labels) - 1) // 2,
        "true_positive": true_positive,
        "false_positive": false_positive,
        "false_negative": false_negative,
        "true_negative": true_negative,
        "precision": precision,
        "recall": recall,
        "f1": round(f1, 6),
    }


def b_cubed_metrics(gold_labels: Sequence[str], predicted_labels: Sequence[str]) -> dict[str, float | int]:
    """Return B-cubed precision/recall/F1 for aligned article labels."""
    if len(gold_labels) != len(predicted_labels):
        raise ValueError("gold and predicted labels must have the same length")
    if not gold_labels:
        return {"precision": 0.0, "recall": 0.0, "f1": 0.0, "item_count": 0}

    gold_members: defaultdict[str, set[int]] = defaultdict(set)
    predicted_members: defaultdict[str, set[int]] = defaultdict(set)
    for index, (gold, predicted) in enumerate(zip(gold_labels, predicted_labels)):
        gold_members[gold].add(index)
        predicted_members[predicted].add(index)

    precisions: list[float] = []
    recalls: list[float] = []
    for index, (gold, predicted) in enumerate(zip(gold_labels, predicted_labels)):
        overlap = len(gold_members[gold] & predicted_members[predicted])
        precisions.append(overlap / len(predicted_members[predicted]))
        recalls.append(overlap / len(gold_members[gold]))
    precision = sum(precisions) / len(precisions)
    recall = sum(recalls) / len(recalls)
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {
        "precision": round(precision, 6),
        "recall": round(recall, 6),
        "f1": round(f1, 6),
        "item_count": len(gold_labels),
    }


def _gold_label(value: object, index: int, field: str) -> str:
    label = str(value or "").strip()
    if not label:
        raise ValueError(f"items[{index}] is missing a non-empty {field}")
    return label


def _prediction_labels(result: Mapping[str, object]) -> list[str]:
    labels: list[str] = []
    items = result.get("items")
    if not isinstance(items, list):
        raise ValueError("ArticleCluster result is missing items")
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise ValueError(f"ArticleCluster result items[{index}] is not an object")
        cluster_id = str(item.get("cluster_id") or "").strip()
        # An unclustered article is a predicted singleton, not a missing item.
        labels.append(cluster_id or f"__unclustered_singleton__:{index}")
    return labels


def evaluate_payload(
    payload: Mapping[str, object],
    *,
    gold_field: str = DEFAULT_GOLD_FIELD,
    identity_terms: Sequence[object] = (),
    embedding_model: str = "",
    similarity_threshold: object = None,
    time_window_days: object = None,
    max_articles: int = MAX_ARTICLES,
) -> dict[str, object]:
    raw_items = payload.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise ValueError("input must contain a non-empty items list")
    effective_max_articles = min(max_articles, MAX_ARTICLES)
    if len(raw_items) > effective_max_articles:
        raise ValueError(
            f"input has {len(raw_items)} items, but ArticleCluster evaluates at most {effective_max_articles}; "
            "split the fixture by time/query before measuring"
        )

    items: list[dict[str, object]] = []
    gold_labels: list[str] = []
    for index, raw_item in enumerate(raw_items):
        if not isinstance(raw_item, Mapping):
            raise ValueError(f"items[{index}] is not an object")
        item = dict(raw_item)
        gold_labels.append(_gold_label(item.pop(gold_field, None), index, gold_field))
        items.append(item)

    payload_identity_terms = payload.get("identity_terms")
    combined_identity_terms = list(payload_identity_terms) if isinstance(payload_identity_terms, list) else []
    combined_identity_terms.extend(identity_terms)
    result = cluster_news_items(
        items,
        query=str(payload.get("query") or ""),
        identity_terms=combined_identity_terms,
        embedding_model=embedding_model or str(payload.get("embedding_model") or ""),
        similarity_threshold=(
            similarity_threshold if similarity_threshold is not None else payload.get("similarity_threshold")
        ),
        time_window_days=time_window_days if time_window_days is not None else payload.get("time_window_days"),
        max_articles=effective_max_articles,
    )
    predicted_labels = _prediction_labels(result)
    predicted_sizes = Counter(predicted_labels)
    singleton_clusters = sum(size == 1 for size in predicted_sizes.values())
    annotated_items = result.get("items")
    if isinstance(annotated_items, list):
        for item, gold in zip(annotated_items, gold_labels):
            if isinstance(item, dict):
                item[gold_field] = gold

    return {
        "schema_version": SCHEMA_VERSION,
        "input": {
            "query": str(payload.get("query") or ""),
            "gold_label_field": gold_field,
            "metadata": payload.get("metadata") if isinstance(payload.get("metadata"), Mapping) else {},
        },
        "gold": {
            "item_count": len(gold_labels),
            "cluster_count": len(set(gold_labels)),
        },
        "prediction": {
            "effective_cluster_count": len(predicted_sizes),
            "article_cluster_count": result.get("cluster_count"),
            "clustered_count": result.get("clustered_count"),
            "unclustered_count": result.get("unclustered_count"),
            "singleton_cluster_count": singleton_clusters,
            "singleton_cluster_ratio": _ratio(singleton_clusters, len(predicted_sizes)),
            "singleton_item_ratio": _ratio(singleton_clusters, len(predicted_labels)),
        },
        "metrics": {
            "pairwise": pairwise_metrics(gold_labels, predicted_labels),
            "b_cubed": b_cubed_metrics(gold_labels, predicted_labels),
        },
        "result": result,
    }


def _load_json(path: Path) -> dict[str, object]:
    with path.open(encoding="utf-8") as handle:
        loaded = json.load(handle)
    if isinstance(loaded, list):
        return {"items": loaded}
    if not isinstance(loaded, dict):
        raise ValueError("input JSON must be an object or an article list")
    return loaded


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate ArticleCluster with manually labelled article JSON")
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--gold-field", default=DEFAULT_GOLD_FIELD)
    parser.add_argument("--identity-term", action="append", default=[])
    parser.add_argument("--embedding-model")
    parser.add_argument("--similarity-threshold", type=float)
    parser.add_argument("--time-window-days", type=int)
    parser.add_argument("--max-articles", type=int, default=MAX_ARTICLES)
    args = parser.parse_args(argv)
    if not 1 <= args.max_articles <= MAX_ARTICLES:
        parser.error(f"--max-articles must be between 1 and {MAX_ARTICLES}")

    try:
        payload = _load_json(args.input)
        evaluated = evaluate_payload(
            payload,
            gold_field=args.gold_field,
            identity_terms=args.identity_term,
            embedding_model=args.embedding_model or "",
            similarity_threshold=args.similarity_threshold,
            time_window_days=args.time_window_days,
            max_articles=args.max_articles,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    encoded = json.dumps(evaluated, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(encoded, encoding="utf-8")
    else:
        print(encoded, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
