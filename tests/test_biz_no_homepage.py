import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from core import biz_no_homepage as fetcher
from core.biz_no_finder import _homepage_sources, biz_no_profile, find_business_number
from test_biz_no_finder import FakeSearchClient, dart_match, dart_no_match


class FooterTest(unittest.TestCase):
    def page(self, footer):
        return {'status': 'completed', 'url': 'https://handysoft.co.kr/',
                'html': f'<html><title>핸디소프트</title><body><footer>{footer}</footer></body></html>',
                'elapsed_seconds': 0.01}

    def test_footer_tags_split_number_and_ignore_scripts(self):
        page = self.page('핸디소프트 사업자등록번호 <span>999</span>-<b>88</b>-77769'
                         '<script>사업자등록번호 124-81-00998</script>')
        sources = _homepage_sources(page, biz_no_profile({'company_name': '핸디소프트'}))
        self.assertEqual(list(sources), ['9998877769'])
        self.assertFalse(sources['9998877769'][0]['input_domain_match'])

    def test_unrelated_footer_and_bad_checksum_are_ignored(self):
        profile = biz_no_profile({'company_name': '핸디소프트'})
        self.assertFalse(_homepage_sources(self.page('다른회사 사업자등록번호 124-81-00998'), profile))
        self.assertFalse(_homepage_sources(self.page('핸디소프트 사업자등록번호 999-88-77760'), profile))
        self.assertFalse(_homepage_sources(self.page('핸디소프트 사업자명: 핸디소프트인터넷 사업자번호: 999-88-77769'), profile))

    def test_mobile_page_follows_explicit_pc_homepage_once(self):
        mobile = self.page('핸디소프트 <a href="https://handysoft.co.kr/">PC버전</a>')
        mobile['url'] = 'https://m.handysoft.co.kr/'
        desktop = self.page('핸디소프트 사업자등록번호 999-88-77769')
        with patch('core.biz_no_finder.fetch_homepage', side_effect=[mobile, desktop]) as fetch, patch('core.biz_no_finder.review_candidates', return_value={'status': 'skipped', 'calls': 0}):
            result = find_business_number({'company_name': '핸디소프트'},
                                          search_client_factory=lambda _: FakeSearchClient([]),
                                          dart_lookup=dart_match('9998877769', homepage=mobile['url']))
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(result['business_registration_number'], '999-88-77769')
        self.assertEqual(result['candidates'][0]['sources'][-1]['url'], desktop['url'])

    def test_discovered_homepage_number_enters_decision_and_conflict_handling(self):
        for registry_number, expected in [('9998877769', 'found'), ('1248100998', 'ambiguous')]:
            with self.subTest(expected=expected), patch('core.biz_no_finder.fetch_homepage', return_value=self.page('핸디소프트 사업자등록번호 999-88-77769')), patch('core.biz_no_finder.review_candidates', return_value={'status': 'skipped', 'calls': 0}):
                result = find_business_number({'company_name': '핸디소프트'},
                                              search_client_factory=lambda _: FakeSearchClient([]),
                                              dart_lookup=dart_match(registry_number, homepage='https://handysoft.co.kr/'))
                self.assertEqual(result['status'], expected)
                self.assertTrue(result['request']['crawl_performed'])
                self.assertEqual(result['subtasks'][0]['count'], 1)

    def test_supplied_homepage_only_number_and_fetch_failure(self):
        for page, expected in [(self.page('핸디소프트 사업자등록번호 999-88-77769'), '999-88-77769'),
                               ({'status': 'failed', 'elapsed_seconds': 0, 'error': 'timeout'}, None)]:
            with self.subTest(expected=expected), patch('core.biz_no_finder.fetch_homepage', return_value=page), patch('core.biz_no_finder.choose_next_tool', return_value={'selected_tool': 'finish_search'}), patch('core.biz_no_finder.review_candidates', return_value={'status': 'skipped', 'calls': 0}):
                result = find_business_number({'company_name': '핸디소프트', 'website': 'https://handysoft.co.kr/'},
                                              search_client_factory=lambda _: FakeSearchClient([]), dart_lookup=dart_no_match)
                self.assertEqual(result['recommended_candidate'], expected)
                self.assertIsNone(result['business_registration_number'])
                self.assertEqual(bool(result['errors']), expected is None)


class FetchTest(unittest.TestCase):
    def run_fetch(self, handler, validator=None):
        client_type = httpx.AsyncClient
        with patch.object(fetcher.httpx, 'AsyncClient', side_effect=lambda **kwargs: client_type(transport=httpx.MockTransport(handler), **kwargs)), patch.object(fetcher, 'validate_public_url', validator or AsyncMock()):
            return asyncio.run(fetcher._fetch('https://example.com/', True))

    def test_static_footer_and_robots(self):
        calls = []
        def handle(request):
            calls.append(str(request.url))
            if request.url.path == '/robots.txt':
                return httpx.Response(200, text='User-agent: *\nDisallow: /private')
            return httpx.Response(200, headers={'content-type': 'text/html; charset=utf-8'}, content='<footer>사업자등록번호 999-88-77769</footer>'.encode())
        self.assertIn('999-88-77769', self.run_fetch(handle)['html'])
        self.assertEqual(len(calls), 2)

    def test_redirect_rechecks_robots_path(self):
        calls = []
        def handle(request):
            calls.append(request.url.path)
            if request.url.path == '/robots.txt':
                return httpx.Response(200, text='User-agent: *\nDisallow: /private')
            return httpx.Response(302, headers={'location': '/private'})
        with self.assertRaisesRegex(ValueError, 'robots policy denied'):
            self.run_fetch(handle)
        self.assertEqual(calls, ['/robots.txt', '/'])

    def test_redirect_cannot_fetch_private_destination(self):
        calls = []
        def handle(request):
            calls.append(str(request.url))
            if request.url.path == '/robots.txt':
                return httpx.Response(404)
            return httpx.Response(302, headers={'location': 'http://127.0.0.1/'})
        async def validate(url):
            if '127.0.0.1' in url:
                raise ValueError('Non-public brand URL')
        with self.assertRaisesRegex(ValueError, 'Non-public'):
            self.run_fetch(handle, AsyncMock(side_effect=validate))
        self.assertEqual(len(calls), 2)

    def test_oversized_response_rejected(self):
        def handle(request):
            if request.url.path == '/robots.txt':
                return httpx.Response(404)
            return httpx.Response(200, content=b'x' * (fetcher.MAX_BYTES + 1))
        with self.assertRaisesRegex(ValueError, 'too large'):
            self.run_fetch(handle)
