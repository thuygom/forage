"""Isolate the Python >=3.11 Stagehand SDK from the service's Python runtime."""
from __future__ import annotations

import asyncio
from contextlib import redirect_stdout
import json
from pathlib import Path
import signal
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.crawlers import StagehandCrawler
from core.schema import CrawlResult


def main() -> None:
    options = json.load(sys.stdin)
    url = options.pop("url")
    crawler = StagehandCrawler(**options)

    async def capture():
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        loop.add_signal_handler(signal.SIGTERM, task.cancel)
        return await asyncio.wait_for(crawler._crawl(url), timeout=max(0.05, crawler.timeout_seconds - 0.25))

    try:
        with redirect_stdout(sys.stderr):
            result = asyncio.run(capture())
    except Exception as exc:
        result = CrawlResult.build(url=url, crawler="stagehand", error=f"{type(exc).__name__}: {exc}")
    print(json.dumps(result.to_dict(), ensure_ascii=False))


if __name__ == "__main__":
    main()
