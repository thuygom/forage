# Forage

곰이 먹이를 찾아다니듯(forage) 웹에서 근거를 찾아 모으는 Python 프로젝트입니다. 여러 검색 API와 웹 수집기, 브라우저 자동화를 하나의 근거 수집 파이프라인으로 연결합니다. 검색 결과를 얻는 것에서 끝내지 않고, URL 유형 판별·본문 수집·출처 정규화·호출량 기록을 같은 흐름에서 처리합니다. 브라우저 조작이 필요한 페이지는 같은 저장소에 포함한 ego-browser Linux 런타임으로 수집합니다.

모은 근거로 기업 보고서를 쓰는 [Digest](https://github.com/thuygom/digest)와 짝을 이룹니다. Digest에서 `DIGEST_CRAWLER_URL`을 이 서버 주소로 지정하면 JS 페이지 렌더링을 Forage에 맡기고, 같은 PostgreSQL을 쓰면 Forage가 쌓은 기사·로고 캐시를 읽습니다.

> [!IMPORTANT]
> **Forage는 데이터 거버넌스를 지키면서 쓰는 수집기입니다.**
>
> [last30days](https://github.com/mvanhorn/last30days-skill)는 한 주제의 최근 30일을 여러 커뮤니티에서 모아 정리해 주는 훌륭한 리서치 스킬입니다. Forage와 [Digest](https://github.com/thuygom/digest)는 그 방식을 기업 조사(B2B)로 옮긴 것입니다.
>
> 다만 이런 수집 도구를 회사 망에서 통제 없이 돌리면 **회사 IP가 차단되고, 수집에 쓴 계정이 정지될 수 있습니다.** 피해는 실행한 한 사람에서 끝나지 않습니다. 같은 IP를 쓰는 동료 모두의 접속이 막히고, 정지된 계정은 되찾기 어렵습니다.
>
> 그래서 Forage에서는 수집 속도, 차단 신호, 호출 기록을 사람이 아니라 코드가 관리합니다. robots.txt 확인, 호스트별 지연, 차단 감지 뒤 휴식, 제공자별 사용량 기록이 기본값입니다. 기본값을 벗어나는 경로도 있습니다. 그 경로와 위험은 [위험과 책임 있는 사용](#위험과-책임-있는-사용)에 그대로 적었습니다.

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

## 데이터 거버넌스

기본 설정에서 코드가 지키는 것들입니다.

| 지키는 것 | 기본 동작 | 코드 |
| --- | --- | --- |
| 사이트 운영자의 의사 | 요청 전에 robots.txt를 확인하고 Crawl-delay를 따릅니다. 로그인·CAPTCHA 형태의 URL은 요청하지 않습니다. | `core/politeness.py`, `core/crawlers.py` |
| 요청 속도 | 같은 호스트에는 기준 2초, 공공기관 도메인에는 기준 10초를 두고 요청마다 0.5~1.5배로 흔듭니다(2초 기준이면 1~3초). 브라우저 수집기의 기준은 5초입니다. | `core/politeness.py`, `core/registry.py` |
| 차단 신호 | 봇 확인 페이지나 403·429·503이 두 번 이어지면 그 호스트를 10분에서 최대 6시간까지 쉬게 하고 Retry-After를 따릅니다. 10분 안에 세 호스트 이상이 막히면 우리 IP가 표시된 것으로 보고 직접 수집 전체를 15분 멈춥니다. | `core/crawl_health.py`, `core/bot_detection.py` |
| 호출 기록 | 제공자별 호출 수와 응답의 한도 헤더를 날짜별 파일로 남깁니다. `python -m core.cli usage`로 봅니다. | `core/usage.py` |
| 출처 | 결과를 URL, 수집 시각, 수집기, 신뢰도 근거가 담긴 `EvidenceRecord`로 정규화합니다. 검색 결과 요약은 후보 근거로만 다루고 원문 확인을 요구합니다. | `core/schema.py`, `core/registry.py` |
| 개인정보 | 본문에서 이메일·전화번호·주민등록번호 형태를 찾아 `pii_flags`와 `policy_risk`에 표시합니다. | `core/utils.py` |
| 내부망 | URL 유형 판별기는 사설·로컬 주소와 클라우드 메타데이터 주소를 거부합니다. | `core/url_capability_router/security.py` |
| 키 | 실제 키는 저장소에 없습니다. 환경 변수, `*_FILE`, 프로젝트의 `key/`에서만 읽습니다. | `core/credentials.py` |

`python -m core.cli doctor`는 어떤 키가 있고 어떤 수집기가 준비됐는지와 수집기별 정책을 한 번에 보여 줍니다. 회사에서 쓰기 전에 먼저 실행해 보시기 바랍니다.

## 위험과 책임 있는 사용

아래 기능은 저장소에 들어 있고 동작합니다. 쓰는 순간 위험은 실행한 사람과 그 조직이 집니다. 대상 사이트의 약관, 사내 보안·법무 기준, 개인정보 관련 법을 먼저 확인하시기 바랍니다.

| 기능 | 기본 상태 | 위험 |
| --- | --- | --- |
| robots.txt 확인 끄기 (`respect_robots=False`, CLI의 `--ignore-robots`, 환경 변수 `WEB_SEARCH_RESPECT_ROBOTS=false`) | CLI와 수집기 기본값은 확인합니다. | 끄면 운영자가 거부한 경로를 수집하게 됩니다. 차단, 약관 위반, 분쟁의 원인이 됩니다. `--ignore-robots`는 내부 시험용입니다. |
| 코드가 robots 확인을 끄고 호출하는 경로 | 로고 수집(`core/logo.py`), 인물 근거의 직접 URL 수집(`core/person_evidence_finder.py`), 완성 API의 기사·썸네일·홈페이지·프로필 수집(`core/noteapp_complete.py`), `enterpriseDB/` 보강 스크립트 | 이 경로들은 호스트별 지연과 차단 감지는 유지하지만 robots.txt는 확인하지 않습니다. 대상 사이트가 수집을 허용하는지 직접 확인한 뒤에 쓰시기 바랍니다. |
| `playwright_stealth`, `stealth_browser` 수집기 | `auto` 수집기의 순서에 들어 있습니다. `stealth_browser`의 실행 엔진은 포함하지 않아 따로 설치해야 동작합니다. | 자동화 브라우저의 흔적을 줄이는 엔진입니다. 많은 사이트의 약관이 이런 접근을 금지하고, 탐지되면 **IP 차단**으로 이어집니다. 로그인·CAPTCHA 우회는 하지 않으며 그런 형태의 URL은 거부합니다. 꼭 필요하지 않으면 `--crawler static`으로 고정하시기 바랍니다. |
| `apify_linkedin` 수집기와 프로필 검색 | `APIFY_API_TOKEN`이 있어야 동작합니다. | LinkedIn 공개 프로필을 제3자 Actor로 읽습니다. LinkedIn 약관은 자동 수집을 금지하며, 책임은 토큰 소유자에게 있습니다. 연락처 필드는 지우지만 개인정보 처리 근거는 사용자가 마련해야 합니다. |
| 인물 근거 수집 (`core/person_evidence_finder.py`, `core/linkedin_finder.py`) | 요청할 때만 동작합니다. | 결과가 개인정보입니다. 수집 목적, 보관 기간, 삭제 절차를 정하고 쓰시기 바랍니다. |
| 유료 API (Serper, Firecrawl, WaterCrawl, Apify, OpenAI) | 키가 없으면 호출하지 않습니다. | 비용이 발생하고, 조회어와 대상 URL이 제공자에게 전달됩니다. 계약과 보존 정책을 확인하시기 바랍니다. |
| 언론사 RSS 목록 (`core/data/publisher_feeds.json`) | 이용 제한 문구가 확인되지 않은 피드만 담았습니다. | 이용 허락을 뜻하지 않습니다. 기사 본문의 저장과 재배포는 각 매체의 조건을 따라야 합니다. |

`auto` 수집기는 한 요청의 시간 한도(기본 30초) 안에서 다음 로컬 엔진을 차례로 시도합니다. 차단 페이지로 판정된 URL은 유료 수집 서비스로 넘기지 않으며, 같은 호스트에서 차단이 두 번 이어지면 그 호스트를 쉬게 합니다. 호스트가 쉬는 동안에는 다른 방법으로 다시 시도하지 말고 기다리시기 바랍니다.

## Claude 스킬

[last30days](https://github.com/mvanhorn/last30days-skill)처럼 에이전트가 바로 쓸 수 있도록 스킬을 함께 넣었습니다. 스킬은 위의 기본값을 벗어나지 않도록 에이전트에게 지시합니다([skills/forage/SKILL.md](skills/forage/SKILL.md)).

```text
/plugin marketplace add thuygom/forage
/plugin install forage@forage
```

설치한 뒤 `/forage 예시 회사 최근 수주 소식`처럼 부르면, 에이전트가 공식 검색 API로 후보를 찾고 허용된 페이지만 수집해 출처가 붙은 근거 목록을 돌려줍니다. 플러그인을 쓰지 않는다면 `skills/forage/`를 `~/.claude/skills/`에 복사하고 `FORAGE_HOME`에 이 저장소의 경로를 지정하면 됩니다. 근거를 보고서로 엮는 일은 [Digest의 스킬](https://github.com/thuygom/digest/tree/main/skills/digest)이 맡습니다.

## 검증 범위

테스트는 URL 분류, 제공자 응답 처리, robots.txt와 요청 지연, 차단 감지와 호스트 휴식, 캐시, 뉴스 선별 규칙, 기업 식별, 자원 관리, `ego_lite` 동작 제한을 검사합니다. 외부 유료 API의 현재 가용성이나 웹사이트별 수집 성공률을 보장하지는 않습니다. `ego_lite`의 실제 브라우저 테스트는 런타임을 빌드하고 Chromium이 있을 때만 실행됩니다. `tests/test_import_serper_log.py`의 한 건은 시스템에 시간대 데이터(tzdata)가 있어야 통과합니다.

## 공개 범위

이 저장소는 비공개 원본에서 분류해 내보낸 공개본이며, 원본의 Git 이력을 포함하지 않습니다.

- 포함: 검색·수집·판별·캐시·자원 관리·뉴스 선별·기업 식별의 일반 코드와 그 테스트.
- 제외: 특정 업무 시스템 연동, 제휴 매체 피드, 운영 알림, 운영 데이터와 수집 결과, 평가용 데이터, 모델 가중치, 배포 구성, 내부 문서.
- 치환: 내부 주소와 키 경로는 로컬 기본값으로, 테스트의 회사·인물 이름은 가상의 이름으로 바꿨습니다. 이름에 의존하던 테스트 일부는 제외했습니다.
- 언론사 RSS 목록(`core/data/publisher_feeds.json`)은 이용 제한 문구가 확인되지 않은 피드만 담았습니다. 이는 이용 허락을 뜻하지 않으며, 사용 전에 각 매체의 조건을 확인해야 합니다.

기사 감성 기능은 별도 모델 파일이, 군집 기능은 선택 의존성이 필요합니다. 외부 `stealth-browser` 실행 엔진과 WaterCrawl 서버 소스는 포함하지 않으며 별도 설치가 필요합니다. 대시보드는 로컬 개발용이며 인터넷에 직접 노출하는 서비스 구성이 아닙니다.

## 감사와 출처

Forage는 아래 프로젝트들 위에 서 있습니다. 만든 분들께 감사드립니다. 각 프로젝트의 기능은 Forage의 독자적인 성과가 아닙니다.

| 프로젝트 | Forage에서의 쓰임 |
| --- | --- |
| [last30days](https://github.com/mvanhorn/last30days-skill) (Matt Van Horn, MIT) | 리서치를 에이전트 스킬로 묶는 방식을 여기서 배웠습니다. 코드는 가져오지 않았습니다. |
| [ego-lite](https://github.com/citrolabs/ego-lite) (CitroLabs, MIT) | `external/ego-lite-linux/`의 ego-browser SDK 원본입니다. Linux Chromium에서 돌도록 연결 부분만 더했습니다. |
| [stealth-browser](https://github.com/Rusheesonu/stealth-browser) (Rushi, Apache-2.0) | `core/_vendor/stealth_detect.py`는 이 프로젝트의 차단 감지 모듈을 수정 없이 가져온 것입니다. 실행 엔진은 포함하지 않았습니다. |
| [Playwright](https://github.com/microsoft/playwright), [playwright-stealth](https://github.com/Mattwmaster58/playwright_stealth), [Stagehand](https://github.com/browserbase/stagehand) | 브라우저 수집기가 호출하는 선택 의존성입니다. |
| [nodriver](https://github.com/ultrafunkamsterdam/nodriver), [curl_cffi](https://github.com/lexiforest/curl_cffi), [camoufox](https://github.com/daijro/camoufox) | stealth-browser가 고르는 엔진입니다. 설치했을 때만 쓰입니다. |
| [Firecrawl](https://github.com/firecrawl/firecrawl), [WaterCrawl](https://github.com/watercrawl/WaterCrawl), [Apify](https://apify.com) | 키를 설정했을 때 호출하는 외부 수집 서비스입니다. 서버 코드는 포함하지 않았습니다. |
| [TOON](https://github.com/toon-format/toon) | 수집 결과를 저장하는 형식입니다. |

포함된 외부 코드의 저작권 고지는 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)에 있습니다. 검색 API, 브라우저 엔진, Python 의존성은 각자의 약관과 라이선스를 따릅니다. 
## 라이선스

Forage의 자체 코드는 [MIT](LICENSE)입니다. `external/ego-lite-linux/`의 ego-browser SDK(CitroLabs, MIT)와 `core/_vendor/stealth_detect.py`(Rushi, Apache-2.0)는 각 원저작자의 라이선스를 따르며, 해당 고지는 그대로 두었습니다. 선택 의존성 가운데 nodriver와 Firecrawl은 AGPL-3.0이므로, 설치하거나 서버를 직접 운영할 때는 그 조건을 확인하시기 바랍니다.
