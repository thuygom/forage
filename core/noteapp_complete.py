from __future__ import annotations
from .tool_runtime import instrument, submit

import json

from concurrent.futures import wait
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
import os
import re
import time
from typing import Any, Callable, Mapping
from urllib.parse import quote_plus, urlparse

from .article_cluster import cluster_news_items, select_cluster_diverse_items
from .article_event_decision import adjudicate_same_story_pairs
from .news_ranking import RRF_K, reciprocal_rank_fusion
from .news_scope import academic_news_scope, research_institution, research_unit_name
from .crawlers import create_crawler
from .company_names import (
    COMPANY_NAME_FIELDS, company_name_aliases, company_names_from_payload,
    company_search_name, company_search_query,
)
from .article_quality import inspect_article_capture
from .entity_match import identity_label_for_result
from .fx_rate import complete_exchange_rate
from .linkedin_finder import find_linkedin_profiles
from .llm_confidence import clean_bool
from .person_evidence_finder import find_person_evidence
from .news_quality import (
    VALUE_LLM_ITEM_LIMIT,
    apply_llm_value_intents,
    approved_news_decision,
    assess_news_quality,
    classify_value_intents_llm,
    empty_news_quality_stats,
    news_value_llm_disabled,
    preserve_unreviewed_news,
    news_mention_contexts,
    record_noise_stat,
    record_value_stat,
    TARGET_CONTEXT_POLICY,
    OVERFLOW_WINDOW_DAYS,
    TARGET_PROMINENCE_POLICY,
    names_target_in_title,
    overflow_threshold,
    prominence_selection,
    target_prominence,
)
from .schema import CrawlResult, EvidenceRecord
from .search import SearchAgentError, create_search_client
from .utils import canonicalize_url, compact_text
from .workspace_usage import UsageContextThreadPoolExecutor as ThreadPoolExecutor


SearchClientFactory = Callable[[str], Any]
CrawlerFactory = Callable[..., Any]
LinkedInFinder = Callable[[Mapping[str, object]], dict[str, object]]
PersonEvidenceFinder = Callable[[Mapping[str, object]], dict[str, object]]

NOTEAPP_COMPLETE_PURPOSES = (
    "exchange-rate",
    "news",
    "publication",
    "award",
    "social",
    "profile",
    "company-homepage",
)
MAX_QUERY_LENGTH = 500
DEFAULT_LIMIT = 5
NEWS_RESPONSE_BUDGET_SECONDS = 8.5
NEWS_SEARCH_BUDGET_SECONDS = 6.5
NEWS_SEARCH_PROVIDER_TIMEOUT_SECONDS = 6.0
# Free publisher pool: how long a sparse Naver result waits for it before buying Serper,
# and the pool's own budget (cached site searches and stored feeds answer in milliseconds).
NEWS_PUBLISHER_POOL_WAIT_SECONDS = 2.0
NEWS_PUBLISHER_POOL_BUDGET_SECONDS = 3.0
# The thumbnail fetch is also the article-body fetch for internal decisions (bodies never leave the response).
NEWS_THUMBNAIL_BUDGET_SECONDS = 3.5
NEWS_THUMBNAIL_MAX_LATENCY_SECONDS = 2.5
NEWS_THUMBNAIL_MAX_WORKERS = 8
# Bodies get at least this long even when search used the evidence window; the decision deadline moves with it.
NEWS_BODY_MIN_BUDGET_SECONDS = 2.5
NEWS_IDENTITY_BODY_CRAWL_BUDGET_SECONDS = 2.0
NEWS_IDENTITY_BODY_CRAWL_LIMIT = 5
NEWS_IDENTITY_BODY_CRAWL_MAX_WORKERS = 3
NEWS_VALUE_LLM_COLLECT_SECONDS = 4.0
NEWS_RECENCY_DAYS = 180
NEWS_BUSINESS_CRAWL_LIMIT = 2
NEWS_BUSINESS_CRAWL_BUDGET_SECONDS = 3.0
NEWS_BUSINESS_CRAWL_MAX_LATENCY_SECONDS = 1.5
NEWS_BUSINESS_CRAWL_MIN_TEXT_CHARS = 300
NEWS_FIRECRAWL_FALLBACK_TIMEOUT_SECONDS = 3.0
NEWS_RESULT_ANALYSIS_VERSION = "v6.0-overflow-selection"
NEWS_SEARCH_MAX_PASSES = 3
COMPANY_HOMEPAGE_AUTO_MAX_LATENCY_SECONDS = 30.0
COMPANY_HOMEPAGE_MIN_TEXT_CHARS = 200
NEWS_EXCLUDED_HOST_SUFFIXES = (
    "linkedin.com",
    "youtube.com",
    "youtu.be",
    "facebook.com",
    "instagram.com",
    "x.com",
    "twitter.com",
    "tiktok.com",
)
KOREAN_BUSINESS_NEWS_SOURCES = {
    "etnews.com": "전자신문",
    "zdnet.co.kr": "지디넷코리아",
    "ddaily.co.kr": "디지털데일리",
    "bloter.net": "블로터",
    "platum.kr": "플래텀",
    "industrynews.co.kr": "인더스트리뉴스",
    "businesspost.co.kr": "비즈니스포스트",
    "byline.network": "바이라인네트워크",
    "itworld.co.kr": "ITWorld Korea",
    "dealsite.co.kr": "딜사이트",
    "thebell.co.kr": "더벨",
    "digitaltoday.co.kr": "디지털투데이",
    "techm.kr": "테크M",
    "aitimes.com": "AI타임스",
    "hellot.net": "헬로티",
    "kidd.co.kr": "산업일보",
    "irobotnews.com": "로봇신문",
    "startupn.kr": "스타트업엔",
    "biz.chosun.com": "조선비즈",
    "news1.kr": "뉴스1",
    "sedaily.com": "서울경제",
    "hankyung.com": "한국경제",
    "mk.co.kr": "매일경제",
    "mt.co.kr": "머니투데이",
    "fnnews.com": "파이낸셜뉴스",
    "ajunews.com": "아주경제",
    "ebn.co.kr": "EBN 산업경제",
    "newstomato.com": "뉴스토마토",
    "kpinews.kr": "KPI뉴스",
    "viva100.com": "브릿지경제",
}
YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}")
URL_RE = re.compile(r"https?://\S+", re.I)
DIRECT_URL_CRAWLERS = {"stealth_browser", "playwright_stealth"}
CHALLENGE_TITLE_MARKERS = ("access denied", "attention required", "captcha", "just a moment")
CHALLENGE_TEXT_MARKERS = (
    "verify you are human",
    "checking your browser",
    "enable javascript and cookies to continue",
    "cloudflare ray id",
)

PERSON_FIELD_SPECS: tuple[tuple[str, tuple[str, ...], bool], ...] = (
    ("이름", ("이름", "성명", "name", "person_name", "korean_name"), False),
    ("영문명", ("영문명", "영문 이름", "english_name", "englishName", "name_en", "eng_name"), False),
    ("직책", ("직책", "직위", "title", "position", "role", "job_title"), False),
    ("부서", ("부서", "소속", "department", "dept", "team", "division"), False),
    ("이메일", ("이메일", "메일", "email", "mail", "email_address"), False),
    ("전화번호", ("전화번호", "연락처", "휴대폰", "phone", "telephone", "mobile", "tel", "phone_number"), False),
)

COMPANY_FIELD_SPECS: tuple[tuple[str, tuple[str, ...], bool], ...] = (
    ("회사명", COMPANY_NAME_FIELDS, False),
    ("별칭", ("별칭", "공식별칭", "aliases", "official_aliases", "nameEn"), True),
    ("국가", ("국가", "country", "countryCode", "country_code"), False),
    ("학교", ("학교", "학력", "school", "schools", "university", "college", "대학교", "대학"), False),
    ("사업자번호", ("사업자번호", "사업자등록번호", "business_registration_number", "business_number", "businessNumber", "biz_no", "brn"), False),
    ("법인번호", ("법인번호", "법인등록번호", "corporate_registration_number", "corporate_number", "corporateNumber", "corp_no", "crn", "jurirNo"), False),
    ("대표자", ("대표자", "대표자명", "대표명", "대표", "ceo_name", "ceo", "representative", "representative_name"), False),
    ("설립일", ("설립일", "founded_at", "founded_date", "established_at", "established"), False),
    ("상장여부", ("상장여부", "상장", "listed", "is_listed", "listing_status"), False),
    ("업종", ("업종", "산업", "industry", "sector", "business_type", "ksicName"), False),
    ("특허/인증", ("특허/인증", "특허", "인증", "patents_certifications", "patents", "certifications", "ip"), True),
    ("주소", ("주소", "소재지", "address", "addr", "location"), False),
    ("주요제품/서비스", ("주요제품/서비스", "주요제품", "주요서비스", "products_services", "main_products_services", "mainProducts", "products", "services"), True),
    ("홈페이지", ("홈페이지", "웹사이트", "homepage", "home_page", "website", "url", "site"), False),
)

TOPLEVEL_SKIP_KEYS = {
    "query",
    "target",
    "subject",
    "reference",
    "person",
    "Person",
    "person_data",
    "company",
    "Company",
    "company_data",
    "limit",
    "start",
    "llm_confidence",
    "include_llm_confidence",
    "article_sentiment",
    "providers",
    "provider",
    "vertical",
    "type",
    "categories",
    "category",
    "serp_limit",
    "book_limit",
    "max_queries_per_source",
    "crawler",
    "fallback_crawler",
    "crawl_top",
    "crawl_limit",
    "crawl_business_news",
    "url",
    "intent",
}


def normalize_key(value: object) -> str:
    return re.sub(r"[\s_\-./]+", "", str(value or "").strip().lower())


