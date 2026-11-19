"""Public company boundary: caller person fields must not create paid per-person work."""
from datetime import datetime, timezone
import os
import unittest
from unittest.mock import patch

from core import noteapp_complete as news
from core.news_quality import _public_news_target
from core.schema import EvidenceRecord
from news_value_fixtures import approved_decision
from scripts import serve_crawl_dashboard as dashboard


class CompanyNewsDefaultTest(unittest.TestCase):
    def test_public_news_ignores_person_and_activation_flags_for_university(self):
        queries, targets = [], []
        class Search:
            def __init__(self, provider): pass
            def search(self, query, **kwargs):
                queries.append(query)
                return [EvidenceRecord.build(source='fixture', source_type='search_engine_result',
                    title='한빛대학교, 기업과 공동 연구센터 설립',
                    snippet='한빛대학교가 산업 협력 연구센터를 설립하고 공동 연구를 시작했다.',
                    url='https://news.example/center', published_at=datetime.now(timezone.utc).isoformat())]
        def classify(records, **kwargs):
            targets.append(kwargs['target'])
            return {i: approved_decision(row, target=kwargs['target']) for i, row in enumerate(records)}
        with patch.dict(os.environ, {'WEB_SEARCH_NEWS_SEARCH_MODE':'adaptive',
                        'WEB_SEARCH_NEWS_VALUE_LLM_DISABLED':'0', 'WEB_SEARCH_JEV_CLUSTERING':'0'}), \
             patch.object(news, 'classify_value_intents_llm', side_effect=classify), \
             patch.object(news, 'enrich_news_thumbnails'):
            result=news.complete_news({'company':{'회사명':'한빛대학교','대표자':'김총장'},
                'person':{'이름':'PRIVATE교수','부서':'PRIVATE연구실','이메일':'PRIVATE'},
                'reference':{'person':{'이름':'PRIVATE별칭'}}, 'accountId':'PRIVATE',
                'scope':'academic_research','news_target_mode':'person','limit':1},
                search_client_factory=Search)
        self.assertEqual(result['count'],1)
        self.assertTrue(queries)
        self.assertNotIn('PRIVATE',str(queries)+str(targets)+str(result))
        self.assertTrue(all('한빛대학교' in q for q in queries))
        self.assertEqual(targets[0].get('news_target_mode'),'company')
        self.assertNotIn('person',targets[0])
        self.assertEqual(targets[0]['company']['대표자'],'김총장')
        self.assertNotIn('scope',result)

    def test_company_only_query_still_follows_representative_query(self):
        queries=news.news_search_queries({'company':{'회사명':'한빛대학교','대표자':'김총장'},
            'news_target_mode':'company'},provider='naver_news')
        self.assertEqual(queries,['"한빛대학교" 김총장','"한빛대학교"'])

    def test_person_only_request_cannot_launch_company_news_search(self):
        with self.assertRaises(ValueError):
            news.complete_news({'person':{'이름':'PRIVATE'}},
                search_client_factory=lambda _: self.fail('person-only request launched search'))

    def test_same_company_reuses_result_across_contacts_and_ignores_mode_flag(self):
        cache, requests, results = {}, [], []
        def cached(key, compute):
            if key in cache:return cache[key],True
            cache[key]=compute();return cache[key],False
        with              patch.object(dashboard,'cached_news_result',side_effect=cached), \
             patch.object(dashboard,'complete_for_purpose',side_effect=lambda purpose,payload: requests.append(payload) or {'items':[]}), \
             patch.object(dashboard,'evaluate_article_sentiment_batch',return_value=({},{})), \
             patch.object(dashboard,'add_complete_news_clusters'):
            for name,unit in [('PRIVATE1','PRIVATE연구실1'),('PRIVATE2','PRIVATE연구실2')]:
                results.append(dashboard.complete_news_with_analysis({
                    'company':{'회사명':'한빛대학교','대표자':'김총장'},
                    'person':{'이름':name,'부서':unit},'accountId':name,
                    'news_target_mode':'person','scope':'academic_research'}))
        self.assertEqual(len(requests),1)
        self.assertFalse(results[0]['cache']['hit'])
        self.assertTrue(results[1]['cache']['hit'])
        self.assertNotIn('PRIVATE',str(requests)+str(results))
        self.assertNotIn('person',requests[0])

    def test_company_decision_target_never_inherits_contact_scope(self):
        target=_public_news_target({'company':{'회사명':'한빛대학교','대표자':'김총장'},
            'news_target_mode':'company','scope':'academic_research','person':{'이름':'PRIVATE'}})
        self.assertEqual(target,{'company':{'회사명':'한빛대학교','대표자':'김총장'},
                                 'news_target_mode':'company'})

    def test_explicit_url_preserves_crawler_options_but_never_contact(self):
        from core.schema import CrawlResult
        class Crawler:
            def crawl(self, url):
                return CrawlResult.build(url=url, crawler='playwright_stealth', title='회사 소식', text='회사 직접 활동')
        calls = []
        def factory(name):
            calls.append(name)
            if name == 'playwright_stealth':
                raise RuntimeError('fixture fallback')
            return Crawler()
        result = news.complete_for_purpose('news', {
            'url':'https://news.example/event', 'crawler':'playwright_stealth', 'fallback_crawler':'stealth_browser',
            'person':{'이름':'PRIVATE'}, 'news_target_mode':'person'}, crawler_factory=factory)
        self.assertEqual(calls, ['playwright_stealth', 'stealth_browser'])
        self.assertNotIn('PRIVATE', str(result))
