"""Per-company article pools from pool publishers, fused with Serper by RRF.

For each company, every pool publisher contributes one ranked candidate list:
its own site search results (only where robots allow the search path and the
search really filters), plus matching items from its RSS feed. Candidates are
metadata only (title, link, listing date, <=200 char snippet) and unapproved.

Output ranking: Reciprocal Rank Fusion of the Serper list and the pool list.
The pool list interleaves publishers round-robin so one prolific outlet cannot
crowd out the rest; weights let a caller tune pool versus Serper influence.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import html
import json
import re
from typing import Iterable, Mapping, NamedTuple
from urllib.parse import quote, urljoin, urlsplit

from bs4 import BeautifulSoup

from .noteapp_complete import NEWS_RECENCY_DAYS, news_record_is_eligible
from .utils import canonicalize_url

KST = timezone(timedelta(hours=9), "KST")
SNIPPET_CHARS = 200
RRF_K = 60
_DATE = re.compile(r"(20\d{2})\s*[.\-/년]\s*(\d{1,2})\s*[.\-/월]\s*(\d{1,2})(?:\s*일)?(?:[\sT]+(\d{1,2}):(\d{2}))?")


class SearchAdapter(NamedTuple):
    name: str
    url_template: str           # {q} is the URL-encoded company name
    article_pattern: str        # regex an article URL must match
    hosts: frozenset[str]
    kind: str = "html"          # html | wordpress_json
    terms: str = "no_statement"  # same labels as publisher_feeds


def _nd(name: str, host: str) -> SearchAdapter:
    return SearchAdapter(name, f"https://{host}/news/articleList.html?sc_area=A&view_type=sm&sc_word={{q}}",
                         r"/news/articleView\.html\?idxno=\d+", frozenset({host, host.removeprefix("www.")}))


# Checked 2026-11-09/10: robots allow the search URL, and a common and a rare
# query return different result lists. Publishers whose search is robots-disallowed
# (매일일보, 전자신문, 아주경제, 뉴시스, 연합뉴스) or returns the same latest list
# for any query (디지털투데이, 데이터넷, 보안뉴스, 인더스트리뉴스, 아이티데일리,
# 국제뉴스, 핀포인트뉴스) contribute through their RSS feeds only.
SEARCH_ADAPTERS: dict[str, SearchAdapter] = {
    "zdnet": SearchAdapter("지디넷코리아", "https://search.zdnet.co.kr/?kwd={q}", r"zdnet\.co\.kr/view/\?no=\d+",
                           frozenset({"zdnet.co.kr", "search.zdnet.co.kr"})),
    "hansbiz": _nd("한스경제", "www.hansbiz.co.kr"),
    "enewstoday": _nd("이뉴스투데이", "www.enewstoday.co.kr"),
    "hankyung": SearchAdapter("한국경제", "https://search.hankyung.com/search/news?query={q}",
                              r"^https://www\.hankyung\.com/article/\d+", frozenset({"www.hankyung.com", "search.hankyung.com"})),
    "etoday": SearchAdapter("이투데이", "https://www.etoday.co.kr/search/?keyword={q}", r"/news/view/\d+",
                            frozenset({"www.etoday.co.kr"}), terms="restricted"),
    "hellot": SearchAdapter("헬로티", "https://www.hellot.net/news/search_result.html?search={q}",
                            r"/news/article\.html\?no=\d+", frozenset({"www.hellot.net"})),
    "mk": SearchAdapter("매일경제", "https://www.mk.co.kr/search?word={q}", r"mk\.co\.kr/news/[a-z]+/\d+",
                        frozenset({"www.mk.co.kr"}), terms="restricted"),
    "venturesquare": SearchAdapter("벤처스퀘어",
                                   "https://www.venturesquare.net/wp-json/wp/v2/posts?search={q}&per_page=20&_fields=link,title,date,excerpt",
                                   r"^https://www\.venturesquare\.net/\d+", frozenset({"www.venturesquare.net"}), kind="wordpress_json"),
}


def search_url(adapter: SearchAdapter, company: str) -> str:
    return adapter.url_template.format(q=quote(company.strip()))


def _listing_date(text: str) -> str | None:
    match = _DATE.search(text)
    if not match:
        return None
    year, month, day, hour, minute = match.groups()
    try:
        value = datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0), tzinfo=KST)
    except ValueError:
        return None
    return value.isoformat()


def _clean(text: str) -> str:
    return " ".join(html.unescape(text or "").split())


def parse_search_page(adapter: SearchAdapter, body: bytes | str, base_url: str) -> list[dict]:
    """Article candidates in page order; the listing date is the publisher's own display."""
    if adapter.kind == "wordpress_json":
        rows = json.loads(body) if isinstance(body, (bytes, str)) else []
        output = []
        for row in rows if isinstance(rows, list) else []:
            url = str(row.get("link") or "")
            title = _clean(BeautifulSoup(str((row.get("title") or {}).get("rendered") or ""), "html.parser").get_text(" "))
            excerpt = _clean(BeautifulSoup(str((row.get("excerpt") or {}).get("rendered") or ""), "html.parser").get_text(" "))
            date = str(row.get("date") or "")
            if re.search(adapter.article_pattern, url) and title:
                output.append({"title": title[:300], "url": url, "snippet": excerpt[:SNIPPET_CHARS],
                               "published_at": _listing_date(date.replace("T", " ")), "source": adapter.name})
        return output
    pattern = re.compile(adapter.article_pattern)
    soup = BeautifulSoup(body, "html.parser")
    for element in soup(["script", "style", "nav", "header", "footer"]):
        element.decompose()
    # ndsoft pages keep results in #section-list; sidebars elsewhere list popular articles.
    scope = soup.select_one("#section-list") or soup
    found: dict[str, dict] = {}
    for anchor in scope.find_all("a", href=True):
        url = urljoin(base_url, anchor["href"].strip())
        host = (urlsplit(url).hostname or "").lower()
        if not pattern.search(url) or host not in adapter.hosts and host.removeprefix("www.") not in adapter.hosts:
            continue
        title, titled = _anchor_title(anchor)
        if len(title) < 8:
            continue
        key = canonicalize_url(url)
        # The same article is often linked from its title and from its lead; the title wins.
        if key in found and (found[key]["_titled"] or not titled):
            continue
        container, date = anchor, None
        for _ in range(5):
            container = container.parent
            if container is None:
                break
            date = _listing_date(container.get_text(" "))
            if date:
                break
        context = _clean(container.get_text(" ")) if container is not None else ""
        snippet = _DATE.sub("", context.replace(title, "", 1)).strip(" |·-")[:SNIPPET_CHARS]
        if key in found:  # keep the first position, replace the lead text with the title
            found[key].update(title=title[:300], _titled=True)
            continue
        found[key] = {"title": title[:300], "url": url, "snippet": snippet, "published_at": date, "source": adapter.name,
                      "_titled": titled}
    return [{k: v for k, v in row.items() if k != "_titled"} for row in found.values()]


