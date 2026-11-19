"""Company homepage + logo store — POST /v1/company/logo.

Requests never wait for collection. A known company is answered from websearchagent.company_logo at once
(status ready, or none when the site blocks us or has no logo — an answer, not an error). An unknown or
expired one is queued and answered "queued"; one background worker takes queued companies one at a time
when WebSearch is idle, finds the homepage when missing (request, then DART's registered homepage, then one
search), then the logo (Organization schema, header CSS,
header logo image, site icon, then the local Playwright brand capture). A crawler failure goes back to the
end of the queue. Results live six months (2026-11-18). Consumers read the table.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from . import postgres_cache
from .brand_assets import validate_public_url

_LOG = logging.getLogger(__name__)
LOGO_ENDPOINT = "/v1/company/logo"
SCHEMA_VERSION = "company_logo/v1"
MAX_HTML = 16 * 1024 * 1024
MAX_IMAGE = 2 * 1024 * 1024
MAX_CSS = 1024 * 1024
TTL = timedelta(days=183)          # six months for ready and none alike
MAX_ATTEMPTS = 8                   # crawler failures before the company is closed as none(crawler_failed)
STALE_WORK = timedelta(minutes=15)  # a 'working' row older than this lost its worker and is queued again
TYPES = {"image/svg+xml", "image/png", "image/jpeg", "image/webp", "image/gif"}


def image_type(declared, body):
    """The image type from the bytes when the server labels an image wrongly (e.g. a PNG icon sent as text/plain)."""
    if declared in TYPES:
        return declared
    head = (body or b"")[:256]
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:6] in {b"GIF87a", b"GIF89a"}:
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if b"<svg" in head.lstrip()[:200].lower():
        return "image/svg+xml"
    return declared
# Client/partner/project grids also label their images "logo"; their ancestors say whose logos they are.
THIRD_PARTY = re.compile(r"client|partner|customer|reference|portfolio|project|sponsor|award|certif|family|고객|협력|파트너|프로젝트", re.I)
BRANDING = re.compile(r"logo|brand|\bci\b", re.I)
CSS_URL = re.compile(r"url\(\s*[\"']?([^\"')]+)[\"']?\s*\)")
PRIVATE_PARAMETERS = {"token", "access_token", "signature", "sig", "expires", "authorization", "crtfc_key"}
USER_AGENT = "Mozilla/5.0 (compatible; ForageLogo/1.0)"


def homepage(value) -> str:
    text = str(value or "").strip()[:2048]
    return (text if "://" in text else "https://" + text.lstrip("/")) if text else ""


def host(value) -> str:
    try:
        return (urlsplit(homepage(value)).hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def same_site(url, site) -> bool:
    name, root = host(url), host(site)
    return bool(root and (name == root or name.endswith("." + root)))


def stable_link(url) -> bool:
    return not any(key.casefold() in PRIVATE_PARAMETERS or key.casefold().startswith("x-amz-") or key.casefold().endswith("nonce")
                   for key, _ in parse_qsl(urlsplit(url).query))


async def fetch(client, url, *, limit):
    """GET a public URL, following up to four redirects and checking every hop is a public address."""
    for _ in range(5):
        await validate_public_url(url)
        async with client.stream("GET", url, headers={"User-Agent": USER_AGENT}) as response:
            if response.status_code in {301, 302, 303, 307, 308} and response.headers.get("location"):
                url = urljoin(url, response.headers["location"])
                continue
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > limit:
                    raise ValueError("response too large")
            return str(response.url), response.status_code, response.headers, bytes(body)
    raise ValueError("too many redirects")


def light_svg(body) -> bool:
    """True when most drawn shapes are near-white: a logo for dark headers, invisible on a white page."""
    text = body.decode("utf-8", "ignore") if isinstance(body, bytes) else str(body)

    def light(color):
        color = color.strip().lower()
        if color in {"white", "#fff", "#ffffff"}:
            return True
        match = re.fullmatch(r"#([0-9a-f]{6})", color)
        return bool(match) and all(int(match[1][i:i + 2], 16) >= 0xE6 for i in (0, 2, 4))

    classes = {name: light(color) for name, color in re.findall(r"\.([\w-]+)\s*\{[^}]*?fill\s*:\s*([^;}]+)", text)}
    marks = []
    for shape in re.findall(r"<(?:path|rect|circle|ellipse|polygon|polyline|text)\b[^>]*>", text):
        fill = re.search(r"fill\s*[=:]\s*[\"']?([#\w]+)", shape)
        names = re.search(r"class=[\"']([^\"']+)", shape)
        if fill and fill.group(1).lower() != "none":
            marks.append(light(fill.group(1)))
        elif names and any(name in classes for name in names.group(1).split()):
            marks.append(any(classes.get(name) for name in names.group(1).split()))
    return bool(marks) and sum(marks) * 2 > len(marks)


def third_party(img) -> bool:
    if THIRD_PARTY.search(str(img.get("alt", ""))):
        return True
    for parent in list(img.parents)[:8]:
        label = " ".join([" ".join(parent.get("class") or []), str(parent.get("id") or "")]) if hasattr(parent, "get") else ""
        if THIRD_PARTY.search(label):
            return True
    return False


def branding_classes(soup):
    """Class names of image-less branding elements in the header or h1 (logo drawn by CSS)."""
    names = []
    for scope in soup.find_all(["header", "h1"])[:4]:
        for element in [scope, *scope.find_all(True)][:200]:
            classes = element.get("class") or []
            if element.find("img") or element.find("svg") or not any(BRANDING.search(name) for name in classes):
                continue
            names.extend(name for name in classes if BRANDING.search(name) and name not in names)
    return names[:4]


def css_backgrounds(css, names):
    """Default background image per class; the shortest selector ending in that class wins over state variants."""
    found = []
    for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        match = CSS_URL.search(body) if "background" in body else None
        if not match or match.group(1).startswith("data:"):
            continue
        for selector in selectors.split(","):
            selector = " ".join(selector.split())
            for name in names:
                if re.search(r"\." + re.escape(name) + r"$", selector):
                    found.append((len(selector), match.group(1)))
    return [url for _, url in sorted(found)][:2]


async def css_candidates(client, soup, page_url):
    names = branding_classes(soup)
    if not names:
        return []
    sheets = [urljoin(page_url, link["href"]) for link in soup.find_all("link", href=True) if "stylesheet" in (link.get("rel") or [])]
    vendor = re.compile(r"plugin|vendor|lib/|slick|swiper|bootstrap|jquery|font|icon|animate|aos", re.I)
    ordered = sorted((url for url in sheets if same_site(url, page_url)), key=lambda url: bool(vendor.search(url)))
    result = []
    for sheet in ordered[:4]:
        try:
            resolved, status, _, body = await asyncio.wait_for(fetch(client, sheet, limit=MAX_CSS), 10)
        except (httpx.HTTPError, asyncio.TimeoutError, ValueError, OSError):
            continue
        if status != 200 or not body:
            continue
        for rank, url in enumerate(css_backgrounds(body.decode("utf-8", "ignore"), names)):
            result.append((90 - rank, urljoin(resolved, url), "header_brand_css"))
        if result:
            break
    return result


def candidates(soup, page_url):
    result = []
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            value = json.loads(script.string or script.get_text())
        except (ValueError, TypeError):
            continue

        def visit(node):
            if isinstance(node, dict):
                types = node.get("@type", [])
                types = [types] if isinstance(types, str) else types
                if isinstance(types, list) and any(t in {"Organization", "Corporation", "LocalBusiness"} for t in types if isinstance(t, str)):
                    logo = node.get("logo")
                    logo = logo.get("url") or logo.get("contentUrl") if isinstance(logo, dict) else logo
                    if isinstance(logo, str):
                        result.append((100, urljoin(page_url, logo), "organization_schema"))
                for child in node.values():
                    visit(child)
            elif isinstance(node, list):
                for child in node:
                    visit(child)
        visit(value)
    for img in soup.find_all("img"):
        label = " ".join(str(img.get(k, "")) for k in ("src", "data-src", "alt", "id", "class"))
        if re.search(r"partner|customer|facebook|youtube|instagram|고객|협력", label, re.I) or third_party(img):
            continue
        if re.search(r"logo|로고|\bci\b", label, re.I):
            src = next((v for v in (img.get("src"), img.get("data-src"), (img.get("srcset") or "").split(" ")[0])
                        if v and not v.startswith("data:")), None)
            if src:
                result.append((80 if img.find_parent(["header", "h1"]) else 60, urljoin(page_url, src), "official_brand_image"))
    # Browser tab icons (favicons) are never used: too small to stand for the company.
    return result


async def acquire(client, items, page_url, state):
    attempted = state.setdefault("attempted_urls", [])
    for _, url, method in sorted(set(items), reverse=True)[:4]:
        if url in attempted or len(attempted) >= 12:
            continue
        attempted.append(url)
        try:
            resolved, status, headers, body = await asyncio.wait_for(fetch(client, url, limit=MAX_IMAGE), 12)
        except (httpx.HTTPError, asyncio.TimeoutError, ValueError, OSError):
            continue
        mime = image_type(headers.get("content-type", "").split(";")[0].lower(), body)
        if mime == "image/svg+xml" and light_svg(body or b""):
            state.setdefault("skipped_light_svg", []).append(resolved)
            continue
        if status == 200 and stable_link(resolved) and mime in TYPES and body:
            return {"image_url": resolved, "source_url": page_url, "method": method, "media_type": mime,
                    "data_url": "data:" + mime + ";base64," + base64.b64encode(body).decode()}
    return None


class CrawlerFailure(RuntimeError):
    """A failure of our crawling (network, browser, timeout) — retried later, never reported as 'no logo'."""


def browser_capture(site):
    """The visible brand from the local Playwright browser (no paid crawler). Raises CrawlerFailure when the
    browser itself failed; returns None when the page loaded and shows no usable brand."""
    from .crawlers import ObservedCrawler, PlaywrightStealthCrawler
    from .politeness import PoliteRequestGate, PolitenessPolicy
    # Same self-identifying agent as the homepage fetch; some sites refuse the browser's HeadlessChrome default.
    gate = PoliteRequestGate(PolitenessPolicy(user_agent=USER_AGENT, respect_robots=False, base_delay_seconds=5.0))
    crawler = ObservedCrawler(PlaywrightStealthCrawler(capture_brand_assets=True, respect_robots=False, timeout_ms=30000,
                                                       polite_gate=gate))
    try:
        result = crawler.crawl(site)
    except Exception as exc:
        raise CrawlerFailure("browser " + type(exc).__name__) from None
    if (result.status_code or 0) in {401, 403, 404, 410}:
        return None
    if result.error or (result.status_code or 200) >= 429:
        raise CrawlerFailure("browser " + str(result.error or result.status_code)[:120])
    if not same_site(result.url or "", site):
        return None
    for item in (result.raw_payload or {}).get("brand_assets", [])[:3]:
        data = item.get("data_url", "")
        if not data.startswith("data:image/png;base64,"):
            continue
        body = base64.b64decode(data.split(",", 1)[1], validate=True)
        if body.startswith(b"\x89PNG\r\n\x1a\n") and len(body) <= MAX_IMAGE:
            image_url = item.get("image_url")
            return {"image_url": image_url if image_url and not image_url.startswith("data:") else None,
                    "source_url": result.url, "method": item.get("method", "browser_brand_capture"),
                    "media_type": "image/png", "data_url": data}
    return None


def refresh_target(soup, page_url):
    """Where an immediate <meta http-equiv="refresh"> sends the visitor (delay of 5 s or less), or None."""
    for meta in soup.find_all("meta", attrs={"http-equiv": True, "content": True}):
        if meta["http-equiv"].strip().lower() != "refresh":
            continue
        match = re.match(r"\s*(\d+(?:\.\d+)?)\s*[;,]\s*url\s*=\s*['\"]?([^'\"\s]+)", meta["content"], re.I)
        if match and float(match[1]) <= 5:
            return urljoin(page_url, match[2])
    return None


async def find(site):
    """{'status': 'ready', 'logo'} | {'status': 'none', 'reason'}; raises CrawlerFailure to be retried."""
    state = {"attempted_urls": []}
    homepage_failed = None
    browse = site
    async with httpx.AsyncClient(timeout=8, follow_redirects=False, trust_env=False) as client:
        try:
            page, status, headers, body = await fetch(client, site, limit=MAX_HTML)
            if status in {401, 403, 404, 410}:
                return {"status": "none", "reason": "blocked" if status in {401, 403} else "not_found", "state": state}
            if status >= 429:
                homepage_failed = f"HTTP {status}"
            elif status == 200 and "html" in headers.get("content-type", ""):
                soup = BeautifulSoup(body, "html.parser")
                moved = refresh_target(soup, page)
                if moved and same_site(moved, site):  # an empty shell that sends visitors on
                    page, status, headers, body = await fetch(client, moved, limit=MAX_HTML)
                    soup = BeautifulSoup(body if status == 200 else b"", "html.parser")
                    browse = page
                logo = await acquire(client, candidates(soup, page) + await css_candidates(client, soup, page), page, state)
                if logo:
                    return {"status": "ready", "logo": logo, "state": state}
        except (httpx.HTTPError, asyncio.TimeoutError, OSError) as exc:
            homepage_failed = type(exc).__name__
        except ValueError as exc:  # non-public address, oversized page: the site cannot be read, not a crawler fault
            return {"status": "none", "reason": "not_found", "state": {**state, "error": str(exc)[:120]}}
    try:
        logo = await asyncio.to_thread(browser_capture, browse)
    except CrawlerFailure as exc:
        raise CrawlerFailure(f"homepage {homepage_failed or 'ok'}; {exc}") from None
    if logo and logo.get("image_url"):
        # The original file the page drew beats a screenshot of it (sharper, transparent background).
        async with httpx.AsyncClient(timeout=8, follow_redirects=False, trust_env=False) as client:
            original = await acquire(client, [(80, urljoin(logo["source_url"], logo["image_url"]), "browser_brand_image")],
                                     logo["source_url"], state)
        if original:
            logo = original
    if logo:
        return {"status": "ready", "logo": logo, "state": state}
    if homepage_failed:
        raise CrawlerFailure(f"homepage {homepage_failed}; browser found nothing")
    return {"status": "none", "reason": "not_found", "state": state}


# -- homepage ---------------------------------------------------------------------------------------------

def resolve_homepage(company):
    """(homepage, basis) — the request's, else DART's registered homepage, else one search. (None, None) when
    nothing names one. Raises CrawlerFailure when DART and the search both failed to answer."""
    if company.get("homepage"):
        return homepage(company["homepage"]), "request"
    from .biz_no_finder import OpenDartCompanyClient, _find_official_website, _record_dict, biz_no_profile
    profile = biz_no_profile({"company": {"회사명": company["name"]}})
    errors = []
    try:
        dart = OpenDartCompanyClient(include_reports=False).lookup(
            {"names": list(profile.get("dart_names") or []), "business_no": company.get("biz_no") or "", "corporate_no": ""})
    except Exception as exc:
        dart, _ = {}, errors.append("dart " + type(exc).__name__)
    found, _ = _find_official_website(profile, dart or {}, [])
    if found:
        return found, "dart"
    try:
        from .search import create_search_client
        client = create_search_client("serper")
        name = company["name"].replace('"', " ")[:160]
        records = [_record_dict(r) for r in client.search(f'"{name}" 공식 홈페이지', limit=7, query_intent="company_logo")]
        found, _ = _find_official_website(profile, dart or {}, records)
    except Exception as exc:
        errors.append("search " + type(exc).__name__)
        found = None
    if found:
        return found, "search"
    if len(errors) == 2:
        raise CrawlerFailure("; ".join(errors))
    return None, None


# -- store and queue ---------------------------------------------------------------------------------------

def company_of(payload):
    company = (payload or {}).get("company") if isinstance((payload or {}).get("company"), dict) else {}
    pick = lambda *keys: next((str(v).strip() for k in keys for v in (payload.get(k), company.get(k)) if v), "")
    name = pick("company_name", "name", "회사명")
    biz_no = re.sub(r"\D", "", pick("biz_no", "bizNo", "business_no", "사업자번호")) or None
    site = pick("homepage", "website", "홈페이지")
    if not (name or site):
        raise ValueError("company name or homepage is required")
    return {"name": name, "biz_no": biz_no if biz_no and len(biz_no) == 10 else None, "homepage": homepage(site) if site else None}


def logo_key(company):
    if company.get("biz_no"):
        return "biz:" + company["biz_no"]
    if company.get("homepage") and host(company["homepage"]):
        return "host:" + host(company["homepage"])
    return "name:" + re.sub(r"\s+|\(주\)|㈜|주식회사|\(유\)|유한회사", "", company["name"]).casefold()


def _connect():
    import psycopg
    dsn = postgres_cache.database_url()
    if not dsn:
        raise RuntimeError("company logo store is not configured")
    return psycopg.connect(dsn, connect_timeout=3, options="-c statement_timeout=5000")


COLUMNS = ("logo_key", "company_name", "biz_no", "homepage", "homepage_basis", "status", "reason", "logo_method",
           "logo_image_url", "logo_source_url", "logo_media_type", "logo_data_url", "attempts", "queued_at",
           "collected_at", "expires_at")


def _row(values):
    return dict(zip(COLUMNS, values)) if values else None


def answer(row, *, include_data=True):
    """The API view of a stored row."""
    if row is None:
        return None
    base = {"schema_version": SCHEMA_VERSION, "status": row["status"], "company_name": row["company_name"],
            "homepage": row["homepage"], "homepage_basis": row["homepage_basis"]}
    if row["status"] == "ready":
        base["logo"] = {"method": row["logo_method"], "image_url": row["logo_image_url"], "source_url": row["logo_source_url"],
                        "media_type": row["logo_media_type"], **({"data_url": row["logo_data_url"]} if include_data else {})}
    if row["status"] == "none":
        base["reason"] = row["reason"]
    if row["status"] in {"ready", "none"}:
        base.update(collected_at=row["collected_at"].isoformat(), expires_at=row["expires_at"].isoformat())
    if row["status"] in {"queued", "working"}:
        base["queued_at"] = row["queued_at"].isoformat() if row["queued_at"] else None
    return base


def request(payload, *, conn=None):
    """Stored answer when fresh; otherwise queue the company (once) and answer 'queued'."""
    company = company_of(payload)
    key = logo_key(company)
    if conn is None:
        with _connect() as connection:
            return request(payload, conn=connection)
    row = _row(conn.execute(f"SELECT {', '.join(COLUMNS)} FROM websearchagent.company_logo WHERE logo_key=%s", (key,)).fetchone())
    now = datetime.now(timezone.utc)
    if row and row["status"] in {"ready", "none"} and row["expires_at"] and row["expires_at"] > now:
        return answer(row, include_data=payload.get("include_data", True) is not False)
    if row and row["status"] in {"queued", "working"}:
        return answer(row)
    queued = _row(conn.execute(f"""INSERT INTO websearchagent.company_logo AS t (logo_key, company_name, biz_no, homepage, status, queued_at)
        VALUES (%s, %s, %s, %s, 'queued', now())
        ON CONFLICT (logo_key) DO UPDATE SET status='queued', queued_at=now(), not_before=NULL, attempts=0, last_error=NULL,
            company_name=COALESCE(NULLIF(EXCLUDED.company_name, ''), t.company_name),
            biz_no=COALESCE(EXCLUDED.biz_no, t.biz_no), homepage=COALESCE(EXCLUDED.homepage, t.homepage), updated_at=now()
        RETURNING {', '.join(COLUMNS)}""", (key, company["name"], company["biz_no"], company["homepage"])).fetchone())
    return answer(queued)


def claim(conn):
    """The next queued company (oldest first), marked working. Stale 'working' rows are queued again first."""
    conn.execute("UPDATE websearchagent.company_logo SET status='queued', queued_at=now(), updated_at=now() "
                 "WHERE status='working' AND started_at < now() - %s", (STALE_WORK,))
    return _row(conn.execute(f"""UPDATE websearchagent.company_logo SET status='working', started_at=now(), updated_at=now()
        WHERE logo_key = (SELECT logo_key FROM websearchagent.company_logo WHERE status='queued'
                          AND (not_before IS NULL OR not_before <= now()) ORDER BY queued_at LIMIT 1 FOR UPDATE SKIP LOCKED)
        RETURNING {', '.join(COLUMNS)}""").fetchone())


def finish(conn, key, *, status, homepage_url=None, basis=None, logo=None, reason=None):
    conn.execute("""UPDATE websearchagent.company_logo SET status=%s, reason=%s, homepage=COALESCE(%s, homepage),
        homepage_basis=COALESCE(%s, homepage_basis), logo_method=%s, logo_image_url=%s, logo_source_url=%s,
        logo_media_type=%s, logo_data_url=%s, last_error=NULL, not_before=NULL, collected_at=now(),
        expires_at=now() + %s, updated_at=now() WHERE logo_key=%s""",
        (status, reason, homepage_url, basis, (logo or {}).get("method"), (logo or {}).get("image_url"),
         (logo or {}).get("source_url"), (logo or {}).get("media_type"), (logo or {}).get("data_url"), TTL, key))


def retry_later(conn, key, attempts, error, *, homepage_url=None, basis=None):
    """Back to the end of the queue, waiting longer each time; closed as none after MAX_ATTEMPTS."""
    if attempts + 1 >= MAX_ATTEMPTS:
        conn.execute("""UPDATE websearchagent.company_logo SET status='none', reason='crawler_failed', attempts=%s,
            last_error=%s, collected_at=now(), expires_at=now() + %s, updated_at=now() WHERE logo_key=%s""",
            (attempts + 1, error[:300], TTL, key))
        return
    # Keep a homepage already found so the retry does not look it up (and search) again.
    conn.execute("""UPDATE websearchagent.company_logo SET status='queued', queued_at=now(), attempts=%s, last_error=%s,
        not_before=now() + %s, homepage=COALESCE(%s, homepage), homepage_basis=COALESCE(%s, homepage_basis),
        updated_at=now() WHERE logo_key=%s""",
        (attempts + 1, error[:300], timedelta(minutes=5 * (attempts + 1) ** 2), homepage_url, basis, key))


def process(row, conn):
    """Collect one claimed company and store the outcome."""
    company = {"name": row["company_name"], "biz_no": row["biz_no"], "homepage": row["homepage"]}
    site = basis = None
    try:
        if row["homepage"] and row.get("homepage_basis"):
            site, basis = row["homepage"], row["homepage_basis"]
        else:
            site, basis = resolve_homepage(company)
        if not site:
            finish(conn, row["logo_key"], status="none", reason="no_homepage")
            return "none"
        found = asyncio.run(find(site))
    except CrawlerFailure as exc:
        retry_later(conn, row["logo_key"], row["attempts"], str(exc), homepage_url=site, basis=basis)
        return "retry"
    if found["status"] == "ready":
        finish(conn, row["logo_key"], status="ready", homepage_url=site, basis=basis, logo=found["logo"])
    else:
        finish(conn, row["logo_key"], status="none", homepage_url=site, basis=basis, reason=found["reason"])
    return found["status"]


# -- background worker ---------------------------------------------------------------------------------------

def idle(control) -> bool:
    """WebSearch has room: normal mode, at most one request in flight, no browser in use."""
    try:
        return (control.mode == "normal" and control.requests.snapshot()["active"] <= 1
                and control.browsers.snapshot()["active"] == 0)
    except Exception:
        return False


def start_worker(control, *, interval=None):
    """One thread, one company at a time, only while WebSearch is idle. LOGO_WORKER=0 turns it off."""
    if os.getenv("LOGO_WORKER", "1") == "0" or not postgres_cache.database_url():
        return None
    pause = float(interval if interval is not None else os.getenv("LOGO_WORKER_INTERVAL_SECONDS", "5"))

    def loop():
        while True:
            time.sleep(pause)
            if not idle(control):
                continue
            try:
                with _connect() as conn:
                    row = claim(conn)
                    conn.commit()
                    if row is None:
                        continue
                    outcome = process(row, conn)
                    conn.commit()
                _LOG.info("company logo %s: %s", row["logo_key"].split(":")[0], outcome)
            except Exception as exc:
                _LOG.warning("company logo worker: %s", type(exc).__name__)

    thread = threading.Thread(target=loop, name="company-logo-worker", daemon=True)
    thread.start()
    return thread
