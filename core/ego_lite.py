"""Run the ego-browser SDK through this server's Linux Chromium bridge."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import signal
import subprocess
import time

from .crawlers import _LOCAL_BROWSER_SLOTS, USER_AGENT, ensure_public_allowed, ensure_public_url_shape, make_polite_gate
from .schema import CrawlResult


def runtime_command() -> str:
    default = str(Path(__file__).resolve().parents[1] / 'external' / 'ego-lite-linux' / 'scripts' / 'ego-browser-linux')
    return os.getenv('EGO_BROWSER_COMMAND', default).strip()


def chromium_path() -> str | None:
    """EGO_BROWSER_CHROMIUM, else the newest Playwright Chromium on this host or image.

    The launcher's built-in default names one Playwright build; images and hosts carry others.
    """
    configured = os.getenv('EGO_BROWSER_CHROMIUM', '').strip()
    if configured:
        return configured
    roots = [os.getenv('PLAYWRIGHT_BROWSERS_PATH', '').strip(), str(Path.home() / '.cache' / 'ms-playwright')]
    found = [path for root in roots if root and root != '0'
             for path in Path(root).glob('chromium-*/chrome-linux*/chrome') if os.access(path, os.X_OK)]
    if not found:
        return None
    return str(max(found, key=lambda path: int(path.parts[-3].rsplit('-', 1)[-1]) if path.parts[-3].rsplit('-', 1)[-1].isdigit() else -1))


def validate_actions(actions: object) -> list[dict]:
    if not isinstance(actions, list) or len(actions) > 20:
        raise ValueError('ego_lite actions must be a list of at most 20 actions')
    fields = {'click': {'type', 'selector'}, 'fill': {'type', 'selector', 'value'},
              'press': {'type', 'selector', 'key'}, 'wait_for': {'type', 'selector'},
              'wait': {'type', 'milliseconds'}}
    for action in actions:
        if not isinstance(action, dict) or not isinstance(action.get('type'), str) or action['type'] not in fields:
            raise ValueError('unsupported ego_lite action')
        if set(action) != fields[action['type']]:
            raise ValueError('missing or unsupported ego_lite action fields')
        if 'selector' in action:
            selector = action['selector']
            if not isinstance(selector, str) or not selector.strip() or len(selector) > 1000 or selector.startswith('@'):
                raise ValueError('use a stable selector; refs cannot cross ego_lite requests')
        for key, limit in (('value', 4000), ('key', 80)):
            if key in action and (not isinstance(action[key], str) or len(action[key]) > limit):
                raise ValueError(f'ego_lite {key} must be a string of at most {limit} characters')
        if 'milliseconds' in action:
            value = action['milliseconds']
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 3000:
                raise ValueError('ego_lite wait must be between 0 and 3000 milliseconds')
    return actions


CAPTURE_SCRIPT = r'''
const task = await taskSpace('Websearch article capture');
const page = task.page('p1');
// Identify as this crawler like the other local engines; some sites 403 the browser default.
await page.cdp('Network.setUserAgentOverride', {userAgent: request.user_agent});
await page.goto(request.url, {timeout: request.timeout});
for (const action of request.actions) {
  if (action.type === 'click') await page.click(action.selector, {timeout: 5000});
  else if (action.type === 'fill') await page.fill(action.selector, action.value, {timeout: 5000});
  else if (action.type === 'press') await page.press(action.selector, action.key, {timeout: 5000});
  else if (action.type === 'wait_for') await page.waitForSelector(action.selector, {timeout: 5000});
  else if (action.type === 'wait') await page.waitForTimeout(action.milliseconds);
}
const pageSnapshot = (await page.snapshot({scope: 'full_page'})).slice(0, 50000);
const result = await page.evaluate(() => {
  const main = document.querySelector('article, main, [role="main"]') || document.body;
  return {
    url: location.href, title: document.title,
    text: (main?.innerText || '').slice(0, 200000),
    html: document.documentElement.outerHTML.slice(0, 1000000),
    status_code: performance.getEntriesByType('navigation')[0]?.responseStatus || null,
  };
});
result.snapshot = pageSnapshot;
if (request.screenshot) result.screenshot_path = await page.screenshot({path: request.screenshot});
console.log(JSON.stringify(result));
'''


class EgoLiteCrawler:
    name = 'ego_lite'

    def __init__(self, *, respect_robots=True, polite_gate=None, timeout_seconds=None, screenshot_path=None):
        self.respect_robots = respect_robots
        self.polite_gate = make_polite_gate(respect_robots=respect_robots, polite_gate=polite_gate)
        self.timeout = 45.0 if timeout_seconds is None else float(timeout_seconds)
        if not math.isfinite(self.timeout) or not 0 < self.timeout <= 120:
            raise ValueError('ego_lite timeout must be greater than zero and at most 120 seconds')
        self.screenshot_path = Path(screenshot_path).resolve() if screenshot_path else None

    def crawl(self, url: str) -> CrawlResult:
        return self.crawl_with_actions(url, [])

    def crawl_with_actions(self, url: str, actions: list[dict]) -> CrawlResult:
        actions = validate_actions(actions)
        ensure_public_url_shape(url)
        from urllib.parse import urlsplit
        parsed = urlsplit(url)
        if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError('ego_lite requires an HTTP/HTTPS URL without credentials')
        command = runtime_command()
        if not os.path.isfile(command) or not os.access(command, os.X_OK):
            return CrawlResult.build(url=url, crawler=self.name, error='ego_lite runtime is unavailable; build external/ego-lite-linux or set EGO_BROWSER_COMMAND')
        ensure_public_allowed(url, self.polite_gate)
        self.polite_gate.wait_before_request(url, max_wait_seconds=self.timeout)
        if not _LOCAL_BROWSER_SLOTS.acquire(timeout=min(1.0, self.timeout)):
            return CrawlResult.build(url=url, crawler=self.name, error='local browser capacity busy')
        started = time.monotonic()
        process = None
        try:
            request = {'url': url, 'actions': actions, 'timeout': max(1, int(self.timeout * 1000)), 'user_agent': USER_AGENT,
                       'screenshot': str(self.screenshot_path) if self.screenshot_path else None}
            # Caller strings are JSON data; the executable script is always fixed.
            script = 'const request = ' + json.dumps(request, ensure_ascii=True, allow_nan=False) + ';\n' + CAPTURE_SCRIPT
            chromium = chromium_path()
            environment = {**os.environ, **({'EGO_BROWSER_CHROMIUM': chromium} if chromium else {})}
            process = subprocess.Popen([command, 'nodejs'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, text=True, start_new_session=True, env=environment)
            stdout, stderr = process.communicate(script, timeout=self.timeout)
            if process.returncode:
                raise RuntimeError(f'ego_lite exited {process.returncode}: {stderr[-2000:]}')
            value = json.loads(stdout)
            if not isinstance(value, dict) or not all(isinstance(value.get(key), str) for key in ('url', 'title', 'text', 'html', 'snapshot')):
                raise ValueError('invalid ego_lite capture response')
            final_url = urlsplit(value['url'])
            if final_url.scheme not in {'http', 'https'} or not final_url.hostname:
                raise ValueError('ego_lite navigation returned a non-HTTP page')
            ensure_public_url_shape(value['url'])
            status = value.get('status_code')
            if status is not None and (type(status) is not int or not 100 <= status <= 599):
                raise ValueError('invalid ego_lite response status')
            self.polite_gate.record_response(value['url'], status)
            return CrawlResult.build(url=value['url'], crawler=self.name, title=value['title'], text=value['text'],
                html=value['html'], status_code=status, screenshot_path=value.get('screenshot_path'),
                raw_payload={'engine': 'ego_sdk_linux_chromium', 'snapshot': value['snapshot'],
                             'action_count': len(actions), 'elapsed_seconds': round(time.monotonic()-started, 3),
                             'politeness': self.polite_gate.latest_event_for(value['url'])})
        except Exception as exc:
            self.polite_gate.record_error(url, str(exc))
            return CrawlResult.build(url=url, crawler=self.name, error=f'{type(exc).__name__}: {exc}')
        finally:
            try:
                if process is not None and process.poll() is None:
                    # The CLI handles TERM and closes its separately owned Chromium group.
                    try: os.killpg(process.pid, signal.SIGTERM)
                    except ProcessLookupError: pass
                    try: process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        try: os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError: pass
                        process.wait(timeout=2)
            finally:
                _LOCAL_BROWSER_SLOTS.release()
