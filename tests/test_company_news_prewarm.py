import unittest
from unittest.mock import patch
from scripts import prewarm_company_news_cache as warm


class CompanyNewsPrewarmTest(unittest.TestCase):
    def test_dry_run_whitelists_public_identity_and_never_calls_model_or_db(self):
        rows = warm.companies_from_input([{'name': '테스트', 'bizNo': '1234567890',
                                         'accountId': 'PRIVATE', 'memo': 'PRIVATE'}], 20)
        self.assertNotIn('PRIVATE', str(rows))
        with patch.object(warm, 'cached_identity_exists') as cache:
            result = warm.prewarm(rows)
        cache.assert_not_called()
        self.assertEqual((result['mode'], result['companies'], result['search_calls']), ('dry_run', 1, 0))

    def test_execute_skips_hit_and_stops_when_cache_write_not_verified(self):
        rows = warm.companies_from_input([{'name': '기존'}, {'name': '신규'}, {'name': '다음'}], 20)
        with patch.object(warm, 'cached_identity_exists', side_effect=[True, False, False]), \
             patch('scripts.serve_crawl_dashboard.complete_news_with_analysis', return_value={'items': []}) as compute:
            result = warm.prewarm(rows, execute=True)
        self.assertEqual([r['status'] for r in result['results']], ['fresh_cache_exists', 'not_cached'])
        compute.assert_called_once_with({'company': {'name': '신규'}})
        self.assertEqual(result['processed'], 2)

    def test_pending_empty_result_is_reported_without_calling_next_company(self):
        rows = warm.companies_from_input([{'name': '보류'}, {'name': '다음'}], 20)
        response = {'items': [], 'search_metadata': {'quality': {'relevance': {'status': 'pending'}}}}
        with patch.object(warm, 'cached_identity_exists', return_value=False), \
             patch('scripts.serve_crawl_dashboard.complete_news_with_analysis', return_value=response) as compute:
            result = warm.prewarm(rows, execute=True)
        self.assertEqual([r['status'] for r in result['results']], ['pending_review'])
        compute.assert_called_once()

    def test_list_and_count_are_bounded(self):
        for value, maximum in (({}, 20), ([{'name': 'a'}] * 2, 1), ([{'accountId': 'x'}], 20), ([], 201)):
            with self.subTest(value=value), self.assertRaises(ValueError):
                warm.companies_from_input(value, maximum)


if __name__ == '__main__':
    unittest.main()