def mapping_or_empty(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def as_text_values(value: object) -> list[str]:
    if value in (None, "", [], {}):
        return []
    if isinstance(value, Mapping):
        values: list[str] = []
        for item in value.values():
            values.extend(as_text_values(item))
        return values
    if isinstance(value, (list, tuple, set)):
        values: list[str] = []
        for item in value:
            values.extend(as_text_values(item))
        return values
    text = compact_text(value)
    return [text] if text else []


def dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        text = compact_text(value)
        if not text:
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(text)
    return result


def pick_field_value(sources: list[Mapping[str, object]], aliases: tuple[str, ...], *, as_list: bool) -> object:
    normalized = {normalize_key(alias) for alias in aliases}
    collected: list[str] = []
    for source in sources:
        for key, value in source.items():
            if normalize_key(key) not in normalized:
                continue
            collected.extend(as_text_values(value))
    values = dedupe(collected)
    if as_list:
        return values
    return values[0] if values else ""


def build_structured_entities(payload: Mapping[str, object]) -> tuple[dict[str, object], dict[str, object]]:
    reference_payload = mapping_or_empty(payload.get("reference"))
    top_level = {
        key: value
        for key, value in payload.items()
        if key not in TOPLEVEL_SKIP_KEYS
    }
    person_sources = [
        top_level,
        mapping_or_empty(reference_payload.get("person") or reference_payload.get("Person")),
        mapping_or_empty(payload.get("person") or payload.get("Person") or payload.get("person_data")),
    ]
    company_sources = [
        top_level,
        mapping_or_empty(reference_payload.get("company") or reference_payload.get("Company")),
        mapping_or_empty(payload.get("company") or payload.get("Company") or payload.get("company_data")),
    ]

    person: dict[str, object] = {}
    for canonical, aliases, as_list in PERSON_FIELD_SPECS:
        value = pick_field_value(person_sources, aliases, as_list=as_list)
        if value not in ("", [], None):
            person[canonical] = value

    company: dict[str, object] = {}
    for canonical, aliases, as_list in COMPANY_FIELD_SPECS:
        value = pick_field_value(company_sources, aliases, as_list=as_list)
        if value not in ("", [], None):
            company[canonical] = value
    if not company.get("회사명"):
        nested_name = pick_field_value(company_sources[1:], ("name",), as_list=False)
        if nested_name:
            company["회사명"] = nested_name
    if not company.get("회사명"):
        names = company_names_from_payload(payload)
        if names:
            company["회사명"] = names[0]
    return person, company


def query_terms_for_purpose(person: Mapping[str, object], company: Mapping[str, object], purpose: str) -> list[str]:
    person_name = dedupe(as_text_values(person.get("이름")) + as_text_values(person.get("영문명")))
    company_name = dedupe([company_search_name(value) for value in as_text_values(company.get("회사명"))])
    role_terms = dedupe(as_text_values(person.get("직책")) + as_text_values(person.get("부서")) + as_text_values(company.get("업종")))

    if purpose == "profile":
        return dedupe(company_name + person_name + role_terms[:1])
    if purpose == "news":
        return dedupe(company_name + person_name + role_terms[:2])
    if purpose == "social":
        return dedupe(person_name + company_name + role_terms[:2])
    return dedupe(person_name + company_name + role_terms[:2])


def build_query(payload: Mapping[str, object], person: Mapping[str, object], company: Mapping[str, object], purpose: str) -> str:
    for key in ("query", "target", "subject"):
        text = compact_text(payload.get(key))
        if text:
            names = as_text_values(company.get("회사명")) + company_names_from_payload(payload)
            return company_search_query(text, names)[:MAX_QUERY_LENGTH]
    query = " ".join(query_terms_for_purpose(person, company, purpose))
    return compact_text(query)[:MAX_QUERY_LENGTH]


def prepare_payload(payload: Mapping[str, object], purpose: str) -> dict[str, object]:
    person, company = build_structured_entities(payload)
    query = build_query(payload, person, company, purpose)
    if not query and purpose != "profile" and not payload.get("url"):
        raise ValueError("query or identifying person/company fields are required")
    prepared = dict(payload)
    if person:
        prepared["person"] = person
    if company:
        prepared["company"] = company
    if query:
        prepared["query"] = query
    return prepared


def company_news_payload(payload: Mapping[str, object]) -> dict[str, object]:
    """Public news boundary; caller fields cannot enable detailed person search."""
    _, company = build_structured_entities(payload)
    company = news_company_identity(company)
    prepared: dict[str, object] = {"news_target_mode": "company"}
    if company:
        prepared["company"] = company
    if company.get("회사명"):
        prepared["query"] = build_query({}, {}, company, "news")
    else:
        query = build_query(payload, {}, {}, "news")
        if query:
            prepared["query"] = query
        elif not payload.get("url"):
            raise ValueError("company name, query or url is required for company news")
    for option in ("limit", "crawl_business_news", "url", "crawler", "fallback_crawler"):
        if option in payload:
            prepared[option] = payload[option]
    return prepared


def normalize_complete_purpose(purpose: str) -> str:
    return compact_text(purpose).lower().replace("_", "-").replace(" ", "-")


def endpoint_for_purpose(purpose: str) -> str:
    purpose = normalize_complete_purpose(purpose)
    if purpose not in NOTEAPP_COMPLETE_PURPOSES:
        raise ValueError("unsupported noteapp complete purpose")
    return f"/v1/complete/{purpose}"


def clamp_limit(value: object, default: int = DEFAULT_LIMIT) -> int:
    try:
        parsed = int(value or default)
    except (TypeError, ValueError):
        parsed = default
    return max(1, min(parsed, 10))


def host_label(url: object) -> str:
    parsed = urlparse(str(url or ""))
    host = parsed.netloc.lower().strip()
    if host.startswith("www."):
        host = host[4:]
    return host


def host_matches_suffix(host: str, suffixes: tuple[str, ...]) -> bool:
    return any(host == suffix or host.endswith(f".{suffix}") for suffix in suffixes)


def news_candidate_allowed(record: Mapping[str, object]) -> bool:
    raw = raw_map(record)
    urls = (
        record.get("url"),
        raw.get("originallink"),
        raw.get("link"),
        raw.get("displayLink"),
    )
    return not any(host_matches_suffix(host_label(url), NEWS_EXCLUDED_HOST_SUFFIXES) for url in urls)


def korean_business_news_source(value: object) -> str:
    host = host_label(value) or compact_text(value).lower().removeprefix("www.")
    for suffix, source_name in KOREAN_BUSINESS_NEWS_SOURCES.items():
        if host_matches_suffix(host, (suffix,)):
            return source_name
    return ""


def news_company_name(value: object) -> str:
    return company_search_name(value)


def news_company_identity(company: Mapping[str, object]) -> dict[str, str]:
    """Only supplied corporate identifiers; no caller/person/account context."""
    identity = {"회사명": news_company_name(company.get("회사명"))}
    for field in ("업종", "홈페이지", "주소", "주요제품/서비스", "사업자번호", "법인번호", "대표자", "별칭", "국가"):
        value = "; ".join(as_text_values(company.get(field)))[:500]
        if value:
            identity[field] = value
    if not academic_news_scope(company, {}) and academic_news_scope(identity, {}):
        # A legal-company marker can distinguish a research business from an
        # institution. Keep that supplied evidence in target and cache identity.
        identity["회사명"] = compact_text(company.get("회사명"))[:500]
    return identity


def news_representative(company: Mapping[str, object]) -> str:
    # Joint representatives may be supplied as a list or separated names. Use
    # the first known representative; the company-only query retains coverage.
    for value in as_text_values(company.get("대표자")):
        for name in re.split(r"[,/;·|]", value):
            name = compact_text(name)
            if name and name.casefold() not in {"-", "없음", "미상", "미확인", "unknown", "null", "none", "n/a"}:
                return name
    return ""


def news_search_queries(
    prepared: Mapping[str, object], *, provider: str = "serper", now: datetime | None = None,
) -> list[str]:
    # Google News otherwise fills a small page with old interviews. Ask for
    # the same window that the publication-date gate checks, then verify the
    # returned dates normally: a search operator is not publication evidence.
    cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=NEWS_RECENCY_DAYS)).date()
    suffix = f" after:{cutoff.isoformat()}" if provider == "serper" else ""
    phrase_chars = min(240, (MAX_QUERY_LENGTH - len(suffix) - 5) // 2)
    company = mapping_or_empty(prepared.get("company"))
    person = mapping_or_empty(prepared.get("person"))
    company_target = next((name for value in as_text_values(company.get("회사명"))
                           if (name := news_company_name(value))), "")
    target = company_target or next(iter(as_text_values(person.get("이름")) + as_text_values(person.get("영문명"))), "")
    if not target:
        query = compact_text(prepared.get("query"))
        if not query:
            return []
        if provider == "serper" and (match := re.search(r"\bafter:([^\s]+)", query, re.I)):
            try:
                after = datetime.fromisoformat(match[1]).date()
            except ValueError:
                after = cutoff
            if after < cutoff or match[1] != after.isoformat():
                query = query[:match.start()] + "after:" + max(after, cutoff).isoformat() + query[match.end():]
            return [query[:MAX_QUERY_LENGTH]]
        if provider != "serper" and re.search(r"\b(?:after|before):", query, re.I):
            return [query[:MAX_QUERY_LENGTH]]
        return [query[:MAX_QUERY_LENGTH - len(suffix)] + suffix]
    # Both providers already use their news endpoint. Literal 'news/article'
    # suffixes dilute the entity query instead of selecting a news vertical.
    def phrase(value: str) -> str:
        return '"' + compact_text(value).replace('"', '')[:phrase_chars] + '"'
    broad = phrase(target)
    if prepared.get("news_target_mode") != "company" and company_target and (scope := academic_news_scope(company, person)):
        scoped_person = scope["person"]
        names = dedupe(as_text_values(scoped_person.get("이름")) + as_text_values(scoped_person.get("영문명")))
        unit = scoped_person.get("부서", "")
        variants = [f"{broad} {phrase(name)}" for name in names[:1]]
        if research_unit_name(unit):
            variants.append(f"{broad} {phrase(unit)}")
        if not research_unit_name(unit) and (research_unit_name(company_target) or research_institution(company)):
            variants.append(broad)
        return [value + suffix for value in variants]
    representative = news_representative(company) if company_target else ""
    if not representative:
        return [broad + suffix]
    # Naver accepts a company phrase plus a name; Google gets two exact phrases
    # so a multiword representative name remains one identity constraint.
    name = compact_text(representative).replace('"', '')[:phrase_chars]
    precise = f"{broad} {name}" if provider == "naver_news" else f"{broad} {phrase(name)}"
    return [precise + suffix, broad + suffix]


def news_identity_terms(prepared: Mapping[str, object]) -> list[str]:
    company = mapping_or_empty(prepared.get("company"))
    company_names = as_text_values(company.get("회사명"))
    if company_names:
        aliases = [alias.strip() for value in as_text_values(company.get("별칭")) for alias in value.split(";") if alias.strip()]
        names = dedupe(company_names + aliases + [news_company_name(value) for value in company_names + aliases])
        # Registrations and press disagree on spacing ('SK 하이닉스' vs 'SK하이닉스'). Spacing is not
        # identity, so the joined spelling is an alias too; word boundaries still apply when matching.
        names = dedupe(names + [joined for name in names
                                if (joined := re.sub(r"\s+", "", name)) != name and len(joined) >= 3])
        # The bare group name is intentionally group-wide; a specific member
        # (e.g. 한국후지필름) must never match a different company's prefix.
        # Source: https://recruit.lotte.co.kr/companylife/affiliate (2026-09-22).
        if any(name in {"롯데", "롯데그룹"} for name in names):
            names += ["롯데", "롯데그룹", "롯데지주", "롯데하이마트", "롯데칠성음료", "롯데백화점", "롯데百",
                      "롯데마트", "롯데쇼핑", "롯데월드", "롯데케미칼", "롯데건설", "롯데호텔", "롯데렌탈"]
        if prepared.get("news_target_mode") != "company" and (scope := academic_news_scope(company, prepared.get("person"))):
            names += [value for field, value in scope["person"].items()
                      if field in {"이름", "영문명", "부서"}]
        return dedupe(names)
    person = mapping_or_empty(prepared.get("person"))
    return dedupe(as_text_values(person.get("이름")) + as_text_values(person.get("영문명")))


def parse_news_datetime(value: object, *, now: datetime | None = None) -> datetime | None:
    text = compact_text(value)
    if not text:
        return None
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        parsed = None
    if parsed is None:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
    if parsed is None:
        for date_format in ("%b %d, %Y", "%B %d, %Y", "%Y. %m. %d.", "%Y.%m.%d."):
            try:
                parsed = datetime.strptime(text, date_format)
                break
            except ValueError:
                continue
    if parsed is None:
        relative = re.fullmatch(r"(\d+)\s*(minute|hour|day|week|month|year)s?\s+ago", text, re.I)
        korean_relative = re.fullmatch(r"(\d+)\s*(분|시간|일|주|개월|년)\s*전", text)
        match = relative or korean_relative
        if match:
            unit_days = {
                "minute": 1 / 1440,
                "hour": 1 / 24,
                "day": 1,
                "week": 7,
                "month": 30,
                "year": 365,
                "분": 1 / 1440,
                "시간": 1 / 24,
                "일": 1,
                "주": 7,
                "개월": 30,
                "년": 365,
            }
            current = now or datetime.now(timezone.utc)
            parsed = current - timedelta(days=int(match.group(1)) * unit_days[match.group(2).lower()])
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def news_record_datetime(record: Mapping[str, object], *, now: datetime | None = None) -> datetime | None:
    raw = raw_map(record)
    # Relative dates belong to the observation time, not each subsequent cache hit.
    observed = parse_news_datetime(record.get("retrieved_at")) or now
    return parse_news_datetime(
        record.get("published_at") or raw.get("pubDate") or raw.get("pubdate") or raw.get("date"),
        now=observed,
    )


def news_record_matches_identity(
    record: Mapping[str, object], terms: list[str], *, title_only: bool = False
) -> bool:
    if not terms:
        return True
    raw = raw_map(record)
    provider_title = raw.get("title")
    # Naver highlights <b>회사</b>BI. Generic HTML-to-text inserts a space at
    # </b>, falsely making a different company's suffix look like a word boundary.
    title = compact_text(unescape(re.sub(r"<[^>]+>", "", provider_title))) if isinstance(provider_title, str) and provider_title else record_title(record)
    text_parts = [title]
    if not title_only:
        text_fields = (
            "snippet", "description", "summary", "text", "text_preview", "article_text_preview",
            "content", "body", "articleBody", "article_body", "markdown",
        )
        for source in (record, raw):
            for field in text_fields:
                value = source.get(field)
                if isinstance(value, str) and value:
                    text_parts.append(compact_text(unescape(re.sub(r"<[^>]+>", "", value[:20000]))))
    text = " ".join(text_parts)
    text = text.casefold()
    for term in terms:
        needle = compact_text(term).casefold()
        if not needle:
            continue
        start = text.find(needle)
        while start >= 0:
            end = start + len(needle)
            left_boundary = start == 0 or not text[start - 1].isalnum()
            right_boundary = end == len(text) or not text[end].isalnum()
            korean_particle = bool(re.match(r"(?:은|는|이|가|의|와|과|도|에|에서|로|으로|에는|에게|서|만)(?:$|[^\w])", text[end:]))
            if left_boundary and (right_boundary or korean_particle):
                return True
            start = text.find(needle, start + 1)
    return False


def news_record_is_eligible(
    record: Mapping[str, object],
    *,
    identity_terms: list[str],
    cutoff: datetime,
    now: datetime,
    business_only: bool = False,
    identity_title_only: bool = False,
) -> bool:
    if not _news_record_matches_base_policy(
        record,
        identity_terms=identity_terms,
        cutoff=cutoff,
        now=now,
        business_only=business_only,
        identity_title_only=identity_title_only,
    ):
        return False
    return not bool(assess_news_quality(record).get("is_noise"))


def _news_record_matches_base_policy(
    record: Mapping[str, object],
    *,
    identity_terms: list[str],
    cutoff: datetime,
    now: datetime,
    business_only: bool = False,
    identity_title_only: bool = False,
) -> bool:
    return news_base_rejection_reason(record, identity_terms=identity_terms, cutoff=cutoff, now=now,
                                      business_only=business_only, identity_title_only=identity_title_only) is None


def news_base_rejection_reason(
    record: Mapping[str, object], *, identity_terms: list[str], cutoff: datetime, now: datetime,
    business_only: bool = False, identity_title_only: bool = False,
) -> str | None:
    raw = raw_map(record)
    if not news_candidate_allowed(record):
        return "excluded_source"
    if not news_record_matches_identity(record, identity_terms, title_only=identity_title_only):
        return "identity_mismatch"
    if business_only and not any(
        korean_business_news_source(value)
        for value in (record.get("url"), raw.get("originallink"), raw.get("link"), raw.get("displayLink"))
    ):
        return "not_business_source"
    published = news_record_datetime(record, now=now)
    if published is None:
        return "unverifiable_date"
    if published < cutoff:
        return "outside_recency_window"
    if published > now + timedelta(days=1):
        return "future_date"
    return None


def finalize_news_records(
    records: list[dict[str, object]], *, now: datetime, limit: int, identity_terms: list[str] | None = None,
    preserve_order: bool = False,
) -> list[dict[str, object]]:
    def sort_key(record: Mapping[str, object]) -> tuple[datetime, bool]:
        raw = raw_map(record)
        is_business_news = any(
            korean_business_news_source(value)
            for value in (record.get("url"), raw.get("originallink"), raw.get("link"), raw.get("displayLink"))
        )
        return news_record_datetime(record, now=now) or datetime.min.replace(tzinfo=timezone.utc), is_business_news

    unique: list[dict[str, object]] = []
    for record in (records if preserve_order else sorted(records, key=sort_key, reverse=True)):
        # Retrieval deduplicates source identity only. Similar headlines can be
        # different contracts, periods or follow-up developments; final event
        # approval owns semantic grouping after relevance has been established.
        source_url = canonicalize_url(str(raw_map(record).get("originallink") or record.get("url") or ""))
        duplicate = next((kept for kept in unique if source_url and source_url ==
            canonicalize_url(str(raw_map(kept).get("originallink") or kept.get("url") or ""))), None)
        if duplicate is not None:
            duplicate.setdefault("alternate_article_urls", []).append(str(record.get("url") or ""))
            continue
        unique.append({**record, "alternate_article_urls": list(record.get("alternate_article_urls") or [])})
    return unique[:limit]


def bounded_remaining_seconds(deadline: float, cap: float) -> float:
    return max(0.0, min(cap, deadline - time.monotonic()))


def cap_client_timeout(client: object, timeout_seconds: float) -> object:
    if not hasattr(client, "timeout"):
        return client
    try:
        current = float(getattr(client, "timeout"))
    except (TypeError, ValueError):
        current = timeout_seconds
    setattr(client, "timeout", min(current, timeout_seconds))
    return client


def first_year(*values: object) -> str:
    for value in values:
        for text in as_text_values(value):
            normalized = compact_text(text).replace("\\n", "\n")
            if len(normalized) >= 4 and normalized[:4].isdigit() and normalized[:4].startswith(("19", "20")):
                return normalized[:4]
            match = YEAR_RE.search(normalized)
            if match:
                return match.group(0)
    return ""


def record_title(record: Mapping[str, object]) -> str:
    return compact_text(record.get("title"))


def record_snippet(record: Mapping[str, object]) -> str:
    return compact_text(record.get("snippet"))


def raw_map(record: Mapping[str, object]) -> Mapping[str, object]:
    return mapping_or_empty(record.get("raw_payload_json"))


def keep_present(values: Mapping[str, object]) -> dict[str, object]:
    return {key: value for key, value in values.items() if value not in (None, "", [], {})}


def thumbnail_urls_from_item(item: Mapping[str, object]) -> list[str]:
    urls: list[str] = []

    def visit(value: object, image_context: bool = False) -> None:
        if isinstance(value, Mapping):
            for key, child in value.items():
                normalized = normalize_key(key)
                visit(child, image_context or any(token in normalized for token in ("image", "thumbnail", "thumb", "picture")))
            return
        if isinstance(value, (list, tuple, set)):
            for child in value:
                visit(child, image_context)
            return
        if not image_context:
            return
        text = str(value or "").strip()
        parsed = urlparse(text)
        if parsed.scheme in {"http", "https"} and parsed.netloc and text not in urls:
            urls.append(text)

    visit(item)
    return urls


def _contains_identity_value(values: object, text: object) -> bool:
    haystack = normalize_key(text)
    if not haystack:
        return False
    return any(normalize_key(value) and normalize_key(value) in haystack for value in as_text_values(values))


def _collect_named_values(value: object, names: tuple[str, ...]) -> list[str]:
    wanted = {normalize_key(name) for name in names}
    found: list[str] = []
    if isinstance(value, Mapping):
        for key, child in value.items():
            if normalize_key(key) in {"matchedfilters", "searchfilters", "request", "reference", "query", "queryintent", "scores", "identitymatch"}:
                continue
            if normalize_key(key) in wanted:
                found.extend(as_text_values(child))
            else:
                found.extend(_collect_named_values(child, names))
    elif isinstance(value, (list, tuple, set)):
        for child in value:
            found.extend(_collect_named_values(child, names))
    return dedupe(found)


def _item_raw_payload(item: Mapping[str, object]) -> Mapping[str, object]:
    raw = item.get("raw_payload_json") or item.get("raw_payload")
    return raw if isinstance(raw, Mapping) else {}


def _reference_identity_fields(reference: Mapping[str, object]) -> tuple[list[str], list[str], list[str], list[str]]:
    person, company = build_structured_entities(reference)
    names = dedupe(as_text_values(person.get("이름")) + as_text_values(person.get("영문명")))
    companies = dedupe([alias for name in as_text_values(company.get("회사명")) for alias in company_name_aliases(name)])
    contexts = dedupe(
        companies
        + as_text_values(company.get("학교"))
        + as_text_values(person.get("직책"))
        + as_text_values(person.get("부서"))
    )
    schools = dedupe(as_text_values(company.get("학교")))
    return names, contexts, companies, schools


def _labelled_values(text: object, labels: tuple[str, ...]) -> list[str]:
    wanted = {normalize_key(label) for label in labels}
    values: list[str] = []
    for line in str(text or "").replace("|", "\n").splitlines():
        left, separator, right = line.partition(":")
        if separator and normalize_key(left) in wanted:
            values.append(right.strip())
    return dedupe(values)


def _cooccurs(values_left: object, values_right: object, text: object) -> bool:
    segments = str(text or "")
    for separator in ("\n", "|", ".", "。", "!", "！", "?", "？"):
        segments = segments.replace(separator, "\n")
    return any(
        _contains_identity_value(values_left, segment) and _contains_identity_value(values_right, segment)
        for segment in segments.splitlines()
        if segment.strip()
    )


def _publication_identity_label(item: Mapping[str, object], reference: Mapping[str, object]) -> str | None:
    names, _contexts, companies, schools = _reference_identity_fields(reference)
    raw = _item_raw_payload(item)
    author_values = dedupe(
        as_text_values(item.get("author_role"))
        + _collect_named_values(raw, ("author", "authors", "writer", "creator", "author_name", "authorName"))
    )
    author_text = " ".join(author_values)
    if not _contains_identity_value(names, author_text):
        return None
    publication_contexts = dedupe(companies + schools)
    if not publication_contexts:
        return "A"
    context_values = dedupe(
        author_values
        + as_text_values(item.get("summary"))
        + as_text_values(item.get("description"))
        + _collect_named_values(
            raw,
            ("affiliation", "affiliations", "institution", "organization", "company", "companyName", "school", "university"),
        )
    )
    return "A" if _contains_identity_value(publication_contexts, " ".join(context_values)) else "D"


def _award_identity_label(item: Mapping[str, object], reference: Mapping[str, object]) -> str | None:
    names, contexts, _companies, _schools = _reference_identity_fields(reference)
    raw = _item_raw_payload(item)
    description = " ".join(as_text_values(item.get("description")))
    recipient_values = dedupe(
        _labelled_values(description, ("성명", "수상자", "수상인", "recipient", "awardee", "winner"))
        + _collect_named_values(raw, ("recipient", "recipient_name", "awardee", "winner", "person_name", "person"))
    )
    if not recipient_values or not _contains_identity_value(names, " ".join(recipient_values)):
        return None
    if not contexts:
        return "A"
    context_text = " ".join(
        [
            description,
            " ".join(_labelled_values(description, ("소속", "기관", "affiliation", "organization", "company"))),
            " ".join(_collect_named_values(raw, ("affiliation", "organization", "company", "companyName", "institution"))),
        ]
    )
    return "A" if _contains_identity_value(contexts, context_text) else "D"


def _social_identity_label(item: Mapping[str, object], reference: Mapping[str, object]) -> str | None:
    names, _contexts, companies, schools = _reference_identity_fields(reference)
    contexts = dedupe(companies + schools)
    raw = _item_raw_payload(item)
    platform = compact_text(item.get("platform")).lower()
    if platform == "linkedin":
        owner_values = _collect_named_values(raw, ("name", "fullName", "profileName", "firstName", "lastName"))
        owner_text = " ".join(owner_values + as_text_values(item.get("title")))
    else:
        owner_values = _collect_named_values(raw, ("channelTitle", "channelName", "owner", "creator"))
        if not owner_values:
            return "D" if _contains_identity_value(names, item.get("title")) else None
        owner_text = " ".join(owner_values)
    if not _contains_identity_value(names, owner_text):
        return None
    if platform == "linkedin" and item.get("verification_status") == "unverified":
        return "D"
    if not contexts:
        return "A" if platform == "linkedin" else "D"
    context_text = " ".join(
        as_text_values(item.get("title"))
        + as_text_values(item.get("snippet"))
        + _collect_named_values(
            raw,
            (
                "headline",
                "occupation",
                "currentPosition",
                "company",
                "companyName",
                "currentCompany",
                "currentCompanies",
                "school",
                "schools",
                "university",
                "description",
                "channelDescription",
            ),
        )
    )
    return "A" if _contains_identity_value(contexts, context_text) else "D"


def _profile_identity_label(item: Mapping[str, object], reference: Mapping[str, object]) -> str | None:
    names, _contexts, companies, schools = _reference_identity_fields(reference)
    contexts = dedupe(companies + schools)
    raw = _item_raw_payload(item)
    crawl = mapping_or_empty(raw.get("profile_crawl") or raw.get("crawl"))
    profile_text = " ".join(
        as_text_values(item.get("title"))
        + as_text_values(item.get("education"))
        + as_text_values(item.get("career_history"))
        + _collect_named_values(crawl, ("title", "text_preview", "text"))
    )
    if not _contains_identity_value(names, profile_text):
        return None
    if not contexts:
        return "A"
    context_text = " ".join(
        as_text_values(item.get("education"))
        + as_text_values(item.get("career_history"))
        + _collect_named_values(crawl, ("text_preview", "text"))
    )
    return "A" if _contains_identity_value(contexts, context_text) else "D"


def _company_homepage_identity_label(item: Mapping[str, object], reference: Mapping[str, object]) -> str | None:
    company = mapping_or_empty(reference.get("company"))
    companies = as_text_values(company.get("회사명"))
    evidence = " ".join(
        as_text_values(item.get("title"))
        + as_text_values(item.get("text_preview"))
        + as_text_values(item.get("homepage_url"))
    )
    if _contains_identity_value(companies, evidence):
        return "C"
    requested_hosts = {host_label(value) for value in as_text_values(company.get("홈페이지")) if host_label(value)}
    return "C" if host_label(item.get("homepage_url")) in requested_hosts else None


def _news_identity_label(item: Mapping[str, object], reference: Mapping[str, object]) -> str | None:
    names, contexts, companies, _schools = _reference_identity_fields(reference)
    crawl = mapping_or_empty(mapping_or_empty(item.get("raw_payload_json")).get("business_news_crawl"))
    evidence_parts = (
        as_text_values(item.get("title"))
        + as_text_values(item.get("snippet"))
        + as_text_values(item.get("_identity_text"))
        + as_text_values(crawl.get("text_preview"))
    )
    evidence_text = " ".join(evidence_parts)
    name_match = _contains_identity_value(names, evidence_text)
    company_match = _contains_identity_value(companies, evidence_text)
    company_keys = {normalize_key(company_value) for company_value in companies}
    context_values = [value for value in contexts if normalize_key(value) not in company_keys]
    if any(_cooccurs(names, companies, part) for part in evidence_parts):
        return "A"
    if name_match and any(_cooccurs(names, context_values, part) for part in evidence_parts):
        return "B"
    if name_match and contexts:
        return "D"
    return "D" if name_match else ("C" if company_match else None)


def purpose_identity_label(purpose: str, item: Mapping[str, object], reference: Mapping[str, object]) -> str | None:
    if purpose == "publication":
        return _publication_identity_label(item, reference)
    if purpose == "award":
        return _award_identity_label(item, reference)
    if purpose == "social":
        return _social_identity_label(item, reference)
    if purpose == "profile":
        return _profile_identity_label(item, reference)
    if purpose == "news":
        return _news_identity_label(item, reference)
    if purpose == "company-homepage":
        return _company_homepage_identity_label(item, reference)
    return identity_label_for_result(reference, item)


def finalize_complete_items(result: dict[str, object]) -> None:
    request = mapping_or_empty(result.get("request"))
    reference = {
        "person": mapping_or_empty(request.get("person")),
        "company": mapping_or_empty(request.get("company")),
    }
    items = result.get("items")
    if not isinstance(items, list):
        return
    for item in items:
        if not isinstance(item, dict):
            continue
        scores = mapping_or_empty(item.get("scores"))
        identity_match = mapping_or_empty(scores.get("identity_match"))
        label = purpose_identity_label(str(result.get("purpose") or ""), item, reference)
        item["identity_label"] = label
        if isinstance(scores.get("identity_match"), dict):
            scores["identity_match"]["identity_label"] = label
        if result.get("purpose") == "news":
            selected = thumbnail_urls_from_item({"thumb_urls": item.get("thumb_urls")})
            thumb_urls = dedupe(selected + thumbnail_urls_from_item(item))
            item["thumb_urls"] = thumb_urls
            item["primary_thumb_url"] = thumb_urls[0] if thumb_urls else None


def score_summary_from_record(record: Mapping[str, object]) -> dict[str, object]:
    scores = keep_present(
        {
            "confidence": record.get("confidence"),
            "confidence_reason": record.get("confidence_reason"),
            "base_confidence": record.get("base_confidence"),
            "base_confidence_reason": record.get("base_confidence_reason"),
            "llm_confidence": record.get("llm_confidence"),
            "identity_match_score": record.get("identity_match_score"),
            "identity_match": record.get("identity_match"),
            "policy_risk": record.get("policy_risk"),
            "processing_status": record.get("processing_status"),
        }
    )
    identity = mapping_or_empty(record.get("identity_match"))
    if identity and "identity_match_score" not in scores and identity.get("score") is not None:
        scores["identity_match_score"] = identity.get("score")
    return scores


def score_summary_from_candidate(candidate: Mapping[str, object]) -> dict[str, object]:
    identity = mapping_or_empty(candidate.get("identity_match"))
    primary_record = mapping_or_empty(candidate.get("primary_record"))
    scores = keep_present(
        {
            "workflow_score": candidate.get("workflow_score"),
            "workflow_score_reasons": candidate.get("workflow_score_reasons"),
            "identity_match_score": identity.get("score") if identity else None,
            "identity_match": identity,
            "llm_confidence": candidate.get("llm_confidence"),
            "rank": candidate.get("rank"),
            "evidence_count": candidate.get("evidence_count"),
        }
    )
    source_record_scores = score_summary_from_record(primary_record)
    if source_record_scores:
        scores["source_record"] = source_record_scores
    return scores


def raw_payload_from_record(record: Mapping[str, object], scores: Mapping[str, object]) -> dict[str, object]:
    return {
        "record": {
            "result_id": record.get("result_id"),
            "source": record.get("source"),
            "source_type": record.get("source_type"),
            "url": record.get("url"),
            "canonical_url": record.get("canonical_url"),
            "published_at": record.get("published_at"),
            "retrieved_at": record.get("retrieved_at"),
            "query": record.get("query"),
            "query_intent": record.get("query_intent"),
            "raw_payload_json": dict(raw_map(record)),
        },
        "scores": dict(scores),
    }


def raw_payload_from_candidate(candidate: Mapping[str, object], scores: Mapping[str, object]) -> dict[str, object]:
    primary_record = mapping_or_empty(candidate.get("primary_record"))
    return {
        "candidate": keep_present(
            {
                "candidate_id": candidate.get("candidate_id"),
                "category": candidate.get("category"),
                "source": candidate.get("source"),
                "source_label": candidate.get("source_label"),
                "source_url": candidate.get("source_url"),
                "providers": candidate.get("providers"),
                "queries": candidate.get("queries"),
                "rank": candidate.get("rank"),
                "evidence_count": candidate.get("evidence_count"),
            }
        ),
        "primary_record": dict(primary_record),
        "scores": dict(scores),
    }


def subtask(
    name: str,
    *,
    provider: str,
    operation: str,
    count: int | None = None,
    elapsed_seconds: float | None = None,
    categories: list[str] | None = None,
) -> dict[str, object]:
    return keep_present(
        {
            "name": name,
            "provider": provider,
            "operation": operation,
            "status": "completed",
            "count": count,
            "elapsed_seconds": round(elapsed_seconds, 3) if elapsed_seconds is not None else None,
            "categories": categories,
        }
    )


def timed_subtask(
    name: str,
    *,
    provider: str,
    operation: str,
    callback: Callable[[], Any],
    categories: list[str] | None = None,
) -> tuple[Any, dict[str, object]]:
    started = time.monotonic()
    result = callback()
    count = None
    if isinstance(result, list):
        count = len(result)
    elif isinstance(result, Mapping):
        count = len(result.get("candidates") or result.get("items") or [])
    return result, subtask(
        name,
        provider=provider,
        operation=operation,
        count=count,
        elapsed_seconds=time.monotonic() - started,
        categories=categories,
    )


def synchronous_response_fields(subtasks: list[dict[str, object]]) -> dict[str, object]:
    return {
        "response_mode": "synchronous",
        "completion_status": "completed",
        "subtasks": subtasks,
    }


def news_items(records: list[dict[str, object]]) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    for record in records:
        raw = raw_map(record)
        scores = score_summary_from_record(record)
        source_url = raw.get("originallink") or record.get("url")
        quality = assess_news_quality(record)
        item = {
            "title": record_title(record),
            "source": host_label(source_url) or host_label(record.get("url")),
            "article_url": str(record.get("url") or ""),
            "snippet": record_snippet(record),
            "published_at": record.get("published_at"),
            "scores": scores,
            "raw_payload_json": raw_payload_from_record(record, scores),
            "news_quality": quality,
            "content_verification": {"status": "unverified", "reason": "search_metadata_only"},
            "alternate_article_urls": record.get("alternate_article_urls", []),
        }
        if record.get("article_text_preview"):
            item["article_text_preview"] = record["article_text_preview"]
        if record.get("search_ranking"):
            item["search_ranking"] = record["search_ranking"]
        if record.get("thumb_urls"):
            item["thumb_urls"] = record["thumb_urls"]
        items.append(item)
    return items


def news_item_crawl_url(item: Mapping[str, object]) -> str:
    raw_payload = mapping_or_empty(item.get("raw_payload_json"))
    record = mapping_or_empty(raw_payload.get("record"))
    provider_raw = mapping_or_empty(record.get("raw_payload_json"))
    return str(provider_raw.get("originallink") or item.get("article_url") or "").strip()


def business_news_source_for_item(item: Mapping[str, object]) -> str:
    for value in (item.get("source"), news_item_crawl_url(item), item.get("article_url")):
        if source := korean_business_news_source(value):
            return source
    return ""


def crawl_business_news_items(
    items: list[dict[str, object]],
    *,
    crawler_factory: CrawlerFactory,
    deadline: float,
) -> dict[str, object]:
    targets: list[tuple[dict[str, object], str, str]] = []
    for item in items:
        source = business_news_source_for_item(item)
        if not source:
            continue
        item["business_news_source"] = source
        targets.append((item, source, news_item_crawl_url(item)))

    selected = targets[:NEWS_BUSINESS_CRAWL_LIMIT]
    attempts: list[dict[str, object]] = []
    if not selected:
        return {"target_count": 0, "attempted_count": 0, "success_count": 0, "attempts": attempts}

    def crawl(url: str) -> CrawlResult:
        return crawler_factory(
            "auto",
            respect_robots=False,
            max_latency_seconds=NEWS_BUSINESS_CRAWL_MAX_LATENCY_SECONDS,
        ).crawl(url)

    executor = ThreadPoolExecutor(max_workers=len(selected))
    try:
        futures = {submit(executor, crawl, url): (item, source, url) for item, source, url in selected}
        done, _pending = wait(
            futures,
            timeout=bounded_remaining_seconds(deadline, NEWS_BUSINESS_CRAWL_BUDGET_SECONDS),
        )
        for future, (item, source, url) in futures.items():
            if future not in done:
                attempts.append({"url": url, "source": source, "status": "timed_out"})
                continue
            try:
                result = future.result()
            except Exception as exc:
                attempts.append({"url": url, "source": source, "status": "failed", "error": f"{type(exc).__name__}: {exc}"})
                continue

            text = compact_text(result.markdown or result.text)
            evidence = inspect_article_capture(result, str(item.get("title") or ""))
            item["content_verification"] = evidence
            if evidence.get("status") == "verified":
                text = str(evidence.get("text_preview") or "")
            bot_detection = mapping_or_empty(result.raw_payload.get("bot_detection"))
            failed = (
                crawl_failure(result)
                or bool(challenge_page_reason(result))
                or bool(bot_detection.get("detected"))
                or len(text) < NEWS_BUSINESS_CRAWL_MIN_TEXT_CHARS
                or evidence.get("status") == "rejected"
                or (bool(result.html) and evidence.get("status") != "verified")
            )
            crawl_payload = profile_crawl_payload(result)
            raw_payload = item.get("raw_payload_json")
            if isinstance(raw_payload, dict):
                raw_payload["business_news_crawl"] = crawl_payload
            if failed:
                attempts.append(
                    {
                        "url": url,
                        "source": source,
                        "status": "failed",
                        "crawler": result.crawler,
                        "text_length": len(text),
                        "error": result.error or challenge_page_reason(result) or "insufficient article text",
                    }
                )
                continue

            item["article_text_preview"] = text[:4000]
            item["thumb_urls"] = thumbnail_urls_from_item({"image_urls": result.image_urls})
            attempts.append(
                {
                    "url": url,
                    "source": source,
                    "status": "completed",
                    "crawler": result.crawler,
                    "text_length": len(text),
                }
            )
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    return {
        "target_count": len(targets),
        "attempted_count": len(selected),
        "success_count": sum(attempt.get("status") == "completed" for attempt in attempts),
        "attempts": attempts,
    }


def enrich_news_thumbnails(
    items: list[dict[str, object]],
    *,
    crawler_factory: CrawlerFactory,
    deadline: float | None = None,
) -> None:
    def crawl(item: Mapping[str, object]) -> tuple[list[str], dict[str, object]]:
        url = news_item_crawl_url(item)
        unavailable = {"status": "unverified", "reason": "fetch_unavailable"}
        if not url:
            return [], unavailable
        try:
            result = crawler_factory(
                "static",
                respect_robots=False,
                max_latency_seconds=NEWS_THUMBNAIL_MAX_LATENCY_SECONDS,
            ).crawl(url)
        except Exception:
            return [], unavailable
        if result.error or (isinstance(result.status_code, int) and result.status_code >= 400):
            return [], unavailable
        if challenge_page_reason(result):
            return [], {**unavailable, "reason": "blocked"}
        bot_detection = mapping_or_empty(result.raw_payload.get("bot_detection"))
        if bot_detection.get("detected"):
            return [], {**unavailable, "reason": "blocked"}
        return thumbnail_urls_from_item({"image_urls": result.image_urls}), inspect_article_capture(result, str(item.get("title") or ""))

    for item in items:
        item.setdefault("thumb_urls", [])
    if not items:
        return
    budget = NEWS_THUMBNAIL_BUDGET_SECONDS
    if deadline is not None:
        budget = bounded_remaining_seconds(deadline, NEWS_THUMBNAIL_BUDGET_SECONDS)
    if budget <= 0:
        return
    executor = ThreadPoolExecutor(max_workers=min(len(items), NEWS_THUMBNAIL_MAX_WORKERS))
    try:
        futures = {submit(executor, crawl, item): item for item in items}
        done, _pending = wait(futures, timeout=budget)
        for future in done:
            item = futures[future]
            try:
                images, evidence = future.result()
                item["thumb_urls"] = images
                item["content_verification"] = evidence
                if evidence.get("status") == "verified":
                    item["article_text_preview"] = evidence.get("text_preview", "")
            except Exception:
                item["thumb_urls"] = []
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


NEWS_EXHAUSTIVE_EVENT_ITEMS = 10


def approved_event_groups(items: list[dict[str, object]], identity_terms: list[str], *,
                          exhaustive: bool = False, diagnostics: dict | None = None) -> dict[int, str]:
    """Event group per approved article (position -> group); only Decisions-confirmed same events merge.

    Default: tfidf proposes candidate pairs for the existing same-event check. ``exhaustive`` (companies
    with overflowing coverage) sends every pair among the first articles, so differently worded reports of
    one event are compared too. On any failure each article stays its own event."""
    if len(items) < 2:
        return {}
    try:
        if exhaustive:
            head = items[:NEWS_EXHAUSTIVE_EVENT_ITEMS]
            pairs = [(i, j) for i in range(len(head)) for j in range(i + 1, len(head))]
            decisions, metadata = adjudicate_same_story_pairs(head, pairs, identity_terms=identity_terms)
            if diagnostics is not None:
                diagnostics.update({key: metadata.get(key) for key in (
                    "status", "candidate_pair_count", "decided_pair_count", "same_event_count",
                    "different_event_count", "uncertain_count", "latency_ms", "fallback_reason")
                    if key in metadata})
            parent = list(range(len(items)))
            def root(i: int) -> int:
                while parent[i] != i:
                    parent[i] = parent[parent[i]]
                    i = parent[i]
                return i
            for (left, right), same in decisions.items():
                if same is True:
                    parent[root(right)] = root(left)
            if not any(root(i) != i for i in range(len(items))):
                return {}
            return {order: f"event:{root(order)}" for order in range(len(items))}
        clustered = cluster_news_items(items, query=(identity_terms or [""])[0], identity_terms=identity_terms,
                                       embedding_model="", max_articles=len(items), adjudicate=True)
        annotated = clustered.get("items")
        adjudication = clustered.get("decision_adjudication")
        # Only Decisions-confirmed same events count; lexical similarity alone (similar headline
        # templates about different contracts) never removes an article.
        if (not isinstance(annotated, list) or len(annotated) != len(items) or not isinstance(adjudication, Mapping)
                or not adjudication.get("same_event_count")):
            return {}
        return {order: str(item.get("cluster_id") or f"single:{order}")
                for order, item in enumerate(annotated) if isinstance(item, Mapping)}
    except Exception:
        return {}


def crawl_news_identity_fallback(
    records: list[dict[str, object]],
    *,
    identity_terms: list[str],
    crawler_factory: CrawlerFactory,
    deadline: float,
) -> tuple[list[dict[str, object]], set[str]]:
    selected = records[:NEWS_IDENTITY_BODY_CRAWL_LIMIT]
    if not selected or not identity_terms:
        return [], set()
    budget = bounded_remaining_seconds(deadline, NEWS_IDENTITY_BODY_CRAWL_BUDGET_SECONDS)
    if budget <= 0:
        return [], set()

    def crawl(record: Mapping[str, object]) -> tuple[CrawlResult | None, str]:
        raw = raw_map(record)
        url = str(raw.get("originallink") or record.get("url") or "").strip()
        if urlparse(url).scheme not in {"http", "https"}:
            return None, ""
        try:
            result = crawler_factory(
                "static",
                respect_robots=False,
                max_latency_seconds=NEWS_THUMBNAIL_MAX_LATENCY_SECONDS,
            ).crawl(url)
        except Exception:
            return None, ""
        if (
            result.error
            or (isinstance(result.status_code, int) and result.status_code >= 400)
            or challenge_page_reason(result)
            or mapping_or_empty(result.raw_payload.get("bot_detection")).get("detected")
        ):
            return result, ""
        body = compact_text(result.markdown or result.text)[:20000]
        return result, body if len(body) >= 200 else ""

    executor = ThreadPoolExecutor(max_workers=min(NEWS_IDENTITY_BODY_CRAWL_MAX_WORKERS, len(selected)))
    futures = {submit(executor, crawl, record): record for record in selected}
    done, _pending = wait(futures, timeout=budget)
    matched: list[dict[str, object]] = []
    attempted_urls: set[str] = set()
    try:
        for future, record in futures.items():
            raw = raw_map(record)
            url = str(raw.get("originallink") or record.get("url") or "").strip()
            if urlparse(url).scheme in {"http", "https"}:
                attempted_urls.add(canonicalize_url(url))
            if future not in done:
                continue
            try:
                result, body = future.result()
            except Exception:
                continue
            if result is None:
                continue
            record["thumb_urls"] = thumbnail_urls_from_item({"image_urls": result.image_urls})
            if not body or not news_record_matches_identity({"title": "", "snippet": body}, identity_terms):
                continue
            record["article_text_preview"] = body[:4000]
            record["target_mention_contexts"] = news_mention_contexts(body, identity_terms)
            matched.append(record)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
    return matched, attempted_urls


def source_label_from_candidate(candidate: Mapping[str, object]) -> str:
    return compact_text(candidate.get("source_label") or candidate.get("source") or host_label(candidate.get("url")))


def description_from_candidate(candidate: Mapping[str, object], *, max_chars: int = 400) -> str:
    crawl_result = mapping_or_empty(candidate.get("crawl_result"))
    if crawl_result:
        text = compact_text(crawl_result.get("text_preview") or crawl_result.get("text") or "")
        if text:
            return text[:max_chars]
    primary_record = mapping_or_empty(candidate.get("primary_record"))
    text = record_snippet(primary_record)
    if text:
        return text[:max_chars]
    return record_title(primary_record)[:max_chars]


def publisher_from_candidate(candidate: Mapping[str, object]) -> str:
    primary_record = mapping_or_empty(candidate.get("primary_record"))
    raw = raw_map(primary_record)
    for key in ("publisher", "journal", "press", "agency", "organization"):
        value = compact_text(raw.get(key))
        if value:
            return value
    return source_label_from_candidate(candidate)


def author_role_from_candidate(candidate: Mapping[str, object]) -> str:
    primary_record = mapping_or_empty(candidate.get("primary_record"))
    raw = raw_map(primary_record)
    for key in ("author", "authors", "writer", "creator"):
        value = ", ".join(as_text_values(raw.get(key)))
        if value:
            return value
    return ""


def publication_items(result: Mapping[str, object]) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    for candidate in result.get("candidates") or []:
        if not isinstance(candidate, Mapping):
            continue
        if str(candidate.get("category") or "") not in {"books", "publications"}:
            continue
        scores = score_summary_from_candidate(candidate)
        item = {
            "title": compact_text(candidate.get("title")),
            "publisher": publisher_from_candidate(candidate),
            "publication_year": first_year(
                mapping_or_empty(candidate.get("primary_record")).get("published_at"),
                mapping_or_empty(raw_map(mapping_or_empty(candidate.get("primary_record")))).get("pubdate"),
                description_from_candidate(candidate),
                candidate.get("title"),
            ),
            "summary": description_from_candidate(candidate),
            "author_role": author_role_from_candidate(candidate),
            "url": str(candidate.get("url") or ""),
            "category": str(candidate.get("category") or ""),
            "scores": scores,
            "raw_payload_json": raw_payload_from_candidate(candidate, scores),
        }
        items.append(item)
    return items


def awarding_org_from_candidate(candidate: Mapping[str, object]) -> str:
    primary_record = mapping_or_empty(candidate.get("primary_record"))
    raw = raw_map(primary_record)
    for key in ("organization", "publisher", "press", "agency"):
        value = compact_text(raw.get(key))
        if value:
            return value
    label = source_label_from_candidate(candidate)
    return "대한민국 상훈" if label == "Republic of Korea honors" else label


def award_items(result: Mapping[str, object]) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    for candidate in result.get("candidates") or []:
        if not isinstance(candidate, Mapping):
            continue
        if str(candidate.get("category") or "") != "awards":
            continue
        description = description_from_candidate(candidate)
        scores = score_summary_from_candidate(candidate)
        items.append(
            {
                "award_name": compact_text(candidate.get("title")),
                "awarding_organization": awarding_org_from_candidate(candidate),
                "award_year": first_year(description, candidate.get("title")),
                "description": description,
                "url": str(candidate.get("url") or ""),
                "scores": scores,
                "raw_payload_json": raw_payload_from_candidate(candidate, scores),
            }
        )
    return items


def social_items(linkedin_result: Mapping[str, object], youtube_records: list[dict[str, object]]) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    for candidate in linkedin_result.get("candidates") or []:
        if not isinstance(candidate, Mapping):
            continue
        scores = score_summary_from_candidate(candidate)
        items.append(
            {
                "platform": "LinkedIn",
                "verification_status": candidate.get("verification_status", "not_evaluated"),
                "title": compact_text(candidate.get("title")),
                "published_at": mapping_or_empty(candidate.get("primary_record")).get("published_at"),
                "url": str(candidate.get("url") or ""),
                "scores": scores,
                "raw_payload_json": raw_payload_from_candidate(candidate, scores),
            }
        )
    for record in youtube_records:
        scores = score_summary_from_record(record)
        items.append(
            {
                "platform": "YouTube",
                "title": record_title(record),
                "published_at": record.get("published_at"),
                "url": str(record.get("url") or ""),
                "scores": scores,
                "raw_payload_json": raw_payload_from_record(record, scores),
            }
        )
    return items


def collapse_line(value: str) -> str:
    text = compact_text(value)
    text = re.sub(r"^[#>*\-\d.\s|]+", "", text).strip()
    return compact_text(text)


def normalized_lines(text: str) -> list[str]:
    lines: list[str] = []
    for raw in str(text or "").replace("\\n", "\n").splitlines():
        line = collapse_line(raw)
        if not line:
            continue
        if URL_RE.fullmatch(line):
            continue
        if len(line) > 220:
            continue
        lines.append(line)
    return dedupe(lines)


def extract_section(lines: list[str], headings: tuple[str, ...], stop_headings: tuple[str, ...]) -> list[str]:
    collected: list[str] = []
    active = False
    for line in lines:
        lower = line.casefold()
        if any(lower == heading.casefold() or lower.startswith(f"{heading.casefold()} ") for heading in headings):
            active = True
            inline = line.split(" ", 1)[1].strip() if " " in line else ""
            if inline:
                collected.append(inline)
            continue
        if active and any(lower == heading.casefold() or lower.startswith(f"{heading.casefold()} ") for heading in stop_headings):
            break
        if active:
            collected.append(line)
    return dedupe(collected)


def extract_profile_fields(markdown_text: str) -> dict[str, list[str]]:
    lines = normalized_lines(markdown_text)
    education = extract_section(lines, ("학력", "학력사항", "education"), ("경력", "경력사항", "약력", "career"))
    career = extract_section(lines, ("경력", "경력사항", "약력", "career"), ("학력", "학력사항", "education"))

    if not education:
        education = [
            line
            for line in lines
            if any(token in line for token in ("대학교", "대학원", "University", "College", "School"))
        ][:8]
    if not career:
        career = [
            line
            for line in lines
            if any(token in line for token in ("대표", "이사", "재직", "근무", "경력", "Career", "CEO", "Founder", "교수", "박사"))
        ][:10]
    return {
        "education": dedupe(education),
        "career_history": dedupe(career),
    }


def profile_fields_from_crawl(result: CrawlResult) -> dict[str, list[str]]:
    if result.markdown or not result.html:
        return extract_profile_fields(result.markdown or result.text or "")
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(result.html, "html.parser")
    for tag in soup(["script", "style", "noscript", "nav", "header", "footer"]):
        tag.decompose()
    profile = soup.select_one(".cm_content_wrap, .profile_info, .person_info")
    if urlparse(result.url).hostname == "search.naver.com" and profile is None:
        return {"education": [], "career_history": []}
    main = profile or soup.find("main") or soup.find("article") or soup.body or soup
    return extract_profile_fields(main.get_text("\n", strip=True))


def profile_crawl_usable(result: CrawlResult) -> bool:
    return not challenge_page_reason(result) and any(profile_fields_from_crawl(result).values())


def profile_crawl_payload(result: CrawlResult) -> dict[str, object]:
    text = compact_text(result.text)
    return {
        "url": result.url,
        "canonical_url": result.canonical_url,
        "crawler": result.crawler,
        "title": result.title,
        "status_code": result.status_code,
        "text_length": len(text),
        "text_preview": text[:4000],
        "error": result.error,
        "raw_payload": dict(result.raw_payload or {}),
    }


def crawl_score_summary(result: CrawlResult) -> dict[str, object]:
    confidence = 0.7 if result.text and not result.error else 0.1
    reason = f"{result.crawler} crawl"
    if result.error:
        reason = f"{result.crawler} crawl error: {result.error}"
    return {
        "confidence": confidence,
        "confidence_reason": reason,
        "processing_status": "raw" if not result.error else "error",
    }


def explicit_public_url(payload: Mapping[str, object]) -> str:
    url = str(payload.get("url") or "").strip()
    if not url:
        return ""
    parsed = urlparse(url)
    if len(url) > 2048 or parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("url must be a public http/https URL")
    if parsed.username or parsed.password:
        raise ValueError("url credentials are not accepted")
    return url


def direct_crawler_name(value: object, *, default: str = "") -> str:
    name = str(value or default).strip().lower().replace("-", "_")
    if name and name not in DIRECT_URL_CRAWLERS:
        allowed = ", ".join(sorted(DIRECT_URL_CRAWLERS))
        raise ValueError(f"unsupported direct URL crawler; allowed: {allowed}")
    return name


def crawl_failure(result: CrawlResult) -> bool:
    if result.error:
        return True
    if isinstance(result.status_code, int) and result.status_code >= 400:
        return True
    return not bool(compact_text(result.text))


def challenge_page_reason(result: CrawlResult) -> str:
    title = compact_text(result.title).lower()
    leading_text = compact_text(result.text)[:1500].lower()
    if any(marker in title for marker in CHALLENGE_TITLE_MARKERS):
        return "challenge page title detected"
    if any(marker in leading_text for marker in CHALLENGE_TEXT_MARKERS):
        return "challenge page content detected"
    return ""


def crawl_explicit_url(
    payload: Mapping[str, object],
    *,
    crawler_factory: CrawlerFactory,
) -> tuple[CrawlResult, list[dict[str, object]], str, str]:
    url = explicit_public_url(payload)
    primary = direct_crawler_name(payload.get("crawler"), default="stealth_browser")
    fallback = direct_crawler_name(payload.get("fallback_crawler"))
    names = [primary]
    if fallback and fallback != primary:
        names.append(fallback)

    attempts: list[dict[str, object]] = []
    for name in names:
        try:
            result = crawler_factory(name).crawl(url)
        except Exception as exc:
            attempts.append({"crawler": name, "status": "failed", "error": f"{type(exc).__name__}: {exc}"})
            continue

        challenge = challenge_page_reason(result)
        bot_detection = (
            result.raw_payload.get("bot_detection")
            if isinstance(result.raw_payload.get("bot_detection"), Mapping)
            else {}
        )
        if bot_detection.get("detected"):
            challenge = f"bot challenge detected: {bot_detection.get('vendor') or 'unknown'}"
        failed = crawl_failure(result)
        attempts.append(
            {
                "crawler": name,
                "status": "failed" if failed or challenge else "completed",
                "status_code": result.status_code,
                "text_length": len(result.text or ""),
                "error": challenge or result.error,
            }
        )
        if challenge:
            raise SearchAgentError(f"{challenge}; refusing crawler fallback")
        if not failed:
            return result, attempts, primary, fallback

    detail = "; ".join(f"{item['crawler']}: {item.get('error') or 'empty result'}" for item in attempts)
    raise SearchAgentError(f"explicit URL crawl failed: {detail}")


def explicit_url_item(purpose: str, result: CrawlResult, attempts: list[dict[str, object]]) -> dict[str, object]:
    crawl_payload = profile_crawl_payload(result)
    scores = crawl_score_summary(result)
    raw_payload = {"crawl": crawl_payload, "attempts": attempts, "scores": scores}
    title = result.title or result.canonical_url
    summary = compact_text(result.markdown or result.text)[:4000]
    source = host_label(result.url)

    if purpose == "news":
        return {
            "title": title,
            "source": source,
            "article_url": result.url,
            "snippet": summary,
            "published_at": None,
            "thumb_urls": list(result.image_urls),
            "scores": scores,
            "raw_payload_json": raw_payload,
        }
    if purpose == "publication":
        return {
            "title": title,
            "publisher": source,
            "publication_year": first_year(title, summary),
            "summary": summary,
            "author_role": "",
            "url": result.url,
            "category": "publications",
            "scores": scores,
            "raw_payload_json": raw_payload,
        }
    if purpose == "award":
        return {
            "award_name": title,
            "awarding_organization": source,
            "award_year": first_year(title, summary),
            "description": summary,
            "url": result.url,
            "scores": scores,
            "raw_payload_json": raw_payload,
        }
    if purpose == "social":
        platform = "LinkedIn" if "linkedin.com" in source else "YouTube" if "youtube.com" in source or "youtu.be" in source else source
        return {
            "platform": platform,
            "title": title,
            "published_at": None,
            "url": result.url,
            "scores": scores,
            "raw_payload_json": raw_payload,
        }

    parsed = profile_fields_from_crawl(result)
    parsed["scores"] = scores
    parsed["raw_payload_json"] = raw_payload
    return parsed


@instrument("complete.explicit_url", resource="io")
def complete_explicit_url(
    purpose: str,
    payload: Mapping[str, object],
    *,
    crawler_factory: CrawlerFactory,
) -> dict[str, object]:
    started = time.monotonic()
    prepared = prepare_payload(payload, purpose)
    result, attempts, primary, fallback = crawl_explicit_url(prepared, crawler_factory=crawler_factory)
    item = explicit_url_item(purpose, result, attempts)
    crawl_task = subtask(
        "explicit_url_crawl",
        provider=result.crawler,
        operation="crawl",
        count=1,
        elapsed_seconds=time.monotonic() - started,
    )
    request = {
        "person": prepared.get("person") or {},
        "company": prepared.get("company") or {},
        "url": result.url,
        "crawler": primary,
    }
    if fallback:
        request["fallback_crawler"] = fallback
    return {
        "schema_version": "noteapp_complete/v1",
        "purpose": purpose,
        "source_mode": "explicit_url",
        **synchronous_response_fields([crawl_task]),
        "query": str(prepared.get("query") or ""),
        "request": request,
        "count": 1,
        "items": [item],
        "raw": {"explicit_url_crawl": {"result": profile_crawl_payload(result), "attempts": attempts}},
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }


@instrument("complete.company_homepage", resource="io")
def complete_company_homepage(
    payload: Mapping[str, object],
    *,
    crawler_factory: CrawlerFactory = create_crawler,
) -> dict[str, object]:
    started = time.monotonic()
    _person, company = build_structured_entities(payload)
    homepage = str(payload.get("url") or company.get("홈페이지") or "").strip()
    if not homepage:
        raise ValueError("company homepage requires company.홈페이지 or url")
    if "://" not in homepage:
        homepage = f"https://{homepage}"
    homepage = explicit_public_url({"url": homepage})
    prepared = prepare_payload({**payload, "url": homepage}, "company-homepage")

    attempts: list[dict[str, object]] = []
    subtasks: list[dict[str, object]] = []
    selected: CrawlResult | None = None
    from .search_manager import collect_company_site
    managed = collect_company_site(homepage, company, payload.get("research_context"))
    if managed.get("pages"):
        pages = managed["pages"]
        selected = CrawlResult.build(url=homepage, crawler="firecrawl", title=pages[0]["title"],
            text="\n\n".join(page["text"] for page in pages), status_code=200,
            raw_payload={"site_pages": pages, "search_management": {k: v for k, v in managed.items() if k != "pages"}})
        subtasks.append(subtask("company_site_managed_crawl", provider="firecrawl", operation="crawl",
                                count=len(pages), elapsed_seconds=time.monotonic() - started))
    for requested_crawler, max_latency in (
        ("auto", COMPANY_HOMEPAGE_AUTO_MAX_LATENCY_SECONDS),
    ):
        if selected is not None:
            break
        crawl_started = time.monotonic()
        try:
            result = crawler_factory(
                requested_crawler,
                allow_managed=False,
                respect_robots=False,
                max_latency_seconds=max_latency,
                accept_result=lambda capture: not crawl_failure(capture)
                and len(compact_text(capture.markdown or capture.text)) >= COMPANY_HOMEPAGE_MIN_TEXT_CHARS,
            ).crawl(homepage)
        except Exception as exc:
            attempts.append(
                {
                    "requested_crawler": requested_crawler,
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            task = subtask(
                f"company_homepage_{requested_crawler}_crawl",
                provider=requested_crawler,
                operation="crawl",
                count=0,
                elapsed_seconds=time.monotonic() - crawl_started,
            )
            task["status"] = "failed"
            subtasks.append(task)
            continue

        challenge = challenge_page_reason(result)
        bot_detection = mapping_or_empty(result.raw_payload.get("bot_detection"))
        if bot_detection.get("detected"):
            challenge = f"bot challenge detected: {bot_detection.get('vendor') or 'unknown'}"
        text = compact_text(result.markdown or result.text)
        failed = crawl_failure(result) or len(text) < COMPANY_HOMEPAGE_MIN_TEXT_CHARS
        status = "failed" if failed or challenge else "completed"
        attempts.append(
            {
                "requested_crawler": requested_crawler,
                "actual_crawler": result.crawler,
                "status": status,
                "status_code": result.status_code,
                "text_length": len(text),
                "error": challenge or result.error or ("insufficient homepage text" if failed else None),
            }
        )
        task = subtask(
            f"company_homepage_{requested_crawler}_crawl",
            provider=requested_crawler,
            operation="crawl",
            count=0 if status == "failed" else 1,
            elapsed_seconds=time.monotonic() - crawl_started,
        )
        task["status"] = status
        task["actual_crawler"] = result.crawler
        subtasks.append(task)
        if challenge:
            raise SearchAgentError(f"{challenge}; refusing managed crawler fallback")
        if not failed:
            selected = result
            break

    if selected is None:
        detail = "; ".join(
            f"{attempt.get('requested_crawler')}: {attempt.get('error') or 'empty result'}" for attempt in attempts
        )
        raise SearchAgentError(f"company homepage crawl failed: {detail}")

    text = compact_text(selected.markdown or selected.text)
    scores = crawl_score_summary(selected)
    crawl_payload = profile_crawl_payload(selected)
    company_name = compact_text(mapping_or_empty(prepared.get("company")).get("회사명"))
    item = {
        "company_name": company_name,
        "homepage_url": selected.url,
        "title": selected.title or company_name or selected.canonical_url,
        "text_preview": text[:8000],
        "crawler": selected.crawler,
        "status_code": selected.status_code,
        "image_urls": list(selected.image_urls[:20]),
        "scores": scores,
        "raw_payload_json": {
            "homepage_crawl": crawl_payload,
            "attempts": attempts,
            "scores": scores,
        },
    }
    return {
        "schema_version": "noteapp_complete/v1",
        "purpose": "company-homepage",
        **synchronous_response_fields(subtasks),
        "query": str(prepared.get("query") or company_name),
        "request": {
            "company": prepared.get("company") or {},
            "url": homepage,
            "crawler": "auto",
            "fallback_crawler": "firecrawl",
        },
        "count": 1,
        "items": [item],
        "search_management": {key: value for key, value in managed.items() if key != "pages"},
        "raw": {"company_homepage_crawl": {"result": crawl_payload, "attempts": attempts}},
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }


@instrument("complete.news", resource="io")
def complete_news(
    payload: Mapping[str, object],
    *,
    search_client_factory: SearchClientFactory = create_search_client,
    crawler_factory: CrawlerFactory = create_crawler,
) -> dict[str, object]:
    return _complete_scoped_news(
        company_news_payload(payload),
        search_client_factory=search_client_factory, crawler_factory=crawler_factory,
    )


def _complete_scoped_news(
    payload: Mapping[str, object],
    *,
    search_client_factory: SearchClientFactory = create_search_client,
    crawler_factory: CrawlerFactory = create_crawler,
) -> dict[str, object]:
    """Internal implementation retaining detailed academic scope for future use."""
    started = time.monotonic()
    deadline = started + NEWS_RESPONSE_BUDGET_SECONDS
    # Optional enrichment must leave time for the required semantic gate.
    evidence_deadline = deadline - NEWS_VALUE_LLM_COLLECT_SECONDS
    prepared = prepare_payload(payload, "news")
    academic_scope = ({} if prepared.get("news_target_mode") == "company" else
                      academic_news_scope(prepared.get("company"), prepared.get("person")))
    query = str(prepared.get("query") or "")
    limit = clamp_limit(prepared.get("limit"))
    now = datetime.now(timezone.utc)
    queries = news_search_queries(prepared, now=now)
    naver_jobs = [("naver_news", value) for value in news_search_queries(prepared, provider="naver_news", now=now)]
    paid_jobs = [("serper", value) for value in queries]
    company_names = as_text_values(mapping_or_empty(prepared.get("company")).get("회사명"))
    search_keyword = next((name for value in company_names if (name := news_company_name(value))), query)
    identity_terms = news_identity_terms(prepared)
    from .publisher_pool import enabled as publisher_pool_enabled
    # Publisher RSS + site search: one more ranking for the same RRF, no API cost.
    pool_jobs = [("publisher_pool", search_keyword)] if company_names and search_keyword and publisher_pool_enabled() else []
    crawl_business_news = clean_bool(prepared.get("crawl_business_news"), default=False)
    cutoff = now - timedelta(days=NEWS_RECENCY_DAYS)
    timed_out_providers: list[str] = []
    error_providers: list[str] = []
    search_queries: list[dict[str, str]] = []
    quality_stats = empty_news_quality_stats()
    quality_stats["analysis_version"] = NEWS_RESULT_ANALYSIS_VERSION
    quality_stats["candidate_deduplication"] = "canonical_source_url_only"
    noise_seen: set[str] = set()
    identity_body_crawled_urls: set[str] = set()
    attempted_urls: set[str] = set()
    decisions_by_url: dict[str, dict[str, object]] = {}
    # Sticky across refill passes: once coverage overflows, later passes keep the strict rules.
    overflow_state = {"active": False}
    retained_items: dict[str, dict[str, object]] = {}
    collected_rankings: dict[tuple[str, str], list[dict[str, object]]] = {}
    ranked_candidates: list[dict[str, object]] = []
    eligible_records: list[dict[str, object]] = []
    reviewed_keys: set[str] = set()
    subtasks: list[dict[str, object]] = []
    raw: dict[str, object] = {}
    request = {"person": academic_scope.get("person", prepared.get("person") or {}),
               "company": prepared.get("company") or {}}

    def record_key(record: Mapping[str, object]) -> str:
        return canonicalize_url(str(record.get("url") or "")) or json.dumps(
            [record.get("title"), record.get("snippet"), record.get("published_at")], ensure_ascii=False,
        )

    def count_base_rejection(reason: str) -> None:
        reasons = quality_stats.setdefault("base_rejections", {})
        reasons[reason] = int(reasons.get(reason, 0)) + 1

    def base_allowed(record: Mapping[str, object], *, business_only: bool = False) -> bool:
        reason = news_base_rejection_reason(record, identity_terms=identity_terms, cutoff=cutoff, now=now,
                                            business_only=business_only)
        if reason:
            count_base_rejection(reason)
        return reason is None

    def finalize_with_quality(records: list[dict[str, object]], seed_records=()) -> list[dict[str, object]]:
        nonlocal eligible_records
        ordered = sorted(records, key=lambda record: mapping_or_empty(record.get("search_ranking")).get("rank", float("inf")))
        unique = finalize_news_records(ordered, now=now, limit=max(1, len(records)), identity_terms=identity_terms,
                                       preserve_order=True)
        eligible_records = unique
        quality_stats["url_duplicates_removed"] = int(quality_stats.get("url_duplicates_removed") or 0) + max(
            0, len(records) - len(unique)
        )
        seed_keys = {record_key(record) for record in seed_records}
        # Companies with overflowing coverage review title-naming articles first, biggest events first.
        titled = {record_key(record) for record in unique if names_target_in_title(record, identity_terms)}
        # Coverage density, not pool size: every company fills a 100-result search, but only heavily
        # covered ones fill it with articles from the last few days.
        def within(days: int) -> int:
            return sum(1 for record in unique if (when := news_record_datetime(record, now=now)) is not None
                       and now - when <= timedelta(days=days))
        recent = within(OVERFLOW_WINDOW_DAYS)
        overflow_state["active"] = overflow_state["active"] or recent >= overflow_threshold(limit)
        quality_stats["overflow"] = {"active": overflow_state["active"], "recent_candidates": recent,
                                     "window_days": OVERFLOW_WINDOW_DAYS, "recent_7d": within(7),
                                     "title_candidates": len(titled), "eligible_count": len(unique),
                                     "threshold": overflow_threshold(limit)}
        ordered_pool = ([record for record in unique if record_key(record) in titled] +
                        [record for record in unique if record_key(record) not in titled]
                        if overflow_state["active"] else unique)
        candidate_pool = ([record for record in ordered_pool if record_key(record) in seed_keys] +
                          [record for record in ordered_pool if record_key(record) not in seed_keys])[:50]
        try:
            selection_limit = limit if news_value_llm_disabled() else min(VALUE_LLM_ITEM_LIMIT, limit * 2)
            finalized, selection_stats = select_cluster_diverse_items(
                candidate_pool,
                limit=len(candidate_pool) if seed_records else selection_limit,
                query=search_keyword or query,
                identity_terms=[search_keyword or query] if (search_keyword or query) else identity_terms,
                group_order="coverage" if overflow_state["active"] else "first_seen",
            )
            selection_stats["candidate_count"] = len(unique)
            if seed_records:
                seed_keys = {record_key(record) for record in seed_records}
                reserved = {i for i, record in enumerate(finalized) if record_key(record) in seed_keys}
                selected = set(reserved)
                for index in range(len(finalized)):
                    if len(selected) >= selection_limit:
                        break
                    selected.add(index)
                indices = sorted(selected)
                finalized = [finalized[index] for index in indices]
                groups = [selection_stats["_selected_group_ids"][index] for index in indices]
                selection_stats.update(_selected_group_ids=groups, selected_count=len(groups),
                                       selected_group_count=len(set(groups)),
                                       repeated_group_count=len(groups) - len(set(groups)))
        except Exception as exc:
            finalized = candidate_pool[:limit]
            selection_stats = {
                "strategy": "latest_first_fallback",
                "applied": False,
                "candidate_count": len(unique),
                "considered_count": len(candidate_pool),
                "group_count": None,
                "selected_count": len(finalized),
                "selected_group_count": None,
                "repeated_group_count": 0,
                "error_type": type(exc).__name__,
            }
        quality_stats["diversity_selection"] = selection_stats
        quality_stats["returned_count"] = len(finalized)
        quality_stats["valuable_returned"] = 0
        quality_stats["contextual_returned"] = 0
        quality_stats["weak_returned"] = 0
        quality_stats["unavailable_returned"] = 0
        quality_stats["value_intents"] = {}
        for record in finalized:
            record_value_stat(quality_stats, assess_news_quality(record))
        return finalized

    def search_news(forced_jobs=None, seed_records=()) -> list[dict[str, object]]:
        nonlocal ranked_candidates
        if not naver_jobs:
            return list(seed_records)
        adaptive = forced_jobs is None and os.getenv("WEB_SEARCH_NEWS_SEARCH_MODE", "parallel").lower() == "adaptive"
        naver_job = naver_jobs[0]
        jobs = list(forced_jobs) if forced_jobs is not None else (
            [naver_job, *pool_jobs] if adaptive else naver_jobs + pool_jobs + paid_jobs)
        provider_limit = max(10, limit)
        search_deadline = min(evidence_deadline, time.monotonic() + NEWS_SEARCH_BUDGET_SECONDS)

        def sufficient(records: list[dict[str, object]]) -> bool:
            eligible = [record for record in records if _news_record_matches_base_policy(
                record, identity_terms=identity_terms, cutoff=cutoff, now=now,
            ) and not assess_news_quality(record).get("is_noise")]
            unique = finalize_news_records(eligible, now=now, limit=limit, identity_terms=identity_terms)
            hosts = {urlparse(str(record.get("url") or "")).hostname for record in unique}
            return len(unique) >= limit and len(hosts - {None}) >= min(2, limit)

        def search_provider(job: tuple[str, str]) -> list[dict[str, object]]:
            provider, search_query = job
            if provider == "publisher_pool":
                from .publisher_pool import company_pool_records
                search_queries.append({"provider": provider, "query": search_query})
                return company_pool_records(identity_terms, search_query, now=now, deadline=min(
                    search_deadline - 0.25, time.monotonic() + NEWS_PUBLISHER_POOL_BUDGET_SECONDS))
            client = cap_client_timeout(search_client_factory(provider), NEWS_SEARCH_PROVIDER_TIMEOUT_SECONDS)
            search_queries.append({"provider": provider, "query": search_query})
            return [
                record.to_dict()
                for record in client.search(
                    search_query,
                    limit=max(50, provider_limit) if adaptive and provider == "naver_news" else provider_limit,
                    query_intent="noteapp_complete:news",
                )
            ]

        executor = ThreadPoolExecutor(max_workers=len(paid_jobs) + len(naver_jobs) + len(pool_jobs))
        try:
            futures = {job: submit(executor, search_provider, job) for job in jobs}
            if adaptive:
                # Give the quota-based provider a short head start. Slow/error/
                # sparse responses still retain the existing paid search path.
                free_jobs = [naver_job, *(job for job in pool_jobs if job in futures)]

                def free_rows() -> list[dict[str, object]]:
                    rows = list(seed_records)
                    for job in free_jobs:
                        if futures[job].done():
                            try:
                                rows.extend(futures[job].result())
                            except Exception:
                                pass
                    return rows

                wait([futures[job] for job in free_jobs], timeout=min(0.75, max(0.0, search_deadline - time.monotonic())))
                enough = futures[naver_job].done() and sufficient(free_rows())
                if not enough and len(free_jobs) > 1 and not all(futures[job].done() for job in free_jobs):
                    # The publisher pool costs nothing; let it finish before buying Serper.
                    wait([futures[job] for job in free_jobs], timeout=min(NEWS_PUBLISHER_POOL_WAIT_SECONDS,
                                                                           max(0.0, search_deadline - time.monotonic())))
                    enough = sufficient(free_rows())
                if not enough:
                    # Exhaust the remaining quota-based query before paid search.
                    # Stop buying variants when the available candidates suffice.
                    for job in naver_jobs[1:] + paid_jobs:
                        futures[job] = submit(executor, search_provider, job)
                        wait([futures[job]], timeout=min(0.5, max(0.0, search_deadline - time.monotonic())))
                        combined = list(seed_records)
                        for future in futures.values():
                            if future.done():
                                try:
                                    combined.extend(future.result())
                                except Exception:
                                    pass
                        if sufficient(combined):
                            break
                    jobs = list(futures)

            done, _pending = wait(
                futures.values(),
                timeout=max(0.0, search_deadline - time.monotonic()),
            )
            results: dict[tuple[str, str], list[dict[str, object]]] = {}
            errors: list[Exception] = []
            for job in jobs:
                provider, _search_query = job
                future = futures[job]
                if future not in done:
                    if provider not in timed_out_providers:
                        timed_out_providers.append(provider)
                    results[job] = []
                    continue
                try:
                    results[job] = future.result()
                except Exception as exc:
                    results[job] = []
                    errors.append(exc)
                    if provider not in error_providers:
                        error_providers.append(provider)
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
        if len(errors) == len(jobs) and not timed_out_providers and not seed_records:
            raise errors[0]

        collected_rankings.update(results)
        ranked_candidates = reciprocal_rank_fusion(collected_rankings)
        quality_stats["rank_fusion"] = {"method": "rrf", "k": RRF_K, "source_count": len(collected_rankings),
            "input_count": sum(len(rows) for rows in collected_rankings.values()),
            "unique_count": len(ranked_candidates)}
        quality_stats["candidates_seen"] = quality_stats["rank_fusion"]["input_count"]
        quality_stats["url_duplicates_removed"] = quality_stats["candidates_seen"] - len(ranked_candidates)
        rankings_by_key = {record_key(record): record["search_ranking"] for record in ranked_candidates}
        records: list[dict[str, object]] = [{**record, "search_ranking": rankings_by_key.get(record_key(record),
                                          record.get("search_ranking"))} for record in seed_records]
        identity_fallback_records: list[dict[str, object]] = []
        identity_fallback_seen: set[str] = set()
        seen: set[str] = reviewed_keys | {record_key(record) for record in seed_records}
        for record in ranked_candidates:
            key = canonicalize_url(str(record.get("url") or ""))
            if key and key in seen:
                continue
            reason = news_base_rejection_reason(record, identity_terms=identity_terms, cutoff=cutoff, now=now)
            if reason == "identity_mismatch":
                other_reason = news_base_rejection_reason(record, identity_terms=[], cutoff=cutoff, now=now)
                if other_reason:
                    count_base_rejection(other_reason)
                    continue
                fallback_quality = assess_news_quality(record)
                if fallback_quality.get("is_noise"):
                    record_noise_stat(quality_stats, fallback_quality)
                    continue
                if key and key in identity_fallback_seen:
                    quality_stats["url_duplicates_removed"] = int(quality_stats.get("url_duplicates_removed") or 0) + 1
                    continue
                if key:
                    identity_fallback_seen.add(key)
                identity_fallback_records.append(record)
                continue
            if reason:
                count_base_rejection(reason)
                continue
            quality = assess_news_quality(record)
            if quality.get("is_noise"):
                if key and key in noise_seen:
                    quality_stats["url_duplicates_removed"] = int(quality_stats.get("url_duplicates_removed") or 0) + 1
                    continue
                if key:
                    noise_seen.add(key)
                record_noise_stat(quality_stats, quality)
                continue
            if key:
                noise_seen.discard(key)
                seen.add(key)
            records.append(record)

        body_matches: list[dict[str, object]] = []
        if identity_fallback_records and len(records) < limit:
            body_matches, crawled_urls = crawl_news_identity_fallback(
                identity_fallback_records,
                identity_terms=identity_terms,
                crawler_factory=crawler_factory,
                deadline=evidence_deadline,
            )
            identity_body_crawled_urls.update(crawled_urls)
        if identity_fallback_records:
            rejection_count = len(identity_fallback_records) - len(body_matches)
            if rejection_count > 0:
                reasons = quality_stats.setdefault("base_rejections", {})
                reasons["identity_mismatch"] = int(reasons.get("identity_mismatch", 0)) + rejection_count
        for record in body_matches:
            key = canonicalize_url(str(record.get("url") or ""))
            if key and key in seen:
                quality_stats["url_duplicates_removed"] = int(quality_stats.get("url_duplicates_removed") or 0) + 1
                continue
            if key:
                seen.add(key)
            records.append(record)
        return finalize_with_quality(records, seed_records)

    def verify_records(records):
        nonlocal deadline
        reviewed_keys.update(record_key(record) for record in records)
        items = [retained_items.get(record_key(record), item) for record, item in zip(records, news_items(records))]
        for record, item in zip(records, items):
            if record.get("search_ranking"):
                item["search_ranking"] = record["search_ranking"]
        attempted_urls.update(identity_body_crawled_urls)
        fresh_items = [item for record, item in zip(records, items) if record_key(record) not in retained_items]
        if crawl_business_news and fresh_items:
            request["crawl_business_news"] = True
            crawl_started = time.monotonic()
            crawl_summary = crawl_business_news_items(fresh_items, crawler_factory=crawler_factory, deadline=evidence_deadline)
            crawl_task = subtask(
                "business_news_auto_crawl",
                provider="auto",
                operation="crawl",
                count=int(crawl_summary.get("success_count") or 0),
                elapsed_seconds=time.monotonic() - crawl_started,
            )
            crawl_task["attempted_count"] = int(crawl_summary.get("attempted_count") or 0)
            subtasks.append(crawl_task)
            attempted_urls.update(
                canonicalize_url(str(attempt.get("url") or ""))
                for attempt in crawl_summary.get("attempts") or []
                if isinstance(attempt, Mapping) and attempt.get("url")
            )

            fallback_task: dict[str, object] | None = None
            if not crawl_summary.get("success_count") and not any(row["provider"] == "firecrawl_search" for row in search_queries):
                fallback_started = time.monotonic()
                remaining = bounded_remaining_seconds(evidence_deadline, NEWS_FIRECRAWL_FALLBACK_TIMEOUT_SECONDS)
                if remaining <= 0:
                    fallback_task = subtask(
                        "firecrawl_business_news_search",
                        provider="firecrawl_search",
                        operation="search",
                        count=0,
                        elapsed_seconds=0,
                    )
                    fallback_task["status"] = "skipped"
                    fallback_task["reason"] = "response budget exhausted"
                else:
                    try:
                        client = cap_client_timeout(search_client_factory("firecrawl_search"), remaining)
                        fallback_query = naver_jobs[-1][1]
                        search_queries.append({"provider": "firecrawl_search", "query": fallback_query})
                        fallback_records = [
                            record.to_dict()
                            for record in client.search(
                                fallback_query,
                                limit=10,
                                query_intent="noteapp_complete:news_business_fallback",
                            )
                        ]
                        seen = {canonicalize_url(str(record.get("url") or "")) for record in records}
                        added = 0
                        for record in fallback_records:
                            quality_stats["candidates_seen"] = int(quality_stats.get("candidates_seen") or 0) + 1
                            key = canonicalize_url(str(record.get("url") or ""))
                            if key and key in seen:
                                quality_stats["url_duplicates_removed"] = int(quality_stats.get("url_duplicates_removed") or 0) + 1
                                continue
                            if not base_allowed(record, business_only=True):
                                continue
                            quality = assess_news_quality(record)
                            if quality.get("is_noise"):
                                if key and key in noise_seen:
                                    quality_stats["url_duplicates_removed"] = int(quality_stats.get("url_duplicates_removed") or 0) + 1
                                    continue
                                if key:
                                    noise_seen.add(key)
                                record_noise_stat(quality_stats, quality)
                                continue
                            if key:
                                noise_seen.discard(key)
                                seen.add(key)
                            records.append(record)
                            added += 1
                        records = finalize_with_quality(records)
                        items = news_items(records)
                        fallback_task = subtask(
                            "firecrawl_business_news_search",
                            provider="firecrawl_search",
                            operation="search",
                            count=added,
                            elapsed_seconds=time.monotonic() - fallback_started,
                        )
                    except Exception as exc:
                        fallback_task = subtask(
                            "firecrawl_business_news_search",
                            provider="firecrawl_search",
                            operation="search",
                            count=0,
                            elapsed_seconds=time.monotonic() - fallback_started,
                        )
                        fallback_task["status"] = "failed"
                        fallback_task["error"] = f"{type(exc).__name__}: {exc}"
                subtasks.append(fallback_task)
                crawl_summary["firecrawl_fallback"] = fallback_task

            for item in items:
                if source := business_news_source_for_item(item):
                    item["business_news_source"] = source
            raw["business_news"] = crawl_summary

        thumbnail_items = [item for item in items if canonicalize_url(news_item_crawl_url(item)) not in attempted_urls]
        # Articles that do not name the target in the title need the body most; fetch them first.
        thumbnail_items.sort(key=lambda item: target_prominence({"title": item.get("title")}, identity_terms)["grade"] == "central")
        # Reuse the thumbnail fetch to check title/body/date and keep the body for internal decisions.
        # No paid crawl is added.
        enrich_news_thumbnails(thumbnail_items, crawler_factory=crawler_factory,
                               deadline=max(evidence_deadline, time.monotonic() + NEWS_BODY_MIN_BUDGET_SECONDS))
        deadline = max(deadline, time.monotonic() + NEWS_VALUE_LLM_COLLECT_SECONDS)
        attempted_urls.update(canonicalize_url(news_item_crawl_url(item)) for item in thumbnail_items)
        validated_records: list[dict[str, object]] = []
        validated_items: list[dict[str, object]] = []
        selection_stats = quality_stats.get("diversity_selection")
        selected_group_ids = selection_stats.get("_selected_group_ids") if isinstance(selection_stats, dict) else None
        assignments_aligned = (
            isinstance(selected_group_ids, list)
            and len(selected_group_ids) == len(records)
            and len(records) == len(items)
        )
        validated_group_ids: list[object] = []
        for index, (record, item) in enumerate(zip(records, items)):
            evidence = mapping_or_empty(item.get("content_verification"))
            source_date = parse_news_datetime(evidence.get("published_at"))
            reason = str(evidence.get("reason")) if evidence.get("status") == "rejected" else ""
            if source_date is not None and not cutoff <= source_date <= now + timedelta(days=1):
                reason = "source_date_out_of_range"
            if reason:
                reasons = quality_stats.setdefault("content_rejections", {})
                reasons[reason] = int(reasons.get(reason, 0)) + 1
                continue
            normalized_date = source_date or news_record_datetime(record, now=now)
            if normalized_date is not None:
                item["published_at"] = normalized_date.isoformat()
                item["published_at_source"] = "article" if source_date else "search_provider"
            body = item.get("article_text_preview") or record.get("article_text_preview") or record.get("snippet") or ""
            contexts = record.get("target_mention_contexts")
            if not isinstance(contexts, list):
                contexts = news_mention_contexts(body, identity_terms)
            if contexts:
                item["target_mention_contexts"] = contexts
            validated_records.append(record)
            validated_items.append(item)
            if assignments_aligned:
                validated_group_ids.append(selected_group_ids[index])
        records, items = validated_records, validated_items
        value_llm_executor: ThreadPoolExecutor | None = None
        value_llm_future = None
        value_diagnostics = {}
        value_budget = bounded_remaining_seconds(deadline, NEWS_VALUE_LLM_COLLECT_SECONDS)
        new_indices = [index for index, record in enumerate(records) if record_key(record) not in decisions_by_url]
        decision_records = [{**records[index], **{key: items[index][key]
                            for key in ("article_text_preview", "target_mention_contexts", "published_at")
                            if key in items[index]}} for index in new_indices]
        decision_target = ({"company": news_company_identity(mapping_or_empty(prepared.get("company"))),
                            **academic_scope, "reference_time": now.isoformat()} if company_names else
                           {"query": query, "reference_time": now.isoformat()})
        if prepared.get("news_target_mode") == "company":
            decision_target["news_target_mode"] = "company"
        if not news_value_llm_disabled() and new_indices and value_budget >= 1.0:
            value_llm_executor = ThreadPoolExecutor(max_workers=1)
            value_llm_future = submit(value_llm_executor,
                classify_value_intents_llm,
                decision_records, target=decision_target,
                identity_terms=identity_terms, timeout_seconds=value_budget, diagnostics=value_diagnostics,
            )
        if value_llm_executor is not None:
            remaining = bounded_remaining_seconds(deadline, NEWS_VALUE_LLM_COLLECT_SECONDS)
            classifications: dict[int, dict[str, object]] | None = None
            value_llm_status = "budget_exhausted"
            if remaining > 0:
                try:
                    classifications = value_llm_future.result(timeout=remaining)
                    value_llm_status = "ok" if classifications is not None else "failed"
                    if classifications is not None:
                        for index, decision in classifications.items():
                            decisions_by_url[record_key(records[new_indices[index]])] = decision
                except Exception:
                    value_llm_status = "timed_out"
            value_llm_executor.shutdown(wait=False, cancel_futures=True)
            quality_stats["value_source"] = "llm" if classifications else "unavailable"
            quality_stats["value_llm"] = {**value_diagnostics, "status": value_llm_status}
        elif news_value_llm_disabled():
            classifications = None
            quality_stats["value_source"] = "disabled"
            quality_stats["value_llm"] = {"status": "disabled"}
        elif not new_indices:
            classifications = {}
            quality_stats["value_llm"] = {"status": "ok"}
        else:
            classifications = None
            if records:
                quality_stats["value_source"] = "unavailable"
                quality_stats["value_llm"] = {"status": "budget_exhausted"}
        if new_indices and classifications is None and not value_diagnostics.get("qa_review"):
            preserve_unreviewed_news(decision_records, target=decision_target, identity_terms=identity_terms,
                reason=quality_stats["value_llm"]["status"], diagnostics=quality_stats["value_llm"])
        if records:
            decisions = {index: decisions_by_url[record_key(record)] for index, record in enumerate(records)
                         if record_key(record) in decisions_by_url}
            accepted = [index for index in range(len(items)) if approved_news_decision(decisions.get(index))]
            rejected = sum(mapping_or_empty(decisions.get(index, {}).get("value_selection")).get("status") == "rejected"
                           for index in range(len(items)))
            pending = len(items) - len(accepted) - rejected
            quality_stats["value_filtered_count"] = rejected + pending
            quality_stats["relevance"] = {"status": "pending" if pending else "ok",
                                          "accepted_count": len(accepted), "rejected_count": rejected,
                                          "pending_count": pending, "provider": "openai_decisions"}
            missing_count = sum(index not in decisions for index in range(len(items)))
            quality_stats["relevance"]["missing_count"] = missing_count
            if missing_count and quality_stats["value_llm"]["status"] == "ok":
                quality_stats["value_llm"]["status"] = "partial"
            prominence = {index: target_prominence({**records[index], **items[index]}, identity_terms)
                          for index in accepted}
            focus = {index: decisions[index].get("target_focus") for index in accepted}
            event_diagnostics: dict[str, object] = {}
            event_groups = approved_event_groups([items[index] for index in accepted], identity_terms,
                                                 exhaustive=overflow_state["active"], diagnostics=event_diagnostics)
            event_groups = {accepted[order]: group for order, group in event_groups.items()}
            excluded: dict[str, int] = {}
            kept_indices = prominence_selection(accepted, prominence, limit, focus, event_groups=event_groups,
                                                strict=overflow_state["active"], excluded=excluded)
            grades: dict[str, int] = {}
            for value in prominence.values():
                grades[str(value["grade"])] = grades.get(str(value["grade"]), 0) + 1
            focus_counts: dict[str, int] = {}
            for value in focus.values():
                label = str(value.get("label") or "uncertain") if isinstance(value, Mapping) else "missing"
                focus_counts[label] = focus_counts.get(label, 0) + 1
            quality_stats["prominence"] = {"policy": TARGET_PROMINENCE_POLICY, "grades": grades,
                                           "focus": focus_counts, "overflow": overflow_state["active"],
                                           "excluded": excluded, "event_groups": len(set(event_groups.values())),
                                           "event_adjudication": event_diagnostics,
                                           "deferred_count": len(set(accepted[:limit]) - set(kept_indices))}
            for index in kept_indices:
                items[index]["news_quality"]["target_prominence"] = prominence[index]
                apply_llm_value_intents(items[index]["news_quality"], decisions[index])
                items[index]["news_quality"]["value_selection"] = decisions[index]["value_selection"]
                items[index]["news_quality"]["decision_input"] = decisions[index]["decision_input"]
                if isinstance(decisions[index].get("target_focus"), Mapping):
                    items[index]["news_quality"]["target_focus"] = dict(decisions[index]["target_focus"])
                if isinstance(decisions[index].get("topic_section"), Mapping):
                    items[index]["news_quality"]["topic_section"] = dict(decisions[index]["topic_section"])
                if isinstance(decisions[index].get("article_sentiment"), Mapping):
                    items[index]["article_sentiment"] = dict(decisions[index]["article_sentiment"])
                items[index]["news_quality"]["target_relevance"] = {
                    "status": "confirmed", "provider": "openai_decisions",
                    "policy": TARGET_CONTEXT_POLICY, "confidence": decisions[index].get("confidence"),
                    "role_confidence": decisions[index].get("role_confidence"),
                    "related_probability": decisions[index].get("related_probability"),
                    "evidence": decisions[index].get("evidence"),
                    "target_role": decisions[index].get("target_role"),
                }
            records = [records[index] for index in kept_indices]
            items = [items[index] for index in kept_indices]
            if assignments_aligned:
                validated_group_ids = [validated_group_ids[index] for index in kept_indices]
        if isinstance(selection_stats, dict) and isinstance(selected_group_ids, list):
            if assignments_aligned:
                selection_stats["_selected_group_ids"] = validated_group_ids
                selection_stats["selected_count"] = len(validated_group_ids)
                selection_stats["selected_group_count"] = len(set(validated_group_ids))
                selection_stats["repeated_group_count"] = max(
                    0, len(validated_group_ids) - len(set(validated_group_ids))
                )
            else:
                selection_stats.pop("_selected_group_ids", None)
        retained_items.update((record_key(record), item) for record, item in zip(records, items))
        return records, items

    records = []
    forced_jobs = None
    refill_passes = []
    for pass_index in range(NEWS_SEARCH_MAX_PASSES):
        query_offset = len(search_queries)
        if forced_jobs == []:
            pending = [record for record in eligible_records if record_key(record) not in reviewed_keys]
            records, task = timed_subtask("news_ranked_candidate_review", provider="collected_candidates",
                operation="select", callback=lambda: finalize_with_quality([*records, *pending], records))
        else:
            records, task = timed_subtask(
                "naver_news_search" if pass_index == 0 else "news_relevance_refill",
                provider="naver_news" if forced_jobs is None else forced_jobs[0][0],
                operation="search", callback=lambda: search_news(forced_jobs, records),
            )
        if timed_out_providers:
            task["timed_out_providers"] = list(timed_out_providers)
        if error_providers:
            task["error_providers"] = list(error_providers)
        task["provider_calls"] = {provider: sum(row["provider"] == provider for row in search_queries[query_offset:])
                                  for provider in ("naver_news", *(("publisher_pool",) if any(j[0] == "publisher_pool" for j in pool_jobs) else ()), "serper")}
        task["search_policy"] = os.getenv("WEB_SEARCH_NEWS_SEARCH_MODE", "parallel")
        subtasks.append(task)
        records, items = verify_records(records)
        if len(items) >= limit or news_value_llm_disabled() or quality_stats.get("value_llm", {}).get("status") != "ok":
            break
        attempted_jobs = {(row["provider"], row["query"]) for row in search_queries}
        # Search remaining Naver variants before purchasing the unused Serper
        # variants. Each job runs at most once; Decisions errors stop escalation.
        pending_naver = [job for job in naver_jobs if job not in attempted_jobs]
        pending = [record for record in eligible_records if record_key(record) not in reviewed_keys]
        forced_jobs = [] if pending else pending_naver or [job for job in paid_jobs if job not in attempted_jobs]
        if (not pending and not forced_jobs) or pass_index + 1 >= NEWS_SEARCH_MAX_PASSES:
            break
        refill_passes.append({"accepted_before": len(items), "kind": "review_collected" if pending else "search",
                              "jobs": [dict(provider=p, query=q) for p, q in forced_jobs]})
        # Each bounded search/verification pass has its own 8.5s budget. This
        # permits an actual retry after the first semantic pass spent its time.
        deadline = time.monotonic() + NEWS_RESPONSE_BUDGET_SECONDS
        evidence_deadline = deadline - NEWS_VALUE_LLM_COLLECT_SECONDS
    quality_stats["post_filter_refill"] = {"passes": refill_passes, "max_search_passes": NEWS_SEARCH_MAX_PASSES}
    if "rank_fusion" in quality_stats:
        unreviewed = sum(record_key(record) not in reviewed_keys for record in eligible_records)
        quality_stats["rank_fusion"].update(reviewed_count=len(reviewed_keys), decision_count=len(decisions_by_url),
                                           unreviewed_eligible_count=unreviewed)
        if unreviewed and len(items) < limit and quality_stats.get("value_llm", {}).get("status") == "ok":
            quality_stats["value_llm"]["status"] = "budget_exhausted"
    if decisions_by_url:
        verdicts = list(decisions_by_url.values())
        accepted_count = sum(approved_news_decision(row) for row in verdicts)
        rejected_count = sum(mapping_or_empty(row.get("value_selection")).get("status") == "rejected" for row in verdicts)
        pending_count = len(verdicts) - accepted_count - rejected_count
        missing_count = quality_stats.get("relevance", {}).get("missing_count", 0)
        quality_stats["value_filtered_count"] = rejected_count + pending_count + missing_count
        quality_stats["relevance"] = {"status": "pending" if pending_count or missing_count else "ok",
                                      "accepted_count": accepted_count, "rejected_count": rejected_count,
                                      "pending_count": pending_count + missing_count, "missing_count": missing_count,
                                      "provider": "openai_decisions"}
    quality_stats["returned_count"] = len(items)
    quality_stats["content_verified"] = sum(mapping_or_empty(item.get("content_verification")).get("status") == "verified" for item in items)
    quality_stats["content_unverified"] = len(items) - quality_stats["content_verified"]
    for key in ("valuable_returned", "contextual_returned", "weak_returned", "unavailable_returned"):
        quality_stats[key] = 0
    quality_stats["value_intents"] = {}
    for item in items:
        record_value_stat(quality_stats, item["news_quality"])
    returned_keys = {record_key(record) for record in records}
    if "business_news" in raw:
        approved_urls = {canonicalize_url(str(url)) for item in items
                         for url in (item.get("article_url"), news_item_crawl_url(item)) if url}
        raw["business_news"]["attempts"] = [attempt for attempt in raw["business_news"].get("attempts", [])
            if canonicalize_url(str(attempt.get("url") or "")) in approved_urls]
    raw["news_search"] = {"provider": "naver_news", "records": records,
                          "ranking": [{"url": record.get("url"), **record["search_ranking"]}
                                      for record in ranked_candidates if record_key(record) in returned_keys]}
    for item in items:
        item["search_keyword"] = search_keyword
    if academic_scope and not queries:
        quality_stats["relevance"] = {"status": "pending", "reason": "academic_target_missing",
                                      "accepted_count": 0, "rejected_count": 0, "pending_count": 0,
                                      "missing_count": 0}
        quality_stats["value_llm"] = {"status": "not_started", "reason": "academic_target_missing"}
    return {
        "schema_version": "noteapp_complete/v1",
        "purpose": "news",
        **academic_scope,
        **synchronous_response_fields(subtasks),
        "query": query,
        "search_keyword": search_keyword,
        "search_metadata": {
            "searched_at": now.isoformat(),
            "queries": sorted(search_queries, key=lambda entry: (entry["provider"], entry["query"])),
            "query_strategy": {"representative_available": bool(news_representative(mapping_or_empty(prepared.get("company")))),
                               "naver": [value for _, value in naver_jobs], "serper": queries},
            "quality": quality_stats,
        },
        "request": request,
        "count": len(records),
        "items": items,
        "raw": raw,
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }


@instrument("complete.publication", resource="io")
def complete_publication(
    payload: Mapping[str, object],
    *,
    evidence_finder: PersonEvidenceFinder = find_person_evidence,
) -> dict[str, object]:
    started = time.monotonic()
    prepared = prepare_payload(payload, "publication")
    categories = ["books", "publications"]
    result, task = timed_subtask(
        "person_evidence_publication",
        provider="workflow_person_evidence_finder",
        operation="find",
        categories=categories,
        callback=lambda: evidence_finder({**prepared, "categories": categories}),
    )
    items = publication_items(result)
    return {
        "schema_version": "noteapp_complete/v1",
        "purpose": "publication",
        **synchronous_response_fields([task]),
        "query": str(prepared.get("query") or ""),
        "request": {"person": prepared.get("person") or {}, "company": prepared.get("company") or {}},
        "count": len(items),
        "items": items,
        "raw": {"person_evidence": result},
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }


@instrument("complete.award", resource="io")
def complete_award(
    payload: Mapping[str, object],
    *,
    evidence_finder: PersonEvidenceFinder = find_person_evidence,
) -> dict[str, object]:
    started = time.monotonic()
    prepared = prepare_payload(payload, "award")
    categories = ["awards", "institutions"]
    result, task = timed_subtask(
        "person_evidence_award",
        provider="workflow_person_evidence_finder",
        operation="find",
        categories=categories,
        callback=lambda: evidence_finder({**prepared, "categories": categories}),
    )
    items = award_items(result)
    return {
        "schema_version": "noteapp_complete/v1",
        "purpose": "award",
        **synchronous_response_fields([task]),
        "query": str(prepared.get("query") or ""),
        "request": {"person": prepared.get("person") or {}, "company": prepared.get("company") or {}},
        "count": len(items),
        "items": items,
        "raw": {"person_evidence": result},
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }


@instrument("complete.social", resource="io")
def complete_social(
    payload: Mapping[str, object],
    *,
    linkedin_finder: LinkedInFinder = find_linkedin_profiles,
    search_client_factory: SearchClientFactory = create_search_client,
) -> dict[str, object]:
    started = time.monotonic()
    prepared = prepare_payload(payload, "social")
    if "providers" not in prepared and "provider" not in prepared:
        prepared["providers"] = ["serper"]
    if mapping_or_empty(prepared.get("company")).get("회사명"):
        prepared.setdefault("strict_company_filter", True)
    query = str(prepared.get("query") or "")
    with ThreadPoolExecutor(max_workers=1) as executor:
        linkedin_future = submit(executor,
            timed_subtask,
            "linkedin_profile_finder",
            provider="workflow_linkedin_profile_finder",
            operation="find",
            callback=lambda: linkedin_finder(prepared),
        )
        linkedin_result, linkedin_task = linkedin_future.result()
    items = social_items(linkedin_result, [])
    return {
        "schema_version": "noteapp_complete/v1",
        "purpose": "social",
        **synchronous_response_fields([linkedin_task]),
        "query": query,
        "request": {
            "person": prepared.get("person") or {},
            "company": prepared.get("company") or {},
        },
        "count": len(items),
        "items": items,
        "raw": {
            "linkedin": linkedin_result,
        },
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }


def naver_profile_search_url(query: str) -> str:
    if not compact_text(query):
        raise ValueError("query or identifying person/company fields are required")
    return (
        "https://search.naver.com/search.naver"
        f"?where=nexearch&sm=top_hty&fbm=0&ie=utf8&query={quote_plus(query)}"
    )


@instrument("complete.profile", resource="io")
def complete_profile(
    payload: Mapping[str, object],
    *,
    search_client_factory: SearchClientFactory = create_search_client,
    crawler_factory: CrawlerFactory = create_crawler,
) -> dict[str, object]:
    started = time.monotonic()
    prepared = prepare_payload(payload, "profile")
    query = str(prepared.get("query") or "")
    crawl_url = naver_profile_search_url(query)
    crawler_name = str(prepared.get("crawler") or os.getenv("WEB_SEARCH_PROFILE_CRAWLER", "auto")).strip()
    if crawler_name == "static":
        crawler_name = "auto"
    if crawler_name not in {"auto", "static", "playwright_stealth", "stealth_browser", "stagehand", "firecrawl"}:
        raise SearchAgentError("unsupported profile crawler")
    result, task = timed_subtask(
        "naver_profile_crawl",
        provider=crawler_name,
        operation="crawl",
        callback=lambda: crawler_factory(crawler_name, **({"accept_result": profile_crawl_usable, "max_latency_seconds": 30, "respect_robots": False} if crawler_name == "auto" else {})).crawl(crawl_url),
    )
    parsed = profile_fields_from_crawl(result)
    task["attempts"] = result.raw_payload.get("attempts", [])
    tasks = [task]
    if not parsed["education"] and not parsed["career_history"]:
        company = mapping_or_empty(prepared.get("company"))
        person = mapping_or_empty(prepared.get("person"))
        company_host = host_label(company.get("홈페이지"))
        person_name = compact_text(person.get("이름") or person.get("영문명"))
        fallback_query = (
            f'site:{company_host} "{person_name or query}" 프로필 약력 학력 경력'
            if company_host
            else f"{query} 프로필 약력 학력 경력"
        )
        try:
            candidates = search_client_factory("serper").search(
                fallback_query,
                limit=3,
                query_intent="noteapp_complete:profile_fallback",
            )
            candidate = next(
                (
                    record
                    for record in candidates
                    if urlparse(record.url).scheme in {"http", "https"}
                    and host_label(record.url)
                    not in {"google.com", "search.naver.com", "linkedin.com", "youtube.com"}
                ),
                None,
            )
            if candidate is not None:
                fallback_result, fallback_task = timed_subtask(
                    "profile_candidate_crawl", provider="auto", operation="crawl",
                    callback=lambda: crawler_factory("auto", accept_result=profile_crawl_usable,
                                                     max_latency_seconds=30, respect_robots=False).crawl(candidate.url),
                )
                fallback_task["attempts"] = fallback_result.raw_payload.get("attempts", [])
                tasks.append(fallback_task)
                fallback_fields = profile_fields_from_crawl(fallback_result)
                if fallback_fields["education"] or fallback_fields["career_history"]:
                    parsed = fallback_fields
                    result = fallback_result
        except Exception:
            pass
    scores = crawl_score_summary(result)
    parsed["scores"] = scores
    parsed["raw_payload_json"] = {
        "profile_crawl": profile_crawl_payload(result),
        "scores": scores,
    }
    return {
        "schema_version": "noteapp_complete/v1",
        "purpose": "profile",
        **synchronous_response_fields(tasks),
        "query": query,
        "request": {"person": prepared.get("person") or {}, "company": prepared.get("company") or {}},
        "count": 1,
        "items": [parsed],
        "raw": {"profile_crawl": profile_crawl_payload(result)},
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }




@instrument("complete.dispatch", resource="io", root=True)
def complete_for_purpose(
    purpose: str,
    payload: Mapping[str, object],
    *,
    search_client_factory: SearchClientFactory = create_search_client,
    crawler_factory: CrawlerFactory = create_crawler,
    linkedin_finder: LinkedInFinder = find_linkedin_profiles,
    evidence_finder: PersonEvidenceFinder = find_person_evidence,
) -> dict[str, object]:
    normalized_purpose = normalize_complete_purpose(purpose)
    if normalized_purpose not in NOTEAPP_COMPLETE_PURPOSES:
        raise ValueError("unsupported noteapp complete purpose")
    if normalized_purpose == "news":
        payload = company_news_payload(payload)
    if normalized_purpose == "exchange-rate":
        result = complete_exchange_rate(payload)
    elif normalized_purpose == "company-homepage":
        result = complete_company_homepage(payload, crawler_factory=crawler_factory)
    elif payload.get("url"):
        result = complete_explicit_url(
            normalized_purpose,
            payload,
            crawler_factory=crawler_factory,
        )
    elif normalized_purpose == "news":
        result = complete_news(
            payload,
            search_client_factory=search_client_factory,
            crawler_factory=crawler_factory,
        )
    elif normalized_purpose == "publication":
        result = complete_publication(payload, evidence_finder=evidence_finder)
    elif normalized_purpose == "award":
        result = complete_award(payload, evidence_finder=evidence_finder)
    elif normalized_purpose == "social":
        result = complete_social(
            payload,
            linkedin_finder=linkedin_finder,
            search_client_factory=search_client_factory,
        )
    elif normalized_purpose == "profile":
        result = complete_profile(
            payload,
            search_client_factory=search_client_factory,
            crawler_factory=crawler_factory,
        )
    else:
        raise ValueError("unsupported noteapp complete purpose")
    finalize_complete_items(result)
    result["endpoint"] = endpoint_for_purpose(normalized_purpose)
    return result
