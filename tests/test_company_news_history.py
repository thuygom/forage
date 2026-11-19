import unittest
from datetime import date
from unittest.mock import patch

from core.company_news_history import approved_articles
from core import news_result_cache
from core.news_quality import TARGET_CONTEXT_POLICY
from core.noteapp_complete import NEWS_RESULT_ANALYSIS_VERSION
from news_value_fixtures import approved_decision


def payload():
    decision = approved_decision(target={'company': {'회사명': '테스트', '사업자번호': '1234567890'}})
    item = {'title': '회사 공동연구 협약', 'article_url': 'https://news.example/story',
            'published_at': '2024-01-01', 'article_text_preview': '공식 협약 내용',
            'accountId': 'PRIVATE', 'raw_payload_json': {'secret': 'PRIVATE'},
            'news_quality': {'value_intents': ['conversation_topic'], 'value_status': 'contextual',
                             'value_selection': decision['value_selection'], 'decision_input': decision['decision_input'],
                             'target_relevance': {'status': 'confirmed', 'policy': TARGET_CONTEXT_POLICY,
                                'target_role': 'target_professional_event', 'confidence': .95}}}
    return {'company_identity': {'회사명': '테스트', '사업자번호': '1234567890', 'accountId': 'PRIVATE'},
            'items': [item], 'count': 1, 'article_cluster': {'status': 'ok'},
            'article_sentiment': {'status': 'ok'},
            'search_metadata': {'quality': {'analysis_version': NEWS_RESULT_ANALYSIS_VERSION,
                                             'value_llm': {'status': 'ok'}}}}


class CompanyNewsHistoryTest(unittest.TestCase):
    def test_approved_company_article_does_not_require_relationship_intents(self):
        data = payload()
        data['items'][0]['news_quality'].pop('value_intents')
        self.assertEqual(len(approved_articles(data, today=date(2026, 10, 29))), 1)

    def test_academic_approval_is_not_archived_as_institution_wide_news(self):
        data = payload()
        data.update(scope='academic_research', person={'이름': '김민준', '부서': '양자연구실'})
        self.assertEqual(approved_articles(data, today=date(2026, 10, 29)), [])

    def test_only_recent_dated_approved_public_company_news_is_archived(self):
        data = payload()
        rows = approved_articles(data, today=date(2026, 10, 29))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][3], date(2024, 1, 1))
        self.assertNotIn('PRIVATE', str(rows))
        for changed in ('2023-12-31', '2026-10-30', '3개월 전', ''):
            data = payload()
            data['items'][0]['published_at'] = changed
            self.assertEqual(approved_articles(data, today=date(2026, 10, 29)), [])
        for updates in ({'status': 'pending'}, {'target_role': 'different_entity'},
                        {'confidence': True}, {'policy': 'old'}):
            data = payload()
            data['items'][0]['news_quality']['target_relevance'].update(updates)
            self.assertEqual(approved_articles(data, today=date(2026, 10, 29)), [])
        data = payload()
        data['search_metadata']['quality']['analysis_version'] = 'old'
        self.assertEqual(approved_articles(data, today=date(2026, 10, 29)), [])
        data = payload()
        data['items'][0]['news_quality']['value_intents'] = [{'invalid': 'intent'}]
        self.assertEqual(len(approved_articles(data, today=date(2026, 10, 29))), 1)

    def test_verified_articles_in_partial_search_are_archived_but_not_cached(self):
        data = payload()
        data['subtasks'] = [{'status': 'completed', 'timed_out_providers': ['serper']}]
        with patch.object(news_result_cache, '_cache_read', return_value=None), \
             patch.object(news_result_cache, '_cache_write') as cache, \
             patch.object(news_result_cache, '_news_database_url', return_value='fixture'), \
             patch.object(news_result_cache, '_postgres_archive') as archive:
            result, hit = news_result_cache.cached_news_result('partial', lambda: data)
        self.assertFalse(hit)
        self.assertEqual(result, data)
        cache.assert_not_called()
        archive.assert_called_once_with('fixture', data)


if __name__ == '__main__':
    unittest.main()
