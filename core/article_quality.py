"""Validate already-fetched article captures without another provider call."""
from __future__ import annotations

import json
import re
from difflib import SequenceMatcher

from bs4 import BeautifulSoup

from .schema import CrawlResult
from .utils import compact_text


def _title_key(value: object) -> str:
    return "".join(re.findall(r"[a-z0-9가-힣]+", str(value or "").casefold()))


_BODY_SELECTORS = ('[itemprop="articleBody"]', "#article-view-content-div", "#articleBody", "#article_body",
                   "#newsct_article", ".article_body", ".article-body", ".news_body", "article")
_BODY_NOISE = "script, style, nav, footer, aside, form, .related, .related-news, .advertisement"
_BODY_MIN_CHARS = 200


def _clean_text(element) -> str:
    for tag in element.select(_BODY_NOISE):
        tag.decompose()
    return compact_text(element.get_text(" "))


def _article_body(soup: BeautifulSoup):
    """Body container by selector priority, not document order: a small early <article> card must not
    win over the real body. Falls back to the block whose direct paragraphs carry the most text."""
    best, best_text = None, ""
    for selector in _BODY_SELECTORS:
        for element in soup.select(selector)[:5]:
            text = _clean_text(element)
            if len(text) > len(best_text):
                best, best_text = element, text
        if len(best_text) >= _BODY_MIN_CHARS:
            return best, best_text
    totals: dict[int, list] = {}
    for paragraph in soup.find_all("p"):
        entry = totals.setdefault(id(paragraph.parent), [paragraph.parent, 0])
        entry[1] += len(compact_text(paragraph.get_text(" ")))
    if totals:
        parent, size = max(totals.values(), key=lambda entry: entry[1])
        if size >= _BODY_MIN_CHARS:
            return parent, _clean_text(parent)
    return best, best_text


def inspect_article_capture(result: CrawlResult, expected_title: str) -> dict[str, object]:
    """Capture adequacy/source consistency only; this does not certify truth."""
    metadata: dict[str, object] = {"status": "unverified", "reason": "article_body_not_confirmed", "crawler": result.crawler}
    if result.error or (result.status_code or 200) >= 400:
        return {**metadata, "reason": "fetch_failed"}
    if not result.html:
        # Managed text can be useful, but isn't proof of a matching article/date.
        return metadata
    soup = BeautifulSoup(result.html, "html.parser")

    def meta(name: str) -> str:
        tag = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name})
        return compact_text(tag.get("content")) if tag else ""

    headline = meta("og:title")
    published = meta("article:published_time") or meta("datePublished") or meta("pubdate")
    structured_body = ""
    article_schema = False
    for script in soup.select('script[type="application/ld+json"]')[:12]:
        try:
            payload = json.loads(script.string or script.get_text())
        except (TypeError, ValueError):
            continue
        pending = payload if isinstance(payload, list) else [payload]
        visited = 0
        while pending and visited < 100:
            node = pending.pop()
            visited += 1
            if not isinstance(node, dict):
                continue
            graph = node.get("@graph")
            if isinstance(graph, list):
                pending.extend(graph)
            types = node.get("@type", [])
            if isinstance(types, str):
                types = [types]
            if not any(str(kind).endswith("Article") or kind == "BlogPosting" for kind in types):
                continue
            article_schema = True
            headline = compact_text(node.get("headline")) or headline
            published = compact_text(node.get("datePublished")) or published
            structured_body = compact_text(node.get("articleBody")) or structured_body
    body, text = _article_body(soup)
    body_text = text or structured_body
    headline = headline or (compact_text(soup.h1.get_text(" ")) if soup.h1 else "")
    expected, actual = _title_key(expected_title), _title_key(headline)
    title_match = bool(expected and actual and (expected in actual or actual in expected or
                       SequenceMatcher(None, expected, actual, autojunk=False).ratio() >= 0.62))
    if expected and actual and not title_match and (article_schema or body is not None):
        return {**metadata, "status": "rejected", "reason": "article_title_mismatch", "source_title": headline}
    if not title_match or len(body_text) < 200:
        return metadata
    metadata.update({"status": "verified", "reason": "matching_title_and_article_body", "source_title": headline,
                     "text_length": len(body_text), "text_preview": body_text[:4000]})
    if published:
        metadata["published_at"] = published
    return metadata
