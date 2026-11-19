"""Parse reviewed public RSS/Atom feeds into unapproved article candidates.

The feed list lives in ``core/data/publisher_feeds.json``. Every entry was
checked: linked from the publisher's own site, feed URL allowed by robots.txt
(Protego), XML without DTD, item links on the publisher's own domain, parseable
publish times (zone-less times only where they were verified as KST).
Candidates carry metadata only (title, link, time, <=600 char snippet for
internal matching); outbound responses cut snippets to 200 characters.

``grade`` is the publisher's stated usage condition for its RSS/content:
- ``A`` no restriction found on the RSS guide, feed or site notice (not a licence)
- ``B`` non-commercial or personal use only
- ``C`` AI training/use prohibited
- ``U`` terms could not be read
This public catalog lists grade ``A`` feeds only.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import html
import json
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit
import re
import xml.etree.ElementTree as ET

from bs4 import BeautifulSoup

KST = timezone(timedelta(hours=9), 'KST')
DC_DATE = '{http://purl.org/dc/elements/1.1/}date'
ATOM = '{http://www.w3.org/2005/Atom}'
MAX_FEED_BYTES = 2_000_000
GRADES = ('A', 'B', 'C', 'U')
CATALOG_PATH = Path(__file__).with_name('data') / 'publisher_feeds.json'
_KOREAN_ENCODINGS = {'euc-kr': 'cp949', 'cp949': 'cp949', 'ks_c_5601-1987': 'cp949', 'x-windows-949': 'cp949'}


class FeedSource(NamedTuple):
    name: str
    url: str
    domain: str
    grade: str = 'A'
    naive_kst: bool = False
    terms_evidence: str = ''


def registrable_domain(host: str | None) -> str:
    parts = (host or '').lower().rstrip('.').split('.')
    if len(parts) >= 3 and parts[-2] in ('co', 'or', 'ne', 'go', 'ac', 're', 'pe'):
        return '.'.join(parts[-3:])
    return '.'.join(parts[-2:])


def _load_catalog(path: Path = CATALOG_PATH) -> dict[str, FeedSource]:
    rows = json.loads(path.read_text(encoding='utf-8'))['feeds']
    return {row['key']: FeedSource(row['name'], row['url'], row['domain'], row['grade'], bool(row.get('naive_kst')),
                                   row.get('terms_evidence', '')) for row in rows}


SOURCES: dict[str, FeedSource] = _load_catalog()

# Checked and deliberately left out; do not add without re-checking the reason.
EXCLUDED_FEEDS = {
    'mbn': 'feed works but the RSS terms page is robots-disallowed, terms unread',
}

_OFFSET_COLON = re.compile(r'([+-]\d{2}):(\d{2})$')


def _plain(value: str) -> str:
    # Some feeds escape again inside CDATA (&amp;quot;); undo at most 3 layers.
    for _ in range(3):
        unescaped = html.unescape(value)
        if unescaped == value:
            break
        value = unescaped
    return ' '.join(value.split())


def source_domains(*, grades: tuple[str, ...] = GRADES) -> dict[str, set[str]]:
    """Publisher names per allowed domain (one group domain may carry several brands)."""
    domains: dict[str, set[str]] = {}
    for source in SOURCES.values():
        if source.grade in grades:
            domains.setdefault(source.domain, set()).add(source.name)
    return domains


def _published_at(item: ET.Element, naive_kst: bool) -> datetime | None:
    raw = ' '.join((item.findtext('pubDate') or item.findtext(DC_DATE) or '').split())
    if not raw:
        return None
    try:
        date = parsedate_to_datetime(_OFFSET_COLON.sub(r'\1\2', raw))
    except (TypeError, ValueError, IndexError, OverflowError):
        try:
            date = datetime.fromisoformat(raw.replace('Z', '+00:00'))
        except ValueError:
            return None
    if date.tzinfo is None:
        if not naive_kst:
            return None
        date = date.replace(tzinfo=KST)
    return date


def _decode(xml: bytes) -> str:
    match = re.search(rb'encoding=["\']([A-Za-z0-9_\-]+)', xml[:200])
    declared = match.group(1).decode().lower() if match else 'utf-8'
    codec = _KOREAN_ENCODINGS.get(declared, 'utf-8-sig' if declared in ('utf-8', 'utf8') else None)
    if codec is None:
        raise ValueError('unsupported feed encoding')
    try:
        return xml.decode(codec)
    except UnicodeDecodeError as exc:
        raise ValueError('feed bytes do not match the declared encoding') from exc


def _entries(root: ET.Element):
    for item in root.findall('./channel/item'):
        yield (item.findtext('link') or '').strip(), item.findtext('title') or '', item, item.findtext('description') or ''
    for entry in root.findall(ATOM + 'entry'):
        link = entry.find(ATOM + 'link')
        yield ((link.get('href') if link is not None else '') or '').strip(), entry.findtext(ATOM + 'title') or '', entry, \
            entry.findtext(ATOM + 'summary') or entry.findtext(ATOM + 'content') or ''


def _entry_date(node: ET.Element, naive_kst: bool) -> datetime | None:
    if node.tag.startswith(ATOM):
        raw = node.findtext(ATOM + 'published') or node.findtext(ATOM + 'updated') or ''
        stub = ET.Element('item'); ET.SubElement(stub, 'pubDate').text = raw
        return _published_at(stub, naive_kst)
    return _published_at(node, naive_kst)


def extract_feed(source: str, xml: bytes) -> list[dict]:
    if source not in SOURCES or not isinstance(xml, bytes) or len(xml) > MAX_FEED_BYTES:
        raise ValueError('unknown feed or oversized data')
    text = _decode(xml)
    if '<!DOCTYPE' in text.upper() or '<!ENTITY' in text.upper() or '\x00' in text:
        raise ValueError('DTD and external entities are not supported')
    try:
        root = ET.fromstring(re.sub(r'^\s*<\?xml[^>]*\?>', '', text.lstrip('\ufeff')))
    except ET.ParseError as exc:
        raise ValueError('invalid RSS') from exc
    feed = SOURCES[source]
    output, seen = [], set()
    for url, raw_title, node, description in _entries(root):
        title = _plain(raw_title)[:300]
        try:
            parsed = urlsplit(url)
            if (parsed.scheme not in ('http', 'https') or registrable_domain(parsed.hostname) != feed.domain
                    or parsed.username or parsed.password or parsed.port not in (None, 80, 443)
                    or not title or url in seen):
                continue
        except ValueError:
            continue
        date = _entry_date(node, feed.naive_kst)
        if date is None:
            continue
        soup = BeautifulSoup(description, 'html.parser')
        for element in soup(['script', 'style']):
            element.decompose()
        snippet = _plain(soup.get_text(' ', strip=True))[:600]
        seen.add(url)
        output.append({'source': feed.name, 'title': title, 'url': url,
                       'published_at': date.isoformat(), 'snippet': snippet, 'feed': source})
    return output