_TITLE_CLASS = re.compile(r"(^|[-_ ])(tit|title|titles|headline|subject)([-_ ]|$)", re.I)


def _is_title_node(node) -> bool:
    return node.name in ("h1", "h2", "h3", "h4", "h5", "strong") or any(_TITLE_CLASS.search(c) for c in node.get("class") or [])


def _anchor_title(anchor) -> tuple[str, bool]:
    """Title text of a result link and whether it came from a title element."""
    inner = anchor.find(_is_title_node)
    if inner is not None:
        return _clean(inner.get_text(" ")), True
    parent = anchor.parent
    for _ in range(2):
        if parent is None:
            break
        if _is_title_node(parent):
            return _clean(anchor.get_text(" ")), True
        parent = parent.parent
    return _clean(anchor.get_text(" ")), False


def company_pool(terms: list[str], per_publisher: Mapping[str, Iterable[Mapping[str, object]]], *, now: datetime,
                 limit_per_publisher: int = 20, include_restricted: bool = True,
                 restricted: Iterable[str] = ()) -> dict[str, list[dict]]:
    """Filter each publisher's candidates for this company; keep each list's order."""
    valid = [t for t in terms if isinstance(t, str) and t.strip()]
    if not valid:
        return {}
    cutoff = now - timedelta(days=NEWS_RECENCY_DAYS)
    blocked = set(restricted) if not include_restricted else set()
    fields = ("title", "snippet", "url", "published_at", "source", "retrieved_at", "method", "grade", "search_rank")
    pool: dict[str, list[dict]] = {}
    seen: set[str] = set()
    for publisher, rows in per_publisher.items():
        if publisher in blocked:
            continue
        kept = []
        for row in rows:
            candidate = {key: row[key] for key in fields if key in row and row[key] is not None}
            key = canonicalize_url(str(candidate.get("url") or ""))
            if not key or key in seen or not news_record_is_eligible(candidate, identity_terms=valid, cutoff=cutoff, now=now):
                continue
            candidate["snippet"] = str(candidate.get("snippet") or "")[:SNIPPET_CHARS]
            seen.add(key)
            kept.append(candidate)
            if len(kept) >= limit_per_publisher:
                break
        if kept:
            pool[publisher] = kept
    return pool


def pool_ranked_list(pool: Mapping[str, list[dict]]) -> list[dict]:
    """Round-robin across publishers; publishers with fresher top items go first."""
    def freshness(rows: list[dict]) -> datetime:
        stamps = []
        for row in rows:
            try:
                stamps.append(datetime.fromisoformat(str(row.get("published_at"))))
            except ValueError:
                continue
        return max((s for s in stamps if s.tzinfo), default=datetime.min.replace(tzinfo=timezone.utc))
    order = sorted(pool, key=lambda name: freshness(pool[name]), reverse=True)
    output, depth = [], 0
    while True:
        added = False
        for name in order:
            if depth < len(pool[name]):
                output.append(pool[name][depth])
                added = True
        if not added:
            return output
        depth += 1


def rrf(ranked_lists: Mapping[str, list[Mapping[str, object]]], *, k: int = RRF_K,
        weights: Mapping[str, float] | None = None, url_key: str = "url") -> list[dict]:
    """Reciprocal Rank Fusion over named lists; the same article URL is fused once."""
    scores: dict[str, float] = {}
    records: dict[str, dict] = {}
    ranks: dict[str, dict[str, int]] = {}
    for name, rows in ranked_lists.items():
        weight = float((weights or {}).get(name, 1.0))
        seen: set[str] = set()
        for rank, row in enumerate(rows, start=1):
            key = canonicalize_url(str(row.get(url_key) or row.get("article_url") or row.get("link") or ""))
            if not key or key in seen:
                continue
            seen.add(key)
            scores[key] = scores.get(key, 0.0) + weight / (k + rank)
            records.setdefault(key, dict(row))
            ranks.setdefault(key, {})[name] = rank
    fused = sorted(scores, key=lambda key: (-scores[key], min(ranks[key].values())))
    return [{**records[key], "rrf_score": round(scores[key], 6), "rrf_ranks": ranks[key]} for key in fused]
