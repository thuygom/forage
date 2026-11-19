"""Homepage discovery stays useful even when no business number is confirmed."""
import unittest
from unittest.mock import patch

from core.biz_no_finder import _find_official_website, biz_no_profile, find_business_number
from test_biz_no_finder import FakeRecord, FakeSearchClient, dart_match, dart_no_match


class HomepageTest(unittest.TestCase):
    def setUp(self):
        fetcher = patch("core.biz_no_finder.fetch_homepage", return_value={"status": "skipped", "elapsed_seconds": 0.0})
        self.fetcher = fetcher.start()
        self.addCleanup(fetcher.stop)
        self.profile = biz_no_profile({'company_name': '핸디소프트'})
        for target, value in (
            ('review_candidates', {'status': 'skipped', 'calls': 0}),
            ('choose_next_tool', {'status': 'completed', 'selected_tool': 'search_bizno_directory', 'calls': 0}),
        ):
            mocked = patch('core.biz_no_finder.' + target, return_value=value)
            mocked.start()
            self.addCleanup(mocked.stop)

    def test_registry_homepage_without_number_or_search_proof(self):
        registry = dart_match('', homepage='https://www.handysoft.co.kr/company/start.do?lang=ko')(None)
        homepage, sources = _find_official_website(self.profile, registry, [])
        self.assertEqual(homepage, registry['fields']['homepage'])
        self.assertTrue(sources)

    def test_search_homepage_needs_no_number_and_rejects_third_party_links(self):
        links = [
            'https://bizno.net/article/9998877769',
            'https://www.saramin.co.kr/',
            'https://blog.naver.com/handysoft',
            'https://news.example.com/article/123',
            'https://handysoft.co.kr/report.pdf',
            'https://app.rndcircle.io/company/123',
            'https://user:pass@handysoft.co.kr/',
            'http://127.0.0.1/',
            'javascript:alert(1)',
        ]
        for url in links:
            with self.subTest(url=url):
                records = [FakeRecord(url=url, title='핸디소프트 공식 홈페이지').to_dict()]
                self.assertEqual(_find_official_website(self.profile, {}, records), (None, []))
        homepage = 'https://www.handysoft.co.kr/kor/main.do?lang=ko'
        records = [FakeRecord(url=homepage, title='핸디소프트 공식 홈페이지').to_dict()]
        self.assertEqual(_find_official_website(self.profile, {}, records)[0], homepage)

    def test_wrong_registry_company_does_not_override_matching_search(self):
        registry = dart_match('', homepage='https://unrelated.example.com/')(None)
        registry['fields']['company'] = '다른회사'
        records = [FakeRecord(url='https://handysoft.co.kr/', title='핸디소프트').to_dict()]
        self.assertEqual(_find_official_website(self.profile, registry, records)[0], 'https://handysoft.co.kr/')

    def test_discovery_independent_of_number_and_search_budget(self):
        calls = []

        class Search(FakeSearchClient):
            def search(self, query, **kwargs):
                calls.append(query)
                return ([FakeRecord(url='https://handysoft.co.kr/', title='핸디소프트')]
                        if query.endswith('공식 홈페이지') else [])

        result = find_business_number({'company_name': '핸디소프트'},
                                      search_client_factory=lambda _: Search([]), dart_lookup=dart_no_match)
        self.assertEqual(result['status'], 'not_found')
        self.assertEqual(result['official_website'], 'https://handysoft.co.kr/')
        self.assertEqual(sum(q.endswith('공식 홈페이지') for q in calls), 1)
        self.assertLessEqual(len(calls), 4)

        calls.clear()
        result = find_business_number({'company_name': '핸디소프트', 'email': 'contact@handysoft.co.kr',
                                       'address': '서울특별시 강남구 테헤란로 123'},
                                      search_client_factory=lambda _: Search([]), dart_lookup=dart_no_match)
        self.assertEqual(len(calls), 4)
        self.assertFalse(result['request']['homepage_search_used'])

    def test_supplied_or_registry_homepage_skips_extra_query(self):
        for supplied in (False, True):
            with self.subTest(supplied=supplied):
                payload = {'company_name': '핸디소프트'}
                if supplied:
                    payload['website'] = 'https://handysoft.co.kr/'
                result = find_business_number(payload, search_client_factory=lambda _: FakeSearchClient([]),
                                              dart_lookup=dart_match('9998877769', homepage='https://handysoft.co.kr/'))
                self.assertFalse(result['request']['homepage_search_used'])
                self.assertEqual(result['official_website'], None if supplied else 'https://handysoft.co.kr/')

    def test_homepage_search_failure_preserves_number(self):
        class Search(FakeSearchClient):
            def search(self, query, **kwargs):
                if query.endswith('공식 홈페이지'):
                    raise TimeoutError('homepage search timeout')
                return []

        result = find_business_number({'company_name': '핸디소프트'},
                                      search_client_factory=lambda _: Search([]),
                                      dart_lookup=dart_match('9998877769'))
        self.assertEqual(result['recommended_candidate'], '999-88-77769')
        self.assertIsNone(result['official_website'])
        self.assertTrue(result['errors'])
