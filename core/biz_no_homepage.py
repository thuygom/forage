"""Bounded public HTML fetch for company homepage/footer evidence."""
from __future__ import annotations

import asyncio
import time
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from .brand_assets import validate_public_url

USER_AGENT = 'webSearchAgent-bizno/1.0'
MAX_BYTES = 2 * 1024 * 1024


async def _fetch(url: str, respect_robots: bool) -> dict[str, str]:
    robots_by_origin = {}
    async with httpx.AsyncClient(timeout=8, follow_redirects=False, trust_env=False,
                                headers={'User-Agent': USER_AGENT, 'Accept': 'text/html,application/xhtml+xml'}) as client:
        async def read(target: str) -> tuple[int, httpx.Headers, bytes]:
            await validate_public_url(target)
            async with client.stream('GET', target) as response:
                chunks = bytearray()
                async for chunk in response.aiter_bytes():
                    chunks.extend(chunk)
                    if len(chunks) > MAX_BYTES:
                        raise ValueError('homepage response too large')
                return response.status_code, response.headers, bytes(chunks)

        for _ in range(5):
            parsed = urlsplit(url)
            origin = f'{parsed.scheme}://{parsed.netloc}'
            if respect_robots and origin not in robots_by_origin:
                robot_url = origin + '/robots.txt'
                for _ in range(5):
                    code, headers, body = await read(robot_url)
                    if code in {301, 302, 303, 307, 308} and headers.get('location'):
                        robot_url = urljoin(robot_url, headers['location'])
                        continue
                    break
                if code in {401, 403, 429} or code >= 500 or 300 <= code < 400:
                    raise ValueError('robots policy unavailable or denied')
                parser = RobotFileParser()
                parser.parse(body.decode('utf-8', errors='replace').splitlines() if code == 200 else [])
                robots_by_origin[origin] = parser
            if respect_robots and not robots_by_origin[origin].can_fetch(USER_AGENT, url):
                raise ValueError('robots policy denied')
            code, headers, body = await read(url)
            if code in {301, 302, 303, 307, 308} and headers.get('location'):
                url = urljoin(url, headers['location'])
                continue
            if code != 200:
                raise ValueError(f'homepage HTTP {code}')
            if not any(t in headers.get('content-type', '').lower() for t in ('text/html', 'application/xhtml+xml')):
                raise ValueError('homepage is not HTML')
            # BeautifulSoup detects legacy Korean meta charsets when handed bytes.
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(body, 'html.parser')
            return {'url': url, 'html': str(soup)}
        raise ValueError('too many homepage redirects')


def fetch_homepage(url: str, *, respect_robots: bool = True) -> dict:
    started = time.monotonic()
    try:
        result = asyncio.run(asyncio.wait_for(_fetch(url, respect_robots), timeout=20))
        return {**result, 'status': 'completed', 'elapsed_seconds': round(time.monotonic() - started, 3)}
    except Exception as exc:
        return {'status': 'failed', 'error': f'{type(exc).__name__}: {exc}',
                'elapsed_seconds': round(time.monotonic() - started, 3)}
