"""Persist public, company-scoped approved articles independently of the search TTL."""
from __future__ import annotations

import hashlib
import json
import math
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

from .news_quality import TARGET_CONTEXT_POLICY, approved_value_selection, public_news_identity
from .utils import canonicalize_url
from .storage import dump_document

IDENTITY_FIELDS = ("회사명", "사업자번호", "법인번호", "홈페이지")
ARTICLE_FIELDS = ("title", "article_url", "url", "snippet", "source", "published_at",
                  "article_text_preview", "article_id", "cluster_id", "cluster_role")
ROLES = {"target_professional_event", "target_new_development"}


def approved_articles(payload, *, today=None):
    """Return only dated, approved articles and their public company identity."""
    from .noteapp_complete import NEWS_RESULT_ANALYSIS_VERSION

    if payload.get("scope") == "academic_research":
        return []
    quality = (payload.get("search_metadata") or {}).get("quality") or {}
    if quality.get("analysis_version") != NEWS_RESULT_ANALYSIS_VERSION:
        return []
    raw_identity = payload.get("company_identity") or {}
    if not isinstance(raw_identity, dict):
        return []
    identity = public_news_identity(raw_identity)
    if not identity.get("회사명"):
        return []
    today = today or datetime.now(timezone(timedelta(hours=9))).date()
    earliest = date(today.year - 2, 1, 1)
    key_identity = {k: identity[k] for k in IDENTITY_FIELDS if k in identity}
    identity_key = hashlib.sha256(json.dumps(key_identity, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    result = []
    for item in payload.get("items") or []:
        if not isinstance(item, dict):
            continue
        q = item.get("news_quality") or {}
        if not isinstance(q, dict):
            continue
        if not approved_value_selection(q.get("value_selection"), q.get("decision_input")):
            continue
        if (q["decision_input"]["target"].get("company") != identity
                or q["decision_input"]["target"].get("scope") == "academic_research"):
            continue
        verdict = q.get("target_relevance") or {}
        if not isinstance(verdict, dict):
            continue
        confidence = verdict.get("confidence")
        if (verdict.get("status") != "confirmed" or verdict.get("policy") != TARGET_CONTEXT_POLICY
                or not isinstance(verdict.get("target_role"), str) or verdict["target_role"] not in ROLES
                or isinstance(confidence, bool) or not isinstance(confidence, (int, float))
                or not math.isfinite(confidence) or not .8 <= confidence <= 1):
            continue
        try:
            published = date.fromisoformat(str(item.get("published_at") or "")[:10])
            url = canonicalize_url(str(item.get("article_url") or item.get("url") or ""))
            parsed = urlsplit(url)
        except ValueError:
            continue
        if not earliest <= published <= today or parsed.scheme not in {"http", "https"} or not parsed.hostname \
                or parsed.username or parsed.password or not isinstance(item.get("title"), str) or not item["title"].strip():
            continue
        article = {k: item[k] for k in ARTICLE_FIELDS if isinstance(item.get(k), str)}
        article["article_url"] = url
        article["published_at"] = published.isoformat()
        article["news_quality"] = {k: q[k] for k in ("value_intents", "value_status", "value_score", "target_relevance",
                                                    "value_selection", "decision_input") if k in q}
        result.append((identity_key, identity, url, published, article))
    return result


def store(conn, payload):
    rows = approved_articles(payload)
    if not rows or not conn.execute("SELECT to_regclass('websearchagent.company_news_history')").fetchone()[0]:
        return 0
    from .noteapp_complete import NEWS_RESULT_ANALYSIS_VERSION
    for identity_key, identity, url, published, article in rows:
        conn.execute("""INSERT INTO websearchagent.company_news_history
            (identity_key,company_identity_toon,article_url,published_at,analysis_version,policy,article_toon,company_search_name,is_valuable)
            VALUES (%s,%s,%s,%s,%s,%s,%s,lower(%s),%s)
            ON CONFLICT(identity_key,article_url) DO UPDATE SET
            company_identity=NULL,company_identity_toon=EXCLUDED.company_identity_toon,published_at=EXCLUDED.published_at,
            analysis_version=EXCLUDED.analysis_version,policy=EXCLUDED.policy,
            article=NULL,article_toon=EXCLUDED.article_toon,company_search_name=EXCLUDED.company_search_name,
            is_valuable=EXCLUDED.is_valuable,last_seen=clock_timestamp()""",
            (identity_key, dump_document(identity), url, published, NEWS_RESULT_ANALYSIS_VERSION,
             TARGET_CONTEXT_POLICY, dump_document(article),identity['회사명'],
             (article.get('news_quality') or {}).get('value_status')=='valuable'))
    return len(rows)
