import unittest
from unittest.mock import patch

from core import site_map


class SiteMapTest(unittest.TestCase):
    def test_api_shapes_same_domain_and_download_queries(self):
        links = ['https://example.org/download?id=7', {'url':'https://www.example.org/about','title':'회사 소개'},
                 'https://files.example.org/product.pdf','https://example.org.evil.test/fake',
                 'https://other.test/','https://user:secret@example.org/','https://example.org/download?id=7',None]
        for payload in (links,{'links':links},{'data':{'links':links}},{'data':links}):
            with self.subTest(shape=type(payload).__name__), \
                 patch.object(site_map.postgres_cache,'database_url',return_value=''), \
                 patch.object(site_map,'secret_for_env',return_value='fixture'), \
                 patch.object(site_map,'record_api_usage') as usage, \
                 patch('core.firecrawl_budget.reserve_credits') as reserve, \
                 patch('core.search_manager._request',return_value=payload):
                result=site_map.discover_site('https://example.org/')
            self.assertEqual([item['url'] for item in result['page_links']],
                ['https://example.org/download?id=7','https://www.example.org/about','https://files.example.org/product.pdf'])
            usage.assert_called_once()
            reserve.assert_called_once_with(1, 'map')

    def test_fresh_cache_avoids_provider(self):
        with patch.object(site_map.postgres_cache,'database_url',return_value='fixture'), \
             patch.object(site_map.postgres_cache,'read',return_value=({'page_links':[]},1,99999999999)), \
             patch('core.search_manager._request') as run:
            self.assertTrue(site_map.discover_site('https://example.org/')['cache_hit'])
            run.assert_not_called()


class SiteMapSearchTest(unittest.TestCase):
    def test_search_is_sent_to_the_provider_and_keys_its_own_cache(self):
        writes, bodies = [], []
        def request(client, method, path, *, deadline, body):
            bodies.append(body)
            return {'links': ['https://example.org/invest/ir']}
        with patch.object(site_map.postgres_cache, 'database_url', return_value='fixture'), \
             patch.object(site_map.postgres_cache, 'read', return_value=None), \
             patch.object(site_map.postgres_cache, 'write', side_effect=lambda *a: writes.append(a[3])), \
             patch.object(site_map, 'secret_for_env', return_value='fixture'), \
             patch.object(site_map, 'record_api_usage'), patch('core.firecrawl_budget.reserve_credits'), \
             patch('core.search_manager._request', side_effect=request):
            site_map.discover_site('https://example.org/')
            result = site_map.discover_site('https://example.org/', 'IR')
        self.assertEqual(({'url': 'https://example.org/', 'limit': 120, 'sitemap': 'include'},
                          {'url': 'https://example.org/', 'limit': 30, 'sitemap': 'include', 'search': 'IR'}), tuple(bodies))
        self.assertNotEqual(writes[0], writes[1])
        self.assertEqual(['https://example.org/invest/ir'], [item['url'] for item in result['page_links']])
