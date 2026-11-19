from __future__ import annotations

import time
import httpx
import unittest
from unittest.mock import patch

from core.connectors.firecrawl import FirecrawlSearchClient


class FirecrawlSearchClientTest(unittest.TestCase):
    def test_search_uses_configured_timeout(self) -> None:
        client = object.__new__(FirecrawlSearchClient)
        client.api_key = "test-key"
        client.timeout = 2.5

        with patch(
            "core.search_manager._request",
            side_effect=httpx.ReadTimeout("fixture"),
        ) as request, patch("core.connectors.firecrawl.record_api_usage"), \
            patch("core.firecrawl_budget.reserve_credits") as reserve:
            started = time.monotonic()
            with self.assertRaises(httpx.ReadTimeout):
                client.search('"샘플코프" 뉴스', limit=3)

        self.assertEqual(request.call_args.args[1:3], ("POST", "/search"))
        self.assertAlmostEqual(request.call_args.kwargs["deadline"] - started, 2.5, delta=.05)
        self.assertNotIn("scrapeOptions", request.call_args.kwargs["body"])
        reserve.assert_called_once_with(2, "search")


if __name__ == "__main__":
    unittest.main()
