import unittest
from unittest.mock import AsyncMock,patch
from types import SimpleNamespace
import asyncio

from core.brand_assets import public_resource_router,validate_public_url


class BrandResourceTest(unittest.IsolatedAsyncioTestCase):
    async def test_entrypoint_blocks_private_url_before_browser_or_robots_request(self):
        with patch.object(asyncio.get_running_loop(),'getaddrinfo',AsyncMock(return_value=[(2,1,6,'',('127.0.0.1',443))])):
            with self.assertRaises(ValueError):await validate_public_url('https://localhost/')

    async def test_private_asset_and_credentials_are_blocked(self):
        router=public_resource_router()
        route=SimpleNamespace(request=SimpleNamespace(url='https://localhost/logo.png',resource_type='image'),abort=AsyncMock(),continue_=AsyncMock())
        with patch.object(asyncio.get_running_loop(),'getaddrinfo',AsyncMock(return_value=[(2,1,6,'',('127.0.0.1',443))])):
            await router(route)
        route.abort.assert_awaited_once();route.continue_.assert_not_awaited()
        route.request.url='https://user:secret@example.org/'
        await router(route)
        self.assertEqual(route.abort.await_count,2)
