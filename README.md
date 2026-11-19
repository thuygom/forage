# Forage

곰이 먹이를 찾아다니듯(forage) 웹에서 근거를 찾아 모으는 Python 프로젝트입니다. 여러 검색 API와 웹 수집기, 브라우저 자동화를 하나의 근거 수집 파이프라인으로 연결합니다. 검색 결과를 얻는 것에서 끝내지 않고, URL 유형 판별·본문 수집·출처 정규화·호출량 기록을 같은 흐름에서 처리합니다. 브라우저 조작이 필요한 페이지는 같은 저장소에 포함한 ego-browser Linux 런타임으로 수집합니다.

모은 근거로 기업 보고서를 쓰는 [Digest](https://github.com/thuygom/digest)와 짝을 이룹니다. Digest에서 `DIGEST_CRAWLER_URL`을 이 서버 주소로 지정하면 JS 페이지 렌더링을 Forage에 맡기고, 같은 PostgreSQL을 쓰면 Forage가 쌓은 기사·로고 캐시를 읽습니다.

## 구조

```mermaid
flowchart LR
    Q[검색 요청] --> S[검색 제공자 어댑터]
    S --> U[URL 유형과 수집 경로 판별]
    U --> C[정적·브라우저·ego_lite 수집]
    C --> H[차단 감지와 호스트 휴식]
    H --> P[결과 정규화]
    P --> E[EvidenceRecord]
    S --> L[사용량과 실행 기록]
    C --> L
```

| 영역 | 경로 |
| --- | --- |
| 검색 제공자 | `core/connectors/` (Naver, Serper, YouTube, Firecrawl, WaterCrawl, Apify) |
| URL 판별 | `core/url_capability_router/` |
| 수집기 | `core/crawlers.py`, `core/politeness.py`, `core/crawl_health.py`, `core/bot_detection.py` |
| 브라우저 런타임 | `core/ego_lite.py`, `external/ego-lite-linux/` |
| 자원 관리 | `core/resource_control.py`, `core/resource_manager.py`, `core/search_manager.py`, `core/firecrawl_budget.py` |
| 뉴스 | `core/noteapp_complete.py`, `core/news_quality.py`, `core/news_ranking.py`, `core/publisher_pool.py`, `core/publisher_feeds.py`, `core/article_cluster.py` |
| 기업 식별 | `core/biz_no_finder.py`, `core/enterprise_official.py`, `core/enterprise_db.py`, `core/company_names.py`, `core/logo.py` |
| 인물 근거 | `core/linkedin_finder.py`, `core/person_evidence_finder.py`, `core/entity_match.py` |
| 판정 | `core/decision_client.py`, `core/article_event_decision.py`, `core/llm_confidence.py` |
| 저장과 캐시 | `core/postgres_cache.py`, `core/storage.py`, `core/news_result_cache.py`, `scripts/sql/` |
| 사용량 | `core/usage.py`, `core/workspace_usage.py`, `core/tool_runtime.py` |
| 서버 | `scripts/serve_crawl_dashboard.py` (대시보드와 HTTP API), `scripts/serve_resource_manager.py` |

`external/ego-lite-linux/`는 ego-browser SDK(CitroLabs, MIT)를 Linux Chromium에서 실행하도록 포팅한 런타임입니다. 소스째 포함하며 중첩 저장소가 아닙니다. 출처와 빌드는 [external/ego-lite-linux/README.md](external/ego-lite-linux/README.md)에 있습니다.

## 시작

Python 3.10 이상을 사용합니다.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
python -m core.cli --help
python -m pytest -q tests
```

정적 페이지 수집과 로컬 대시보드:

```bash
python -m core.cli crawl https://example.com --crawler static --local
python scripts/serve_crawl_dashboard.py --host 127.0.0.1 --port 9101
```

`ego_lite` 수집기는 런타임을 먼저 빌드해야 합니다(Node 22 이상, Chromium 필요).

```bash
python -m core.cli crawl https://example.com --crawler ego_lite --local
# 같은 임시 브라우저에서 제한된 동작을 먼저 수행합니다(click, fill, press, wait_for, wait, 최대 20개)
python -m core.cli crawl https://example.com --crawler ego_lite --local \
  --actions '[{"type":"fill","selector":"#q","value":"news"},{"type":"click","selector":"button"}]'
```

Playwright 수집이 필요하면 `python -m pip install -e '.[playwright]'`와 `python -m playwright install chromium`을 별도로 실행합니다.

## 설정

외부로 나가는 연결은 모두 설정해야 켜집니다.

| 항목 | 설정 | 기본 |
| --- | --- | --- |
| 검색·수집 제공자 키 | 환경 변수, `*_FILE`, 또는 프로젝트의 `key/` | 없음 |
| 게이트웨이 | `WEB_SEARCH_GATEWAY_URL` | 사용 안 함 |
| PostgreSQL 캐시 | `WEB_SEARCH_CACHE_DATABASE_URL` 또는 `_FILE` | 사용 안 함 |
| 사용량 전송 | `WORKSPACE_USAGE_ENDPOINT` | 전송 안 함 |
| 뉴스 실행 로그 전송 | `WEB_SEARCH_ORCH_NEWS_LOG_URL` | 전송 안 함 |
| 판정 모델 키 | `OPENAI_API_KEY` 또는 `OPENAI_API_KEY_FILE` | 없음 |

실제 키나 환경 파일은 이 저장소에 없습니다. 키 파일 자동 탐색은 프로젝트의 `key/` 안으로 한정합니다.

## 검증 범위

테스트는 URL 분류, 제공자 응답 처리, robots.txt와 요청 지연, 차단 감지와 호스트 휴식, 캐시, 뉴스 선별 규칙, 기업 식별, 자원 관리, `ego_lite` 동작 제한을 검사합니다. 외부 유료 API의 현재 가용성이나 웹사이트별 수집 성공률을 보장하지는 않습니다. `ego_lite`의 실제 브라우저 테스트는 런타임을 빌드하고 Chromium이 있을 때만 실행됩니다. `tests/test_import_serper_log.py`의 한 건은 시스템에 시간대 데이터(tzdata)가 있어야 통과합니다.

## 공개 범위

이 저장소는 비공개 원본에서 분류해 내보낸 공개본이며, 원본의 Git 이력을 포함하지 않습니다.

- 포함: 검색·수집·판별·캐시·자원 관리·뉴스 선별·기업 식별의 일반 코드와 그 테스트.
- 제외: 특정 업무 시스템 연동, 제휴 매체 피드, 운영 알림, 운영 데이터와 수집 결과, 평가용 데이터, 모델 가중치, 배포 구성, 내부 문서.
- 치환: 내부 주소와 키 경로는 로컬 기본값으로, 테스트의 회사·인물 이름은 가상의 이름으로 바꿨습니다. 이름에 의존하던 테스트 일부는 제외했습니다.
- 언론사 RSS 목록(`core/data/publisher_feeds.json`)은 이용 제한 문구가 확인되지 않은 피드만 담았습니다. 이는 이용 허락을 뜻하지 않으며, 사용 전에 각 매체의 조건을 확인해야 합니다.

기사 감성 기능은 별도 모델 파일이, 군집 기능은 선택 의존성이 필요합니다. 외부 `stealth-browser` 실행 엔진과 WaterCrawl 서버 소스는 포함하지 않으며 별도 설치가 필요합니다. 대시보드는 로컬 개발용이며 인터넷에 직접 노출하는 서비스 구성이 아닙니다.

포함된 외부 코드의 고지는 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)에 있습니다. 최상위 프로젝트의 재배포 라이선스는 아직 지정하지 않았습니다.
