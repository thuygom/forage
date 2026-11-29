---
name: forage
description: "B2B evidence collection under data governance. Searches official search APIs and collects public pages about a company or market, then returns source-linked evidence records. Use for company research, customer or vendor due diligence, competitor and industry news, 기업 조사, 거래처 조사, 경쟁사 뉴스, 근거 수집."
argument-hint: 'forage 예시전자 최근 수주 소식 | forage official pages and news for Example Corp'
allowed-tools: Bash, Read, Write
---

# Forage

Forage finds and collects public evidence about companies: official pages, news, filings and search results, each with its URL and retrieval time. It is the B2B counterpart of a personal research skill such as [last30days](https://github.com/mvanhorn/last30days-skill). The difference is the setting. On a company network, careless collection gets the **company IP blocked** and the **accounts used for collection suspended**, and everyone who shares that IP pays for it. Forage keeps request rate, block signals and usage records under the code's control. Your job is to keep it that way.

## Governance rules

These rules come before the user's wish for more results. If a rule stops you, say which rule and what the user can do.

1. **Keep robots.txt on.** Never pass `--ignore-robots` and never set `WEB_SEARCH_RESPECT_ROBOTS=false`.
2. **Use the plainest collector that works.** Start with `--crawler static`. Use `--crawler playwright` when a page needs JavaScript. Do not choose `auto`, `playwright_stealth`, `stealth_browser` or `apify_linkedin` on your own. `auto` starts with `playwright_stealth`. Those collectors reduce the traces of an automated browser or read LinkedIn through a third party, and many sites' terms forbid that. Use them only when the user asks for one by name and confirms that the target's terms and their organization's policy allow it.
3. **Stop when a site says no.** If a result shows `bot_detection.detected: true`, HTTP 403, 429 or 503, a robots refusal, or an error that the host is resting, stop collecting from that host. Report it. Do not retry with another collector, a proxy or a VPN, and do not wait in a loop.
4. **No logins.** Never use cookies, sessions, credentials or CAPTCHA solving. Forage refuses login-shaped URLs, so do not rewrite a URL to get past that check.
5. **One host at a time.** Let the built-in delay run (a 2-second base, 10 seconds for government hosts, varied by 0.5 to 1.5 times per request). Do not start parallel commands against the same host.
6. **Say what leaves the building.** Before the first paid or third-party call in a session (Serper, Firecrawl, WaterCrawl, Apify, OpenAI), tell the user which provider will receive the query or URL and that it may cost money.
7. **People are not companies.** Collect evidence about a person only for a stated business purpose and only in their professional role. Do not keep phone numbers, personal emails or home addresses. Report any `pii_flags` in a result.
8. **A snippet is a lead, not evidence.** Cite a claim only after the page itself was collected. Every claim in your answer carries its `url` and `retrieved_at`.

## Setup

Find the repository root. Use `FORAGE_HOME` when it is set. Otherwise use the directory two levels above this file when it contains `core/cli.py`. If neither exists, ask the user to clone `https://github.com/thuygom/forage` and set `FORAGE_HOME`.

```bash
cd "$FORAGE_HOME"
test -d .venv || python3 -m venv .venv
.venv/bin/python -m pip install -q -e .
.venv/bin/python -m core.cli doctor
```

`doctor` lists which provider keys are present and which collectors are ready. Keys come from environment variables, `*_FILE` variables or the project's `key/` directory. Never print a key value. `--crawler playwright` also needs `pip install -e '.[playwright]'` and `python -m playwright install chromium`.

With no keys, `crawl --crawler static` still works on URLs the user gives you. Searching needs at least one of `NAVER_CLIENT_ID` and `NAVER_CLIENT_SECRET` (Korean web and news) or `SERPER_API_KEY`.

## Workflow

1. **Scope.** Restate the company (legal name, homepage if known), the question and the period. For a Korean company, search with the Korean name.
2. **Search.** Run two or three focused queries. Results are candidate records.

   ```bash
   .venv/bin/python -m core.cli -o /tmp/forage-search.json search "예시전자 수주" --provider naver_news --limit 10 --local
   ```

   Providers: `naver_web`, `naver_news`, `serper`, `youtube`, `firecrawl_search`, `watercrawl_search`. `-o` goes before the subcommand.
3. **Select.** Keep the official site, filings and original reporting. Drop reposts of the same story and pages you cannot attribute.
4. **Collect.** Fetch each selected page once.

   ```bash
   .venv/bin/python -m core.cli -o /tmp/forage-page.json crawl "https://example.com/news/1" --crawler static --local --evidence --query "예시전자 수주"
   ```

   `enrich "<query>" --provider naver_news --limit 5 --crawler static --local` does search and collection in one step.
5. **Check each record.** Read `raw_payload_json.bot_detection`, `raw_payload_json.status_code`, `policy_risk` and `pii_flags`. Apply rule 3 and rule 7.
6. **Answer.** Give the findings as short statements, each followed by its source link and retrieval date. Separate what the sources say from what you infer. List what you could not collect and why (robots refusal, block, missing key).
7. **Account.** Run `.venv/bin/python -m core.cli usage --days 1` and report the calls made per provider.

## Output

An evidence record has `title`, `url`, `canonical_url`, `snippet`, `retrieved_at`, `published_at`, `query`, `confidence`, `confidence_reason`, `policy_risk`, `pii_flags` and `raw_payload_json` (collector, status code, politeness delay, block detection).

## Hand-off

To turn evidence into a quarterly company report with quoted sources, use the Digest skill (`https://github.com/thuygom/digest`). Start Forage's local server with `python scripts/serve_crawl_dashboard.py --host 127.0.0.1 --port 9101` and set Digest's `DIGEST_CRAWLER_URL` to that address. The server is for local use. Do not expose it to the internet.
