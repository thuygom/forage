"""Bounded event relations for candidate article pairs.

OpenAI Decisions is the default provider; explicit Jev models retain System One.
"""

from __future__ import annotations

import math
import os
import re
import threading
import time
from datetime import datetime, timezone
from collections.abc import Mapping, Sequence
from typing import Any

from .decision_client import create_client, selected_model


MAX_DECISION_PAIRS = 50
DEFAULT_TIMEOUT_SECONDS = 2.0
FAILURE_COOLDOWN_SECONDS = 300.0
SAME_EVENT_PROBABILITY = 0.75
EVENT_RELATIONS = {
    "same_event": "The same concrete announcement, transaction, ruling, release or incident; different coverage only.",
    "related_update": "A related event with a new action or outcome, such as a later ruling, renewed contract or additional impact. Preserve both news items.",
    "different_event": "Separate events, including different counterparties, products, reporting periods or incidents involving the same company.",
    "uncertain": "The supplied evidence cannot establish event identity; preserve separate items.",
}
_EVENT_WORDS = re.compile(r"서밋|컨퍼런스|박람회|전시회|산업전|세미나|행사|포럼|20\d{2}", re.I)
_ACTION_TYPES = tuple(re.compile(p, re.I) for p in (
    r"리콜|회수", r"소송|판결|피소", r"과징금|과태료|제재", r"투자|인수|합병",
    r"실적|매출|영업이익", r"출시|론칭|런칭|공개|발매|선보", r"수상|표창|대상",
    r"협약|계약|수주", r"퇴임|취임|선임",
))

_COOLDOWN_LOCK = threading.Lock()
_REQUEST_LOCK = threading.Lock()
_FAILED_UNTIL = 0.0


def _enabled() -> bool:
    value = os.getenv("WEB_SEARCH_JEV_CLUSTERING", "0").strip().lower()
    return value in {"1", "true", "yes", "on"}


def _timeout_seconds() -> float:
    try:
        value = float(os.getenv("WEB_SEARCH_JEV_TIMEOUT_SECONDS", str(DEFAULT_TIMEOUT_SECONDS)))
    except (TypeError, ValueError):
        value = DEFAULT_TIMEOUT_SECONDS
    return max(0.2, min(value, 3.0)) if math.isfinite(value) else DEFAULT_TIMEOUT_SECONDS


def _failure_cooldown_active() -> bool:
    with _COOLDOWN_LOCK:
        return time.monotonic() < _FAILED_UNTIL


def _start_failure_cooldown() -> None:
    global _FAILED_UNTIL
    with _COOLDOWN_LOCK:
        _FAILED_UNTIL = time.monotonic() + FAILURE_COOLDOWN_SECONDS


def _article_summary(article: Mapping[str, object], index: int) -> dict[str, Any]:
    title = " ".join(str(article.get("title") or "").split())[:400]
    snippet = next(
        (
            " ".join(str(article.get(field) or "").split())[:700]
            for field in ("snippet", "description", "summary")
            if str(article.get(field) or "").strip()
        ),
        "",
    )
    published_at = " ".join(str(article.get("published_at") or "").split())[:80]
    return {
        "article_id": f"a{index}",
        "title": title,
        "snippet": snippet,
        "body": next((" ".join(str(article.get(field) or "").split())[:1600]
                      for field in ("article_text_preview", "text_preview", "content") if article.get(field)), ""),
        "mention_contexts": [" ".join(str(value).split())[:600]
                             for value in article.get("target_mention_contexts", [])[:3]]
                            if isinstance(article.get("target_mention_contexts"), list) else [],
        "published_at": published_at,
    }


