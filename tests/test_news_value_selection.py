"""Producer selection contracts; mocked choices do not measure semantic accuracy."""
import hashlib
import json
import unittest
from datetime import date
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from core.news_quality import (apply_llm_value_intents, approved_news_decision,
                               assess_news_quality, classify_value_intents_llm)


def choice(label, confidence=.95):
    return {'type': 'choice', 'choice': label, 'confidence': confidence}


class NewsValueSelectionTest(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        patcher = patch.dict('os.environ', {'WEB_SEARCH_NEWS_QA_DIR': self.directory.name})
        patcher.start()
        self.addCleanup(patcher.stop)

    def classify(self, *, role=None, value=None, intent=None, record=None, target=None, extra=None):
        answers = {'relevance_0': choice('target_professional_event') if role is None else role,
                   'value_0': choice('show') if value is None else value,
                   **(extra or {}),
                   # Historical rescue must have no authority under the new policy.
                   'owned_event_0': {'type': 'noul', 'noul': .99}}
        if intent is not None:
            answers['intent_0'] = intent  # Unrequested legacy data has no authority.
        self.diagnostics = {}
        with patch('core.decision_client.OpenAIDecisionClient') as client:
            client.return_value.ask.return_value = answers
            result = classify_value_intents_llm(
                [record or {'title': '산학 공동연구', 'snippet': '기업 연구진이 공동 기술을 개발했다.'}],
                target=target or {'company': {'회사명': '기업', '업종': '제조', '홈페이지': 'https://company.example'},
                                  'reference_time': '2026-11-06'},
                identity_terms=['기업'], diagnostics=self.diagnostics,
            )
            self.state, self.questions = client.return_value.ask.call_args.args
            self.assertEqual(client.return_value.ask.call_count, 1)
        return result

    def test_high_value_never_rescues_weak_target_role(self):
        role = choice('target_professional_event', .62)
        role['probabilities'] = {'target_professional_event': .62, 'target_new_development': .24,
            'historical_comparison': .01, 'different_entity': .01, 'incidental_or_different': .02,
            'insufficient': .1}
        result = self.classify(role=role)[0]
        self.assertEqual(result['value_selection']['status'], 'insufficient')
        self.assertEqual(result['confidence'], .62)

    def test_confirmed_no_value_is_rejected_without_rescuing_weak_target(self):
        for role in ('different_entity', 'incidental_or_different', 'historical_comparison', 'insufficient'):
            with self.subTest(role=role):
                result = self.classify(role=choice(role, .4), value=choice('no_value', .95))[0]
                self.assertEqual(result['relevance'], 'insufficient')
                self.assertEqual(result['confidence'], .4)
                self.assertEqual(result['value_selection']['status'], 'rejected')
                self.assertFalse(approved_news_decision(result))
        pending = self.classify(role=choice('different_entity', .4), value=choice('no_value', .79))[0]
        self.assertEqual(pending['value_selection']['status'], 'insufficient')
        empty = self.classify(role=choice('different_entity', .4), value=choice('no_value', .95),
                              record={'title': ''})[0]
        self.assertEqual(empty['value_selection']['status'], 'insufficient')

    def test_qualitative_value_uses_two_questions_and_preserves_actual_input(self):
        results = self.classify()
        self.assertIn(0, results, 'two valid judgments must yield a decision without intent')
        result = results[0]
        self.assertTrue(approved_news_decision(result))
        self.assertEqual(set(self.questions), {'relevance_0', 'value_0', 'section_0', 'focus_0', 'sentiment_0'})
        self.assertFalse({'intent', 'intent_confidence', 'value_probability'} & set(result))
        self.assertEqual(result.get('value_selection', {}).get('status'), 'approved')
        self.assertEqual(result['value_selection']['policy'], 'business_value/v2')
        self.assertIsInstance(self.state['articles'], dict, 'batch questions need explicit article keys, not positional counting')
        self.assertEqual(result['decision_input']['article'], self.state['articles']['article_0'])
        expected = hashlib.sha256(json.dumps(self.state['articles']['article_0'], ensure_ascii=False,
                                             sort_keys=True).encode()).hexdigest()
        self.assertEqual(result['value_selection']['evidence']['sha256'], expected)
        self.assertNotIn('reason', result)

    def test_section_and_sentiment_ride_the_same_batch(self):
        sentiment = {**choice('positive', .85), 'probabilities': {'negative': .05, 'neutral': .1, 'positive': .85}}
        result = self.classify(extra={'section_0': choice('tech', .9), 'sentiment_0': sentiment})[0]
        self.assertEqual(result['topic_section'], {'policy': 'topic_section/v1', 'provider': 'openai_decisions',
                                                   'status': 'classified', 'label': 'tech', 'choice': 'tech',
                                                   'confidence': .9})
        article = result['article_sentiment']
        self.assertEqual((article['status'], article['label'], article['target'], article['score'], article['intensity'],
                          article['confidence_margin'], article['method']),
                         ('ok', 'positive', '기업', .8, 4, .75, 'openai_decisions_target_sentiment/v1'))
        self.assertEqual(set(self.questions['section_0']['criteria']),
                         {'economy', 'tech', 'society', 'politics', 'culture', 'world', 'entertainment', 'sports'})
        self.assertEqual(set(self.questions['sentiment_0']['criteria']), {'positive', 'negative', 'neutral'})
        # Definitions travel once in state, not once per article question.
        self.assertTrue(all(v is None for v in self.questions['section_0']['criteria'].values()))
        self.assertEqual(set(self.state['label_guide']), {'section', 'sentiment', 'focus'})

    def test_low_confidence_labels_are_uncertain(self):
        result = self.classify(extra={'section_0': choice('economy', .5), 'sentiment_0': choice('negative', .6)})[0]
        self.assertEqual((result['topic_section']['status'], result['topic_section']['label'],
                          result['topic_section']['choice']), ('uncertain', None, 'economy'))
        article = result['article_sentiment']
        self.assertEqual((article['status'], article['label'], article['model_label'], article['intensity'],
                          article['probabilities']), ('uncertain', None, 'negative', None, None))
        self.assertIn('reason', article)

    def test_focus_label_is_parsed_and_never_changes_approval(self):
        result = self.classify(extra={'focus_0': choice('roundup', .9)})[0]
        self.assertTrue(approved_news_decision(result))
        self.assertEqual(result['target_focus'], {'policy': 'target_focus/v1', 'provider': 'openai_decisions',
                                                  'status': 'classified', 'label': 'roundup', 'choice': 'roundup',
                                                  'confidence': .9})
        self.assertEqual(set(self.questions['focus_0']['criteria']), {'lead', 'co_lead', 'partner', 'roundup'})
        low = self.classify(extra={'focus_0': choice('partner', .5)})[0]
        self.assertEqual((low['target_focus']['status'], low['target_focus']['label']), ('uncertain', None))

    def test_missing_or_invalid_labels_never_change_approval(self):
        for extra in ({}, {'section_0': choice('weather'), 'sentiment_0': {'type': 'choice', 'choice': 'positive'}}):
            with self.subTest(extra=extra):
                result = self.classify(extra=extra)[0]
                self.assertTrue(approved_news_decision(result))
                self.assertNotIn('topic_section', result)
                self.assertNotIn('article_sentiment', result)
        rejected = self.classify(value=choice('no_value'), extra={'sentiment_0': choice('positive')})[0]
        self.assertEqual(rejected['value_selection']['status'], 'rejected')

    def test_clear_no_value_and_insufficient_are_distinct(self):
        for label, probability, status in (
            ('show', .95, 'approved'),
            ('no_value', .95, 'rejected'),
            ('no_value', .6, 'insufficient'),
            ('insufficient', .95, 'insufficient'),
            ('show', .79, 'insufficient'),
        ):
            with self.subTest(label=label, probability=probability):
                result = self.classify(value=choice(label, probability))[0]
                self.assertEqual(result.get('value_selection', {}).get('status'), status)
                self.assertEqual(approved_news_decision(result), status == 'approved')

    def test_missing_and_invalid_value_are_incomplete_not_no_value(self):
        for answer in ({}, [], choice('unknown'), *[choice('show', x) for x in
                       (True, '0.9', float('nan'), float('inf'), -1, 1.01)]):
            with self.subTest(answer=answer):
                self.assertEqual(self.classify(value=answer), {})
                self.assertEqual(self.diagnostics['status'], 'partial')

    def test_different_entity_is_rejected_even_with_high_value(self):
        result = self.classify(role=choice('different_entity'))[0]
        self.assertEqual(result.get('value_selection', {}).get('status'), 'rejected')

    def test_legacy_intent_cannot_block_or_invent_approval(self):
        for intent in (choice('none'), choice('insufficient'), [], {'confidence': True}):
            with self.subTest(intent=intent):
                result = self.classify(intent=intent)[0]
                self.assertTrue(approved_news_decision(result))
                result['intent'] = intent
                self.assertTrue(approved_news_decision(result))
                quality = apply_llm_value_intents(assess_news_quality({'title': '신기술 개발'}), result)
                self.assertEqual(quality['value_intents'], [])
                self.assertEqual(quality['value_status'], 'valuable')
                self.assertEqual(quality['value_score'], .95)
                self.assertNotIn('value_llm_reason', quality)

    def test_overlay_requires_approved_value_and_keeps_relevance_score(self):
        result = self.classify(role=choice('target_professional_event', .82))[0]
        quality = apply_llm_value_intents(assess_news_quality({'title': '신기술 개발'}), result)
        self.assertEqual(quality['value_score'], .82)
        for value in ('no_value', 'insufficient'):
            result = self.classify(value=choice(value))[0]
            quality = apply_llm_value_intents(assess_news_quality({'title': '신기술 개발'}), result)
            self.assertEqual(quality['value_status'], 'unavailable')
            self.assertEqual(quality['value_intents'], [])

    def test_invalid_value_is_failed_qa_even_with_an_excluding_role(self):
        self.assertEqual(self.classify(role=choice('different_entity'), value={}), {})
        self.assertEqual(self.diagnostics['status'], 'partial')
        saved = json.loads(next(Path(self.directory.name).glob('*.json')).read_text())
        self.assertEqual(saved['candidates'][0]['status'], 'failed')

    def test_scoped_academic_target_is_sanitized_and_validated(self):
        result = self.classify(target={
            'company': {'회사명': '미래대학교', '업종': '대학교', '학교': 'PRIVATE'},
            'person': {'이름': '김연구', '영문명': 'Research Kim', '직책': '교수',
                       '부서': '컴퓨터공학과 언어지능연구실', '전화번호': 'PRIVATE'},
            'accountId': 'PRIVATE', 'scope': 'forged',
        })[0]
        expected = {'company': {'회사명': '미래대학교', '업종': '대학교'},
                    'scope': 'academic_research',
                    'person': {'이름': '김연구', '영문명': 'Research Kim', '직책': '교수',
                               '부서': '컴퓨터공학과 언어지능연구실'}}
        self.assertEqual(result['decision_input']['target'], expected)
        self.assertTrue(approved_news_decision(result))
        for field, invalid in (('scope', 'company'), ('person', {'전화번호': 'PRIVATE'}),
                               ('person', {'이름': 'x' * 501}), ('person', [])):
            changed = deepcopy(result)
            changed['decision_input']['target'][field] = invalid
            self.assertFalse(approved_news_decision(changed))
        for field in ('scope', 'person'):
            changed = deepcopy(result)
            changed['decision_input']['target'].pop(field)
            self.assertFalse(approved_news_decision(changed))

    def test_industry_cannot_acquire_academic_scope_or_person_from_input_flags(self):
        result = self.classify(target={'company': {'회사명': '제조회사', '업종': '제조업'},
            'scope': 'academic_research', 'person': {'이름': '김연구', '직책': '연구원'}})[0]
        self.assertEqual(result['decision_input']['target'],
                         {'company': {'회사명': '제조회사', '업종': '제조업'}})
        self.assertTrue(approved_news_decision(result))
        result['decision_input']['target']['person'] = {'이름': '김연구'}
        self.assertFalse(approved_news_decision(result))

    def test_withheld_candidates_are_preserved_in_private_qa_files(self):
        result = self.classify(value=choice('insufficient'))
        files = list(Path(self.directory.name).glob('*.json'))
        self.assertEqual(len(files), 1)
        saved = json.loads(files[0].read_text())
        self.assertEqual(saved['candidates'][0]['status'], 'insufficient')
        self.assertEqual(saved['candidates'][0]['decision'], result[0])
        self.assertEqual(saved['candidates'][0]['article'], self.state['articles']['article_0'])
        self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)
        self.assertNotIn(self.directory.name, str(self.diagnostics))
        self.classify(value=choice('no_value'))
        self.assertEqual(len(list(Path(self.directory.name).glob('*.json'))), 2)

    def test_failed_model_is_preserved_without_upstream_error_text(self):
        with patch('core.decision_client.OpenAIDecisionClient') as client:
            client.return_value.ask.side_effect = RuntimeError('SECRET provider detail')
            result = classify_value_intents_llm([{'title': '회사 소식'}],
                target={'company': {'회사명': '회사'}, 'accountId': 'PRIVATE'}, identity_terms=['회사'])
        self.assertIsNone(result)
        files = list(Path(self.directory.name).glob('*.json'))
        self.assertEqual(len(files), 1)
        saved = files[0].read_text()
        self.assertEqual(json.loads(saved)['candidates'][0]['status'], 'failed')
        self.assertNotIn('SECRET', saved)
        self.assertNotIn('PRIVATE', saved)

    def test_history_requires_new_approval_and_preserves_the_input_through_toon(self):
        from core.company_news_history import approved_articles
        from core.news_quality import TARGET_CONTEXT_POLICY
        from core.noteapp_complete import NEWS_RESULT_ANALYSIS_VERSION
        from core.storage import dump_document, load_document

        decision = self.classify()[0]
        quality = {'value_intents': [], 'value_status': 'valuable',
            'target_relevance': {'status': 'confirmed', 'policy': TARGET_CONTEXT_POLICY,
                'target_role': decision['target_role'], 'confidence': decision['confidence'],
                'evidence': decision['evidence']},
            'value_selection': decision['value_selection'], 'decision_input': decision['decision_input']}
        data = {'company_identity': {'회사명': '기업', '업종': '제조', '홈페이지': 'https://company.example'},
            'items': [{'title': '산학 공동연구', 'article_url': 'https://news.example/research',
                       'published_at': '2026-11-01', 'news_quality': quality}],
            'search_metadata': {'quality': {'analysis_version': NEWS_RESULT_ANALYSIS_VERSION}}}
        legacy = deepcopy(data)
        legacy['items'][0]['news_quality'].pop('value_selection')
        self.assertEqual(approved_articles(legacy, today=date(2026, 11, 6)), [])
        rows = approved_articles(data, today=date(2026, 11, 6))
        self.assertEqual(len(rows), 1)
        identity, article = rows[0][1], rows[0][4]
        self.assertEqual(identity.get('업종'), '제조')
        decoded = load_document(dump_document(article))
        self.assertEqual(decoded['news_quality'].get('value_selection'), decision['value_selection'])
        self.assertEqual(decoded['news_quality'].get('decision_input'), decision['decision_input'])
        for status in ('rejected', 'insufficient'):
            invalid = deepcopy(data)
            invalid['items'][0]['news_quality']['value_selection']['status'] = status
            self.assertEqual(approved_articles(invalid, today=date(2026, 11, 6)), [])
        invalid = deepcopy(data)
        invalid['items'][0]['news_quality']['decision_input']['article']['title'] = 'changed input'
        self.assertEqual(approved_articles(invalid, today=date(2026, 11, 6)), [])

    def test_pipeline_does_not_return_an_intent_without_value_approval(self):
        from datetime import datetime, timezone
        from core.noteapp_complete import complete_news
        from core.schema import EvidenceRecord

        class Client:
            timeout = 30

            def search(self, *_args, **_kwargs):
                return [EvidenceRecord.build(source='naver_news', source_type='search_engine_result',
                    title='기업 공동연구 개발 협약', url='https://news.example/unreviewed',
                    published_at=datetime.now(timezone.utc).isoformat())]

        with patch('core.noteapp_complete.news_value_llm_disabled', return_value=False), \
             patch('core.noteapp_complete.classify_value_intents_llm',
                   return_value={0: {'intent': 'conversation_topic', 'confidence': .99}}), \
             patch('core.noteapp_complete.enrich_news_thumbnails'):
            result = complete_news({'company': {'회사명': '기업'}, 'limit': 1},
                                   search_client_factory=lambda _: Client())
        self.assertEqual(result['items'], [])
        self.assertEqual(result['raw']['news_search']['records'], [])
        self.assertEqual(result['raw']['news_search']['ranking'], [])

    def test_unavailable_selection_withholds_and_preserves_inputs(self):
        from core import noteapp_complete as workflow
        from core.schema import EvidenceRecord
        from datetime import datetime, timezone

        class Client:
            timeout = 30

            def search(self, *_args, **_kwargs):
                return [EvidenceRecord.build(source='naver_news', source_type='search_engine_result',
                    title='기업 공동연구 협약', url='https://news.example/unreviewed',
                    published_at=datetime.now(timezone.utc).isoformat())]

        for disabled, budget, expected in ((True, 4, 'disabled'), (False, .1, 'budget_exhausted')):
            with self.subTest(expected=expected), \
                 patch.object(workflow, 'news_value_llm_disabled', return_value=disabled), \
                 patch.object(workflow, 'NEWS_VALUE_LLM_COLLECT_SECONDS', budget), \
                 patch.object(workflow, 'classify_value_intents_llm') as classify, \
                 patch.object(workflow, 'enrich_news_thumbnails'):
                before = set(Path(self.directory.name).glob('*.json'))
                result = workflow.complete_news({'company': {'회사명': '기업'}, 'limit': 1},
                                                search_client_factory=lambda _: Client())
                classify.assert_not_called()
                self.assertEqual(result['items'], [])
                self.assertNotIn('https://news.example/unreviewed', json.dumps(result))
                saved = set(Path(self.directory.name).glob('*.json')) - before
                self.assertEqual(len(saved), 1)
                document = json.loads(saved.pop().read_text())
                self.assertEqual(document['candidates'][0]['status'], 'failed')
                self.assertEqual(document['candidates'][0]['failure_reason'], expected)

    def test_rejected_article_is_absent_from_business_crawl_diagnostics(self):
        from core import noteapp_complete as workflow
        from core.schema import EvidenceRecord
        from datetime import datetime, timezone

        url = 'https://www.hankyung.com/article/withheld'

        class Client:
            timeout = 30

            def search(self, *_args, **_kwargs):
                return [EvidenceRecord.build(source='naver_news', source_type='search_engine_result',
                    title='기업 공동연구 협약', url=url, published_at=datetime.now(timezone.utc).isoformat())]

        with patch.object(workflow, 'news_value_llm_disabled', return_value=False), \
             patch.object(workflow, 'classify_value_intents_llm', return_value={0: {'intent': 'none'}}), \
             patch.object(workflow, 'enrich_news_thumbnails'), \
             patch.object(workflow, 'crawl_business_news_items', return_value={
                 'attempted_count': 1, 'success_count': 1,
                 'attempts': [{'url': url, 'status': 'ok', 'source': '한국경제'}]}):
            result = workflow.complete_news({'company': {'회사명': '기업'}, 'limit': 1,
                                             'crawl_business_news': True},
                                            search_client_factory=lambda _: Client())
        self.assertEqual(result['items'], [])
        self.assertNotIn(url, json.dumps(result))

    def test_malformed_approval_values_fail_closed(self):
        from core.news_quality import approved_news_decision
        from news_value_fixtures import approved_decision

        decision = approved_decision()
        decision['target_role'] = []
        self.assertFalse(approved_news_decision(decision))
        for value in ({'accountId': 'private'}, 'x' * 501):
            decision = approved_decision()
            decision['decision_input']['target']['query'] = value
            self.assertFalse(approved_news_decision(decision))


if __name__ == '__main__':
    unittest.main()
