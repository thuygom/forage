"""Provider query routing and semantic-refill regressions; no network or DB."""
from datetime import datetime, timedelta, timezone
import os
import unittest
from news_value_fixtures import approved_decision
from unittest.mock import patch

from core import noteapp_complete as news
from core.schema import EvidenceRecord


def article(key, title, *, days=0):
    return EvidenceRecord.build(source='fixture', source_type='search_engine_result',
        title=title, snippet='가온테크 관련 기사 내용', url=f'https://{key}.example/story',
        published_at=(datetime.now(timezone.utc)-timedelta(days=days)).isoformat())


class NewsQueryRoutingTest(unittest.TestCase):
    def test_named_institute_discovery_keeps_own_activity_with_a_contact(self):
        prepared = {'company': {'회사명': '한국전자통신연구원'}, 'person': {'이름': '홍길동', '직책': '연구원'}}
        self.assertEqual(news.news_search_queries(prepared, provider='naver_news'),
                         ['"한국전자통신연구원" "홍길동"', '"한국전자통신연구원"'])
        prepared['person']['부서'] = '지능로봇연구실'
        self.assertEqual(news.news_search_queries(prepared, provider='naver_news'),
                         ['"한국전자통신연구원" "홍길동"', '"한국전자통신연구원" "지능로봇연구실"'])

    def test_academic_queries_keep_contact_or_actual_research_unit_without_university_fallback(self):
        prepared = news.prepare_payload({'company': {'name': '서울대학교'},
            'person': {'name': '김민준', 'department': '양자컴퓨팅연구실', 'email': 'private@example.com'}}, 'news')
        self.assertEqual(news.news_search_queries(prepared, provider='naver_news'),
                         ['"서울대학교" "김민준"', '"서울대학교" "양자컴퓨팅연구실"'])
        self.assertEqual(news.news_search_queries(prepared, now=datetime(2026, 10, 21, tzinfo=timezone.utc)),
                         ['"서울대학교" "김민준" after:2026-04-24',
                          '"서울대학교" "양자컴퓨팅연구실" after:2026-04-24'])
        self.assertIn('김민준', news.news_identity_terms(prepared))
        self.assertIn('양자컴퓨팅연구실', news.news_identity_terms(prepared))

    def test_university_without_contact_or_research_unit_does_not_search_or_cache_empty_as_success(self):
        for person in ({}, {'부서': '기계공학과'}):
            with self.subTest(person=person):
                payload = {'company': {'회사명': '서울대학교'}, 'person': person}
                self.assertEqual(news.news_search_queries(news.prepare_payload(payload, 'news')), [])
                with patch.object(news, 'classify_value_intents_llm') as decisions:
                    result = news._complete_scoped_news(payload, search_client_factory=lambda _: self.fail('no scoped query'))
                self.assertEqual(result['count'], 0)
                self.assertEqual(result['search_metadata']['quality']['relevance']['status'], 'pending')
                decisions.assert_not_called()

    def test_research_institute_itself_is_a_specific_affiliation_and_industry_does_not_change(self):
        self.assertEqual(news.news_search_queries(news.prepare_payload(
            {'company': {'회사명': '한국전자통신연구원'}}, 'news'), provider='naver_news'),
            ['"한국전자통신연구원"'])
        self.assertEqual(news.news_search_queries(news.prepare_payload(
            {'company': {'회사명': 'ETRI', '업종': '공공연구기관'}}, 'news'), provider='naver_news'), ['"ETRI"'])
        prepared = news.prepare_payload({'company': {'회사명': '가온테크', '학교': '서울대학교'},
            'person': {'이름': '김민준', '직책': '연구원', '부서': '소재연구소'}}, 'news')
        self.assertEqual(news.news_search_queries(prepared, provider='naver_news'), ['"가온테크"'])

    def test_known_contact_without_lab_uses_only_the_named_professional_query(self):
        for company in ('서울대학교', '서울대', 'KAIST', '카이스트', '한국과학기술원'):
            with self.subTest(company=company):
                prepared = news.prepare_payload({'company': {'회사명': company},
                    'person': {'이름': '김민준', '부서': '기계공학과'}}, 'news')
                self.assertEqual(news.news_search_queries(prepared, provider='naver_news'),
                                 [f'"{company}" "김민준"'])

    def test_scoped_search_preserves_public_contact_in_actual_decision_and_response(self):
        calls, targets = [], []
        class Client:
            def __init__(self, provider): self.provider = provider
            def search(self, query, **kwargs):
                calls.append(query)
                return [EvidenceRecord.build(source='fixture', source_type='search_engine_result',
                    title='서울대학교 김민준 교수, 양자컴퓨팅연구실의 새 반도체 기술 발표',
                    snippet='양자컴퓨팅연구실 김민준 교수가 산업 적용 가능한 양자 반도체 기술을 개발했다.',
                    url='https://research.example/new', published_at=datetime.now(timezone.utc).isoformat())]
        def classify(records, **kwargs):
            targets.append(kwargs['target'])
            return {i: approved_decision(row, target=kwargs['target']) for i, row in enumerate(records)}
        with patch.dict(os.environ, {'WEB_SEARCH_NEWS_SEARCH_MODE': 'adaptive',
                        'WEB_SEARCH_NEWS_VALUE_LLM_DISABLED': '0', 'WEB_SEARCH_JEV_CLUSTERING': '0'}), \
             patch.object(news, 'classify_value_intents_llm', side_effect=classify), \
             patch.object(news, 'enrich_news_thumbnails'):
            result = news._complete_scoped_news({'company': {'회사명': '서울대학교'}, 'limit': 1,
                'person': {'name': '김민준', 'department': '양자컴퓨팅연구실', 'email': 'private@example.com'},
                'accountId': 'private-account'}, search_client_factory=Client)
        self.assertEqual(result['count'], 1)
        self.assertEqual(targets[0]['scope'], 'academic_research')
        self.assertEqual(targets[0]['person'], {'이름': '김민준', '부서': '양자컴퓨팅연구실'})
        self.assertEqual(result['items'][0]['news_quality']['decision_input']['target'], targets[0])
        self.assertEqual(result['items'][0]['news_quality']['value_intents'], [])
        self.assertEqual(result['items'][0]['news_quality']['value_status'], 'valuable')
        self.assertEqual(result['items'][0]['news_quality']['value_score'], .95)
        self.assertNotIn('private', str(result))
        self.assertTrue(all('김민준' in query or '양자컴퓨팅연구실' in query for query in calls))

    def test_representative_is_conditional_and_never_a_contact_name(self):
        for value in (None, '', '  ', '-', '미상', 'unknown'):
            with self.subTest(value=value):
                prepared=news.prepare_payload({'company':{'회사명':'(주)가온테크','대표자':value},
                                               'person':{'이름':'인맥이름'}},'news')
                for provider in ('naver_news','serper'):
                    expected=['"가온테크" after:2026-04-24'] if provider=='serper' else ['"가온테크"']
                    self.assertEqual(news.news_search_queries(prepared,provider=provider,now=datetime(2026,10,21,tzinfo=timezone.utc)),expected)
        for alias in ('대표명','대표자명','ceoName','ceo_name','representative_name'):
            with self.subTest(alias=alias):
                prepared=news.prepare_payload({'company':{'회사명':'(주)가온테크',alias:'김대표'}},'news')
                self.assertEqual(news.news_search_queries(prepared,provider='naver_news'),['"가온테크" 김대표','"가온테크"'])
                self.assertEqual(news.news_search_queries(prepared,provider='serper',now=datetime(2026,10,21,tzinfo=timezone.utc)),['"가온테크" "김대표" after:2026-04-24','"가온테크" after:2026-04-24'])

    def test_multiword_and_joint_representatives_keep_bounded_queries(self):
        for value in ('Jane Doe', 'Jane Doe / John Smith', ['Jane Doe','John Smith']):
            with self.subTest(value=value):
                prepared=news.prepare_payload({'company':{'회사명':'Acme Co., Ltd.','대표자':value}},'news')
                self.assertEqual(news.news_search_queries(prepared,provider='serper',now=datetime(2026,10,21,tzinfo=timezone.utc)),['"Acme" "Jane Doe" after:2026-04-24','"Acme" after:2026-04-24'])
                self.assertEqual(news.news_search_queries(prepared,provider='naver_news'),['"Acme" Jane Doe','"Acme"'])

    def test_google_window_tracks_time_and_keeps_search_queries_bounded(self):
        prepared=news.prepare_payload({'company':{'회사명':'Acme'*200,'대표자':'Jane '*200}},'news')
        for instant,cutoff in ((datetime(2026,10,21,tzinfo=timezone.utc),'2026-04-24'),
                               (datetime(2024,3,1,tzinfo=timezone.utc),'2023-09-03')):
            with self.subTest(instant=instant):
                for query in news.news_search_queries(prepared,now=instant):
                    self.assertTrue(query.endswith(' after:'+cutoff))
                    self.assertLessEqual(len(query),500)
                    self.assertEqual(query.count('"') % 2,0)
                self.assertTrue(all('after:' not in query for query in
                                    news.news_search_queries(prepared,provider='naver_news',now=instant)))

    def test_explicit_date_query_is_preserved_and_bare_query_gets_google_window(self):
        now=datetime(2026,10,21,tzinfo=timezone.utc)
        self.assertEqual(news.news_search_queries({'query':'"Acme" after:2026-09-01'},now=now),
                         ['"Acme" after:2026-09-01'])
        self.assertEqual(news.news_search_queries({'query':'"Acme" after:2020-01-01'},now=now),
                         ['"Acme" after:2026-04-24'])
        self.assertEqual(news.news_search_queries({'query':'"Acme" before:2026-09-01'},now=now),
                         ['"Acme" before:2026-09-01 after:2026-04-24'])
        self.assertEqual(news.news_search_queries({'query':'Acme product'},now=now),
                         ['Acme product after:2026-04-24'])
        self.assertEqual(news.news_search_queries({'query':'Acme product'},provider='naver_news',now=now),
                         ['Acme product'])

    def run_search(self, routes, accepted_keys, *, ceo='김대표', failure=None, limit=2):
        calls=[]
        classified=[]
        class Client:
            def __init__(self,provider): self.provider=provider
            def search(self,query,**kwargs):
                calls.append((self.provider,query))
                result=routes.get((self.provider,query),[])
                if isinstance(result,Exception): raise result
                return result
        def classify(records,**kwargs):
            classified.extend(record['url'] for record in records)
            if failure=='error': return None
            answers={i:(approved_decision(record, target=kwargs['target'])
                        if record['url'].split('//')[1].split('.')[0] in accepted_keys else
                        {'value_selection': {'status': 'rejected'}})
                     for i,record in enumerate(records)}
            if failure=='partial': answers.pop(max(answers))
            return answers
        with patch.dict(os.environ,{'WEB_SEARCH_NEWS_SEARCH_MODE':'adaptive','WEB_SEARCH_NEWS_VALUE_LLM_DISABLED':'0','WEB_SEARCH_JEV_CLUSTERING':'0'}), \
             patch.object(news,'classify_value_intents_llm',side_effect=classify), \
             patch.object(news,'enrich_news_thumbnails'):
            result=news.complete_news({'company':{'회사명':'가온테크','대표자':ceo},'limit':limit},search_client_factory=Client)
        self.assertEqual(len(calls),len(set(calls)), 'A provider/query must run at most once')
        self.assertEqual(len(classified),len(set(classified)), 'Do not classify the same URL twice')
        self.assertEqual(result['count'],len(result['items']))
        self.assertEqual(result['count'],len(result['raw']['news_search']['records']))
        self.assertEqual(sum(result['search_metadata']['quality'][k] for k in
                             ('valuable_returned','contextual_returned','weak_returned','unavailable_returned')),result['count'])
        return result,calls,classified

    def setUp(self):
        self.bad=[article('wrong1','가온테크 빌딩 앞 지하철 노선 변경'),article('wrong2','가온테크 인근 공원 재정비 계획 발표')]
        self.good=[article('right1','가온테크, 양자암호 장비 세계 최초 개발'),article('right2','가온테크, 북미 병원과 의료기기 공급 계약')]
        self.precise=('naver_news','"가온테크" 김대표')
        self.broad=('naver_news','"가온테크"')
        suffix=' after:'+(datetime.now(timezone.utc)-timedelta(days=180)).date().isoformat()
        self.serper_precise=('serper','"가온테크" "김대표"'+suffix)
        self.serper_broad=('serper','"가온테크"'+suffix)

    def test_confirmed_primary_naver_results_avoid_all_fallbacks(self):
        result,calls,_=self.run_search({self.precise:self.good},{'right1','right2'})
        self.assertEqual(result['count'],2)
        self.assertEqual(calls,[self.precise])
        self.assertEqual(result['search_metadata']['quality']['post_filter_refill']['passes'],[])

    def test_rejected_primary_uses_broad_naver_before_paid_search(self):
        result,calls,_=self.run_search({self.precise:self.bad,self.broad:self.good},{'right1','right2'})
        self.assertEqual(result['count'],2)
        self.assertEqual(calls,[self.precise,self.broad])
        self.assertEqual(result['search_metadata']['quality']['relevance']['rejected_count'],2)

    def test_partial_success_is_preserved_and_serper_checks_only_new_urls(self):
        routes={self.precise:[self.good[0],self.bad[0]],self.broad:self.bad,
                self.serper_precise:[self.good[0],self.good[1]],self.serper_broad:self.bad}
        result,calls,classified=self.run_search(routes,{'right1','right2'})
        self.assertEqual({item['article_url'] for item in result['items']},{row.url for row in self.good})
        self.assertEqual(calls[:2],[self.precise,self.broad])
        self.assertEqual(set(calls[2:]),{self.serper_precise,self.serper_broad})
        self.assertEqual(classified.count(self.good[0].url),1)
        self.assertEqual(result['search_metadata']['quality']['diversity_selection']['selected_count'],2)

    def test_without_ceo_semantic_rejection_still_triggers_serper(self):
        result,calls,_=self.run_search({self.broad:self.bad,self.serper_broad:self.good},{'right1','right2'},ceo='')
        self.assertEqual(result['count'],2)
        self.assertEqual(calls,[self.broad,self.serper_broad])
        self.assertFalse(result['search_metadata']['query_strategy']['representative_available'])

    def test_decisions_failure_or_partial_response_does_not_buy_more_searches(self):
        for failure in ('error','partial'):
            with self.subTest(failure=failure):
                result,calls,_=self.run_search({self.precise:self.good},{'right1','right2'},failure=failure)
                self.assertEqual(calls,[self.precise])
                self.assertEqual(result['search_metadata']['quality']['value_llm']['status'],
                                 'failed' if failure=='error' else 'partial')

    def test_failed_fallback_does_not_erase_a_confirmed_article(self):
        routes={self.precise:[self.good[0],self.bad[0]],self.broad:RuntimeError('offline'),
                self.serper_precise:RuntimeError('offline'),self.serper_broad:RuntimeError('offline')}
        result,calls,_=self.run_search(routes,{'right1'})
        self.assertEqual([item['article_url'] for item in result['items']],[self.good[0].url])
        self.assertEqual(len(calls),4)
        self.assertTrue(any(task.get('error_providers') for task in result['subtasks']))

    def test_many_new_rejected_articles_cannot_displace_confirmed_seed(self):
        good=article('right1','가온테크, 양자암호 장비 세계 최초 개발',days=10)
        many=[article(f'building{i}',f'가온테크, {i+1}개 도시 개발사업 {i*17+1}억원 계약 발표') for i in range(50)]
        result,_,classified=self.run_search({self.precise:[good,self.bad[0]],self.broad:many},{'right1'})
        self.assertEqual([item['article_url'] for item in result['items']],[good.url])
        self.assertEqual(classified.count(good.url),1)

    def test_no_unbounded_search_when_every_candidate_is_unrelated(self):
        routes={self.precise:self.bad,self.broad:self.bad,self.serper_precise:self.bad,self.serper_broad:self.bad}
        result,calls,_=self.run_search(routes,set())
        self.assertEqual(result['count'],0)
        self.assertEqual(len(calls),4)
        self.assertLessEqual(len(result['search_metadata']['quality']['post_filter_refill']['passes']),2)

    def test_reuse_ranked_backlog_before_buying_another_search(self):
        bad=[article(f'bad{i}',f'가온테크, {i+1}개 도시 개발사업 {i*17+1}억원 계약 발표') for i in range(20)]
        good=[article(f'good{i}',f'가온테크, {i+51}개 국가 의료장비 {i*13+2}억원 공급 계약') for i in range(10)]
        def ranked_frontier(records, *, limit, **kwargs):
            selected=records[:limit]
            return selected, {'_selected_group_ids':list(range(len(selected)))}
        with patch.object(news,'select_cluster_diverse_items',side_effect=ranked_frontier):
            result,calls,classified=self.run_search({self.precise:[*bad,*good]},
                                                   {f'good{i}' for i in range(10)},limit=10)
        self.assertEqual(result['count'],10)
        self.assertEqual(calls,[self.precise])
        self.assertEqual(len(classified),30)
        self.assertEqual(result['search_metadata']['quality']['post_filter_refill']['passes'][0]['kind'],'review_collected')
        self.assertTrue(all(item['search_ranking']['method']=='rrf' for item in result['items']))

    def test_a_review_budget_does_not_masquerade_as_no_relevant_news(self):
        rows=[article(f'candidate{i}',f'가온테크, {i+1}개 도시 개발사업 {i*17+1}억원 계약 발표') for i in range(66)]
        result,calls,classified=self.run_search({self.precise:rows},set(),limit=10)
        ranking=result['search_metadata']['quality']['rank_fusion']
        self.assertEqual(calls,[self.precise])
        self.assertEqual(result['raw']['news_search']['ranking'], [])
        self.assertEqual(ranking['reviewed_count'],60)
        self.assertEqual(ranking['unreviewed_eligible_count'],6)
        self.assertEqual(result['search_metadata']['quality']['value_llm']['status'],'budget_exhausted')
        self.assertEqual(result['count'],0)


if __name__=='__main__': unittest.main()
