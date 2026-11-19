"""Jev prune live eval — real System One calls on search fixtures.

    ../.venv/bin/python tests/eval_jev_prune.py   (run from repo root)
"""

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import pipeline  # noqa: E402
from core.schema import EvidenceRecord  # noqa: E402


def record(i, title, url, snippet):
    return EvidenceRecord(result_id=f"r{i}", source="eval", source_type="search_engine_result",
                          title=title, url=url, canonical_url=url, snippet=snippet)


CASES = [
    ("삼성전자 IR 실적", [
        record(0, "삼성전자 3분기 실적 발표…영업익 9조", "https://news.example.com/1", "삼성전자가 3분기 잠정 실적을 공시했다"),
        record(1, "삼성전자 IR 일정 및 배당 정책 안내", "https://samsung.example.com/ir", "IR팀 공식 페이지"),
        record(2, "삼성SDI 배터리 공장 증설", "https://news.example.com/2", "삼성SDI가 헝가리 공장을 증설한다"),
        record(3, "갤럭시 폰 케이스 추천 10선", "https://blog.example.com/3", "갤럭시 S25 케이스 모음"),
        record(4, "삼성물산 주가 전망", "https://news.example.com/4", "증권가 리포트"),
    ]),
    ("김도현 대표 수상", [
        record(0, "김도현 샘플코프 대표, 올해의 기업인상 수상", "https://news.example.com/a", "수상 소식"),
        record(1, "김도현 선수 시즌 MVP", "https://sports.example.com/b", "동명이인 야구선수"),
    ]),
]


def main() -> int:
    for query, records in CASES:
        started = time.perf_counter()
        kept, pruned = pipeline._jev_prune(query, records)
        elapsed = (time.perf_counter() - started) * 1000
        print(f"query={query!r} {elapsed:.0f}ms")
        for r in kept:
            print(f"  KEEP  {r.title}")
        for r in pruned:
            print(f"  DROP  {r.title}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
