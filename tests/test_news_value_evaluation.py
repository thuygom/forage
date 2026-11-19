import importlib
import unittest
from unittest.mock import patch

from news_value_fixtures import approved_decision


class NewsValueEvaluationTest(unittest.TestCase):
    def module(self):
        self.assertIsNotNone(importlib.util.find_spec('scripts.evaluate_news_value'),
                             'bounded offline evaluation tool is required')
        return importlib.import_module('scripts.evaluate_news_value')

    def fixtures(self):
        return [{'id': 'one', 'target': {'company': {'회사명': '회사'}},
                 'identity_terms': ['회사'], 'record': {'title': '회사 공동연구 협약'},
                 'split': 'development', 'provenance': 'synthetic regression'}]

    def test_dry_run_has_no_model_calls(self):
        module = self.module()
        with patch.object(module, 'classify_value_intents_llm') as classify:
            result = module.evaluate(self.fixtures(), execute=False, max_articles=20, max_calls=1)
        classify.assert_not_called()
        self.assertEqual((result['mode'], result['article_count'], result['classification_attempts']), ('dry_run', 1, 0))

    def test_preflight_rejects_excess_calls_before_execution(self):
        module = self.module()
        rows = self.fixtures()
        rows.append({**rows[0], 'id': 'two', 'target': {'company': {'회사명': '다른회사'}}})
        with patch.object(module, 'classify_value_intents_llm') as classify, self.assertRaises(ValueError):
            module.evaluate(rows, execute=True, max_articles=20, max_calls=1)
        classify.assert_not_called()

    def test_missing_usage_is_not_reported_as_zero_cost(self):
        module = self.module()
        with patch.object(module, 'classify_value_intents_llm', return_value={0: approved_decision()}):
            result = module.evaluate(self.fixtures(), execute=True, max_articles=20, max_calls=1)
        self.assertEqual(result['counts']['approved'], 1)
        self.assertEqual(result['classification_attempts'], 1)
        self.assertEqual(result['usage_missing_calls'], 1)
        self.assertIsNone(result['cost_krw'])

    def test_status_counts_do_not_depend_on_legacy_intent(self):
        module = self.module()
        rows = [dict(self.fixtures()[0], id=str(i)) for i in range(4)]
        approved = approved_decision()
        rejected = approved_decision()
        rejected['value_selection'].update(status='rejected', choice='no_value')
        insufficient = approved_decision()
        insufficient['value_selection'].update(status='insufficient', choice='insufficient')
        with patch.object(module, 'classify_value_intents_llm',
                          return_value={0: approved, 1: rejected, 2: insufficient}):
            result = module.evaluate(rows, execute=True, max_articles=20, max_calls=1)
        self.assertEqual(result['counts'], {'approved': 1, 'rejected': 1, 'insufficient': 1, 'failed': 1})
        self.assertNotIn('expected_intents', result['results'][0])

    def test_academic_evaluation_keeps_contacts_in_separate_public_targets(self):
        module = self.module()
        rows = [dict(self.fixtures()[0], id=str(i), target={
            'company': {'회사명': '미래대학교'},
            'person': {'이름': name, '부서': lab, '이메일': 'PRIVATE'},
            'accountId': 'PRIVATE',
        }) for i, (name, lab) in enumerate((('김연구', '언어지능연구실'), ('이연구', '로봇연구실')))]
        dry_run = module.evaluate(rows, execute=False, max_articles=20, max_calls=2)
        self.assertEqual(dry_run['planned_calls'], 2)
        observed = []
        def classify(records, *, target, **_kwargs):
            observed.append(target)
            return {0: approved_decision(records[0], target=target)}
        with patch.object(module, 'classify_value_intents_llm', side_effect=classify):
            result = module.evaluate(rows, execute=True, max_articles=20, max_calls=2)
        self.assertEqual(result['counts'], {'approved': 2})
        self.assertEqual(observed, [
            {'company': {'회사명': '미래대학교'}, 'scope': 'academic_research',
             'person': {'이름': '김연구', '부서': '언어지능연구실'}},
            {'company': {'회사명': '미래대학교'}, 'scope': 'academic_research',
             'person': {'이름': '이연구', '부서': '로봇연구실'}},
        ])