def _corroborated_same_event(left: Mapping[str, object], right: Mapping[str, object],
                             answer: Mapping[str, object], identity_terms: Sequence[object]) -> bool:
    """Resolve a model's uncertain same-event choice only with a named shared object."""
    if answer.get("choice") != "same_event" or answer.get("confidence", 0) < .45 or not identity_terms:
        return False
    probabilities = answer.get("probabilities")
    if not isinstance(probabilities, Mapping) or set(probabilities) != set(EVENT_RELATIONS):
        return False
    values = list(probabilities.values())
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 <= v <= 1
           for v in values) or abs(sum(values) - 1) > .011:
        return False
    if probabilities["same_event"] < .6 or probabilities["related_update"] + probabilities["different_event"] > .1:
        return False
    try:
        def when(article):
            parsed = datetime.fromisoformat(str(article.get("published_at") or "").replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        if abs((when(left) - when(right)).total_seconds()) > 2 * 86400:
            return False
    except (ValueError, TypeError):
        return False
    titles = [str(a.get("title") or "") for a in (left, right)]
    texts = [" ".join(str(a.get(k) or "") for k in ("title", "snippet", "article_text_preview"))[:3000].casefold()
             for a in (left, right)]
    identities = [re.sub(r"\s+", "", str(term)).casefold() for term in identity_terms if str(term).strip()]
    compact = [re.sub(r"\s+", "", text) for text in texts]
    if not any(term in compact[0] and term in compact[1] for term in identities):
        return False
    actions = [{i for i, pattern in enumerate(_ACTION_TYPES) if pattern.search(title)} for title in titles]
    if actions[0] and actions[1] and actions[0].isdisjoint(actions[1]):
        return False
    partners = [set(re.findall(r"([가-힣A-Za-z0-9]{2,})(?:와|과)(?=\s)", title)) for title in titles]
    if partners[0] and partners[1] and partners[0].isdisjoint(partners[1]):
        return False
    periods = [set(re.findall(r"(?:20\d{2}\s*년\s*)?[1-4]\s*분기", title)) for title in titles]
    if periods[0] and periods[1] and periods[0].isdisjoint(periods[1]):
        return False
    amounts = [set(re.findall(r"\d[\d,.]*\s*(?:조원|억원|만원|원|%)", title)) for title in titles]
    if amounts[0] and amounts[1] and amounts[0].isdisjoint(amounts[1]):
        return False
    quotes = re.findall(r"['\"‘“]([^'\"’”]{2,60})['\"’”]", " ".join(titles + texts))
    for quote in quotes:
        anchor = re.sub(r"\s+", "", quote).casefold()
        if len(anchor) < 3 or anchor in identities or _EVENT_WORDS.search(anchor):
            continue
        if all(anchor in text for text in compact):
            return True
    return False


def adjudicate_same_event_pairs(
    articles: Sequence[Mapping[str, object]],
    pairs: Sequence[tuple[int, int]],
    *,
    identity_terms: Sequence[object] = (),
) -> tuple[dict[tuple[int, int], bool], dict[str, Any]]:
    """One typed batch, at most 50 pairs; only same_event approves a merge.

    The boolean mapping remains compatible with callers. Typed relation details
    distinguish a related update from an established mismatch and uncertainty.
    Transport/invalid replies remain explicitly unverified lexical fallback.
    """
    metadata: dict[str, Any] = {
        "provider": "jev" if selected_model().casefold().startswith("jev") else "openai",
        "model": selected_model(),
        "status": "baseline",
        "candidate_pair_count": min(len(pairs), MAX_DECISION_PAIRS),
        "total_candidate_pair_count": len(pairs),
        "decided_pair_count": 0,
        "same_event_count": 0,
        "different_event_count": 0,
        "related_update_count": 0,
        "uncertain_count": 0,
        "pair_relations": [],
        "fallback_pair_count": min(len(pairs), MAX_DECISION_PAIRS),
    }
    if not _enabled():
        metadata.update(provider="tfidf", status="disabled", fallback_reason="feature_disabled")
        return {}, metadata
    if not pairs:
        metadata.update(status="not_needed", fallback_pair_count=0)
        return {}, metadata
    if _failure_cooldown_active():
        metadata["fallback_reason"] = "failure_cooldown"
        return {}, metadata
    if not _REQUEST_LOCK.acquire(blocking=False):
        metadata["fallback_reason"] = "request_in_progress"
        return {}, metadata

    bounded_pairs = list(pairs[:MAX_DECISION_PAIRS])
    indexed_articles = sorted({index for pair in bounded_pairs for index in pair})
    state = {
        "articles": [_article_summary(articles[index], index) for index in indexed_articles],
        "candidate_pairs": [
            {"pair_id": f"p{pair_index}", "left": f"a{left}", "right": f"a{right}"}
            for pair_index, (left, right) in enumerate(bounded_pairs)
        ],
    }
    questions = {
        f"q{pair_index}": {
            "type": "choice",
            "instructions": (
                f"Classify the event relation of candidate_pairs[p{pair_index}]. "
                "Compare actual actors, action, object/counterparty, reporting period and event time using body and mention contexts. "
                "Shared company names, industry or similar wording do not establish the same event. "
                "Publication dates are not necessarily event dates. Distinguish a later development from repeat coverage; "
                "a historical comparison in another entity's story is not the target event."
            ),
            "criteria": EVENT_RELATIONS,
        }
        for pair_index in range(len(bounded_pairs))
    }
    try:
        if _failure_cooldown_active():
            metadata["fallback_reason"] = "failure_cooldown"
            return {}, metadata
        client = create_client(timeout=_timeout_seconds())
        metadata.update(provider=client.provider, operation=client.operation, model=client.model)
        if not client.available:
            metadata["fallback_reason"] = "no_api_key"
            return {}, metadata
        started = time.monotonic()
        try:
            answers = client.ask(state, questions)
        except Exception as exc:
            _start_failure_cooldown()
            metadata["fallback_reason"] = f"request_failed:{type(exc).__name__}"
            return {}, metadata
        finally:
            metadata["latency_ms"] = round((time.monotonic() - started) * 1000)
            metadata["usage"] = client.last_usage
    finally:
        _REQUEST_LOCK.release()

    decisions: dict[tuple[int, int], bool] = {}
    unresolved = 0
    for pair_index, pair in enumerate(bounded_pairs):
        answer = answers.get(f"q{pair_index}")
        relation = answer.get("choice") if isinstance(answer, Mapping) else None
        confidence = answer.get("confidence") if isinstance(answer, Mapping) else None
        if (not isinstance(answer, Mapping) or answer.get("type") != "choice"
                or relation not in EVENT_RELATIONS
                or not isinstance(confidence, (int, float)) or isinstance(confidence, bool)
                or not math.isfinite(confidence) or not 0 <= confidence <= 1):
            unresolved += 1
            continue
        basis = "model_confidence"
        if confidence < SAME_EVENT_PROBABILITY and _corroborated_same_event(
                articles[pair[0]], articles[pair[1]], answer, identity_terms):
            basis = "model_probability_and_named_object"
        elif confidence < SAME_EVENT_PROBABILITY:
            relation = "uncertain"
            basis = "low_confidence"
        decisions[pair] = relation == "same_event"
        metadata["pair_relations"].append({"left": pair[0], "right": pair[1],
                                            "relation": relation, "confidence": confidence, "decision_basis": basis})

    same_count = sum(decisions.values())
    counts = {relation: sum(row["relation"] == relation for row in metadata["pair_relations"])
              for relation in EVENT_RELATIONS}
    metadata.update(
        status="applied" if decisions else "baseline",
        decided_pair_count=len(decisions),
        same_event_count=same_count,
        different_event_count=counts["different_event"],
        related_update_count=counts["related_update"],
        uncertain_count=counts["uncertain"],
        fallback_pair_count=len(bounded_pairs) - len(decisions),
    )
    if unresolved:
        metadata["fallback_reason"] = "low_confidence_or_incomplete_answers"
    if len(pairs) > len(bounded_pairs):
        metadata["fallback_pair_count"] += len(pairs) - len(bounded_pairs)
        metadata["fallback_reason"] = "pair_limit"
    return decisions, metadata


# --- reader-facing duplicate check ------------------------------------------------
# Clustering above keeps related coverage apart unless it is provably one event. A reader-facing list
# needs a looser question: would someone who read one article get the same news from the other?
SAME_STORY_MIN_CONFIDENCE = 0.6
SAME_STORY_RELATIONS = {
    "same_story": "Both report the same underlying news of the target (one announcement, result, deal, launch, incident, ruling or program), whether as a straight report, an analysis, a commentary or an interview about it.",
    "different_story": "They report different news of the target: different announcements, results, deals, launches, incidents or programs, even within one topic area or on one day.",
    "uncertain": "The supplied text cannot establish whether they report the same news; keep both.",
}
_STORY_LOCK = threading.Lock()


def adjudicate_same_story_pairs(
    articles: Sequence[Mapping[str, object]],
    pairs: Sequence[tuple[int, int]],
    *,
    identity_terms: Sequence[object] = (),
) -> tuple[dict[tuple[int, int], bool], dict[str, Any]]:
    """One typed batch over at most 50 pairs; True only for a confident same_story."""
    bounded = list(pairs[:MAX_DECISION_PAIRS])
    metadata: dict[str, Any] = {"status": "baseline", "candidate_pair_count": len(bounded),
                                "decided_pair_count": 0, "same_event_count": 0, "different_event_count": 0,
                                "uncertain_count": 0}
    if not _enabled():
        metadata.update(status="disabled", fallback_reason="feature_disabled")
        return {}, metadata
    if not bounded:
        metadata.update(status="not_needed")
        return {}, metadata
    if _failure_cooldown_active():
        metadata["fallback_reason"] = "failure_cooldown"
        return {}, metadata
    if not _STORY_LOCK.acquire(blocking=False):
        metadata["fallback_reason"] = "request_in_progress"
        return {}, metadata
    indexed = sorted({index for pair in bounded for index in pair})
    state = {
        "target_names": [str(term) for term in identity_terms if str(term).strip()][:5],
        "articles": [_article_summary(articles[index], index) for index in indexed],
        "candidate_pairs": [{"pair_id": f"p{n}", "left": f"a{left}", "right": f"a{right}"}
                            for n, (left, right) in enumerate(bounded)],
    }
    questions = {
        f"q{n}": {
            "type": "choice",
            "instructions": (f"For a reader-facing list in which every item should bring new news: do the two "
                             f"articles in candidate_pairs[p{n}] report the same underlying news of the target? "
                             "Compare actors, action, object and period; headline wording and angle do not matter."),
            "criteria": SAME_STORY_RELATIONS,
        }
        for n in range(len(bounded))
    }
    try:
        client = create_client(timeout=_timeout_seconds())
        metadata.update(provider=client.provider, model=client.model)
        if not client.available:
            metadata["fallback_reason"] = "no_api_key"
            return {}, metadata
        started = time.monotonic()
        try:
            answers = client.ask(state, questions)
        except Exception as exc:
            _start_failure_cooldown()
            metadata["fallback_reason"] = f"request_failed:{type(exc).__name__}"
            return {}, metadata
        finally:
            metadata["latency_ms"] = round((time.monotonic() - started) * 1000)
            metadata["usage"] = client.last_usage
    finally:
        _STORY_LOCK.release()
    decisions: dict[tuple[int, int], bool] = {}
    counts = {relation: 0 for relation in SAME_STORY_RELATIONS}
    for n, pair in enumerate(bounded):
        answer = answers.get(f"q{n}") if isinstance(answers, Mapping) else None
        if not isinstance(answer, Mapping) or answer.get("type") != "choice":
            continue
        relation, confidence = answer.get("choice"), answer.get("confidence")
        if (relation not in SAME_STORY_RELATIONS or isinstance(confidence, bool)
                or not isinstance(confidence, (int, float)) or not math.isfinite(confidence)):
            continue
        if relation == "same_story" and confidence < SAME_STORY_MIN_CONFIDENCE:
            relation = "uncertain"
        counts[relation] += 1
        decisions[pair] = relation == "same_story"
    metadata.update(status="applied" if decisions else "baseline", decided_pair_count=len(decisions),
                    same_event_count=counts["same_story"], different_event_count=counts["different_story"],
                    uncertain_count=counts["uncertain"])
    return decisions, metadata
