#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.noteapp_complete import parse_news_datetime  # noqa: E402


DEFAULT_COMPANIES = (
    "샘플코프",
    "삼성전자",
    "SK하이닉스",
    "현대자동차",
    "LG에너지솔루션",
    "네이버",
    "카카오",
    "두산로보틱스",
    "루닛",
    "리벨리온",
)


def compact(value: object) -> str:
    return " ".join(str(value or "").split())


def contains_company(company: object, evidence: object) -> bool:
    needle = compact(company).casefold()
    for marker in ("주식회사", "(주)", "㈜"):
        needle = needle.replace(marker, "")
    text = compact(evidence).casefold()
    start = text.find(needle)
    while start >= 0:
        if start == 0 or not text[start - 1].isalnum():
            return True
        start = text.find(needle, start + 1)
    return False


def grade(*, status: int, count: int, relevance_ratio: float, newest_days: int | None) -> str:
    if status != 200 or count == 0 or newest_days is None:
        return "D"
    if count >= 3 and relevance_ratio == 1.0 and newest_days <= 45:
        return "A"
    if relevance_ratio == 1.0 and newest_days <= 183:
        return "B"
    return "C"


def write_csv(path: Path, fieldnames: list[str], rows: list[dict[str, object]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the public NoteApp company-news quality sample.")
    parser.add_argument("--endpoint", default="http://127.0.0.1:9101/v1/complete/news")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--limit", type=int, default=5)
    args = parser.parse_args()

    generated_at = datetime.now(timezone.utc)
    output_dir = args.output_dir or Path("outputs/news-quality") / generated_at.strftime("%Y%m%dT%H%M%SZ")
    output_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    article_rows: list[dict[str, object]] = []
    company_rows: list[dict[str, object]] = []
    raw_results: dict[str, object] = {}

    with httpx.Client(timeout=30, headers={"User-Agent": "curl/8.5.0"}) as client:
        for company in DEFAULT_COMPANIES:
            started = time.monotonic()
            try:
                response = client.post(
                    args.endpoint,
                    json={
                        "company": {"회사명": company},
                        "limit": max(1, min(args.limit, 10)),
                        "crawl_business_news": True,
                    },
                )
                elapsed = round(time.monotonic() - started, 3)
                data = response.json()
                status = response.status_code
            except Exception as exc:
                elapsed = round(time.monotonic() - started, 3)
                status = 0
                data = {"error": f"{type(exc).__name__}: {exc}", "items": []}

            raw_results[company] = {"http_status": status, "client_elapsed_seconds": elapsed, "response": data}
            items = data.get("items") or []
            relevant_count = 0
            dates: list[datetime] = []
            business_count = 0
            crawled_count = 0
            value_counts = {"valuable": 0, "contextual": 0, "weak": 0}
            uncertain_count = 0
            query_counts = {"exact": 0, "news": 0, "article": 0}
            provider_counts = {"serper": 0, "naver_news": 0}
            for rank, item in enumerate(items, start=1):
                relevant = contains_company(company, item.get("title"))
                relevant_count += int(relevant)
                published = parse_news_datetime(item.get("published_at"), now=now)
                if published:
                    dates.append(published)
                business_source = compact(item.get("business_news_source"))
                raw_payload = item.get("raw_payload_json") or {}
                crawl_payload = raw_payload.get("business_news_crawl") or {}
                news_quality = item.get("news_quality") or {}
                value_status = compact(news_quality.get("value_status")) or "weak"
                if value_status in value_counts:
                    value_counts[value_status] += 1
                sentiment = item.get("article_sentiment") or {}
                uncertain_count += int(sentiment.get("status") == "uncertain")
                matched_query = compact((raw_payload.get("record") or {}).get("query"))
                search_provider = compact((raw_payload.get("record") or {}).get("source"))
                query_kind = "article" if matched_query.endswith('" 기사') else "news" if matched_query.endswith('" 뉴스') else "exact"
                query_counts[query_kind] += 1
                if search_provider in provider_counts:
                    provider_counts[search_provider] += 1
                business_count += int(bool(business_source))
                crawled_count += int(bool(crawl_payload.get("text_length")))
                article_rows.append(
                    {
                        "company": company,
                        "rank": rank,
                        "title": compact(item.get("title")),
                        "published_at": compact(item.get("published_at")),
                        "source": compact(item.get("source")),
                        "business_news_source": business_source,
                        "article_url": compact(item.get("article_url")),
                        "matched_query": matched_query,
                        "search_provider": search_provider,
                        "identity_label": compact(item.get("identity_label")),
                        "company_relevant": relevant,
                        "article_crawled": bool(crawl_payload.get("text_length")),
                        "crawl_engine": compact(crawl_payload.get("crawler")),
                        "crawl_text_length": crawl_payload.get("text_length") or 0,
                        "thumbnail_count": len(item.get("thumb_urls") or []),
                        "value_status": value_status,
                        "value_score": news_quality.get("value_score") or "",
                        "value_intents": ",".join(str(value) for value in news_quality.get("value_intents") or []),
                        "sentiment_status": compact(sentiment.get("status")),
                        "sentiment_label": compact(sentiment.get("label")),
                    }
                )

            count = len(items)
            ratio = relevant_count / count if count else 0.0
            newest_days = max(0, (now - max(dates)).days) if dates else None
            business_raw = (data.get("raw") or {}).get("business_news") or {}
            fallback = business_raw.get("firecrawl_fallback") or {}
            quality_summary = (data.get("search_metadata") or {}).get("quality") or {}
            company_rows.append(
                {
                    "company": company,
                    "http_status": status,
                    "completion_status": compact(data.get("completion_status")),
                    "result_count": count,
                    "relevant_count": relevant_count,
                    "relevance_ratio": round(ratio, 3),
                    "newest_age_days": newest_days if newest_days is not None else "",
                    "business_news_count": business_count,
                    "auto_crawled_count": crawled_count,
                    "valuable_count": value_counts["valuable"],
                    "contextual_count": value_counts["contextual"],
                    "weak_count": value_counts["weak"],
                    "uncertain_sentiment_count": uncertain_count,
                    "noise_filtered_count": quality_summary.get("noise_filtered") or 0,
                    "exact_query_hits": query_counts["exact"],
                    "news_query_hits": query_counts["news"],
                    "article_query_hits": query_counts["article"],
                    "serper_result_count": provider_counts["serper"],
                    "naver_result_count": provider_counts["naver_news"],
                    "firecrawl_fallback_status": compact(fallback.get("status")),
                    "server_elapsed_seconds": data.get("elapsed_seconds") or "",
                    "client_elapsed_seconds": elapsed,
                    "quality_grade": grade(
                        status=status,
                        count=count,
                        relevance_ratio=ratio,
                        newest_days=newest_days,
                    ),
                }
            )
            print(f"{company}: HTTP {status}, {count}건, {elapsed:.3f}s")

    articles_path = output_dir / "news_quality_articles.csv"
    companies_path = output_dir / "news_quality_companies.csv"
    raw_path = output_dir / "news_quality_raw.json"
    report_path = output_dir / "news_quality_report.md"
    write_csv(
        articles_path,
        [
            "company", "rank", "title", "published_at", "source", "business_news_source",
            "article_url", "identity_label", "company_relevant", "article_crawled",
            "matched_query", "search_provider", "crawl_engine", "crawl_text_length", "thumbnail_count",
            "value_status", "value_score", "value_intents", "sentiment_status", "sentiment_label",
        ],
        article_rows,
    )
    write_csv(
        companies_path,
        [
            "company", "http_status", "completion_status", "result_count", "relevant_count",
            "relevance_ratio", "newest_age_days", "business_news_count", "auto_crawled_count",
            "valuable_count", "contextual_count", "weak_count", "uncertain_sentiment_count", "noise_filtered_count",
            "exact_query_hits", "news_query_hits", "article_query_hits",
            "serper_result_count", "naver_result_count",
            "firecrawl_fallback_status", "server_elapsed_seconds", "client_elapsed_seconds", "quality_grade",
        ],
        company_rows,
    )
    raw_path.write_text(json.dumps(raw_results, ensure_ascii=False, indent=2), encoding="utf-8")

    passed = sum(row["quality_grade"] in {"A", "B"} for row in company_rows)
    mean_elapsed = sum(float(row["client_elapsed_seconds"]) for row in company_rows) / len(company_rows)
    lines = [
        "# NoteApp 한국 기업 기사 검색 품질 보고서",
        "",
        f"- 생성 시각: {generated_at.isoformat()}",
        f"- 공개 API: `{args.endpoint}`",
        f"- 검색 변형: `\"회사명\"`, `\"회사명\" 뉴스`, `\"회사명\" 기사`",
        "- 회사당 검색 호출: Serper 2회, Naver News 1회",
        "- 요청 옵션: `crawl_business_news=true`, 회사당 최대 5건",
        f"- A/B 판정: {passed}/{len(company_rows)}개 회사",
        f"- 평균 외부 왕복: {mean_elapsed:.3f}초",
        "",
        "## 회사별 결과",
        "",
        "| 회사 | 등급 | 기사 | 가치기사 | 보류감성 | 노이즈제거 | 관련 | 최신(일) | Serper | Naver | 한국 기업뉴스 | 본문 crawl | 기사쿼리 기여 | Firecrawl | 왕복(초) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|",
    ]
    for row in company_rows:
        lines.append(
            "| {company} | {quality_grade} | {result_count} | {valuable_count} | {uncertain_sentiment_count} | {noise_filtered_count} | {relevant_count} | {newest_age_days} | "
            "{serper_result_count} | {naver_result_count} | {business_news_count} | {auto_crawled_count} | "
            "{article_query_hits} | {firecrawl_fallback_status} | {client_elapsed_seconds} |".format(
                **row
            )
        )
    lines.extend(
        [
            "",
            "## 등급 기준",
            "",
            "- A: 3건 이상, 회사 관련성 100%, 최신 기사가 45일 이내",
            "- B: 1건 이상, 회사 관련성 100%, 최신 기사가 183일 이내",
            "- C: 결과는 있으나 관련성 또는 최신성 기준 미달",
            "- D: 결과 없음 또는 API 오류",
            "",
            "## 산출물",
            "",
            "- `news_quality_articles.csv`: 기사별 제목, 날짜, 출처, URL, 가치 신호, 감성 보류, crawl 결과",
            "- `news_quality_companies.csv`: 회사별 품질 지표와 등급",
            "- `news_quality_raw.json`: 공개 API 원본 응답",
        ]
    )
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(output_dir.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
