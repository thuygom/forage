"""Mechanical contract checks; frozen fixtures support a separate live semantic evaluation."""
import unittest
from unittest.mock import patch

from core.news_quality import classify_value_intents_llm, news_mention_contexts


class NewsTargetRelevanceTests(unittest.TestCase):
    def test_related_probability_mass_never_rescues_a_weak_role(self):
        def distribution(**overrides):
            value = {key: 0.0 for key in ('target_professional_event', 'target_new_development',
                     'historical_comparison', 'different_entity', 'incidental_or_different', 'insufficient')}
            return {**value, **overrides}
        answers = {
            'relevance_0': {'type': 'choice', 'choice': 'target_professional_event', 'confidence': .5,
                            'probabilities': distribution(target_professional_event=.58, target_new_development=.31, insufficient=.11)},
            'relevance_1': {'type': 'choice', 'choice': 'different_entity', 'confidence': .91,
                            'probabilities': distribution(target_professional_event=.45, target_new_development=.4, different_entity=.15)},
            'relevance_2': {'type': 'choice', 'choice': 'target_professional_event', 'confidence': .5,
                            'probabilities': distribution(target_professional_event=.5, target_new_development=.5, insufficient=True)},
            'relevance_3': {'type': 'choice', 'choice': 'target_professional_event', 'confidence': .3,
                            'probabilities': distribution(target_professional_event=.6, target_new_development=.35, insufficient=.05)},
        }
        for i in range(4):
            answers[f'value_{i}'] = {'type': 'choice', 'choice': 'show', 'confidence': .95}
            answers[f'intent_{i}'] = {'type': 'choice', 'choice': 'check_in', 'confidence': .9,
                                     'probabilities': {'congratulate': .01, 'check_in': .9, 'conversation_topic': .01,
                                                       'none': .04, 'insufficient': .04}}
        with patch('core.decision_client.OpenAIDecisionClient') as client:
            client.return_value.ask.return_value = answers
            result = classify_value_intents_llm([{'title': '기업의 공시'}] * 4,
                                                target={'company': {'회사명': '기업'}}, identity_terms=['기업'])
        self.assertEqual([result[i]['value_selection']['status'] for i in range(4)], ['insufficient', 'rejected', 'insufficient', 'insufficient'])
        self.assertAlmostEqual(result[0]['confidence'], .5)
        self.assertEqual(result[0]['role_confidence'], .5)

    def test_legacy_ownership_predicate_cannot_rescue_a_weak_role(self):
        answers = {
            'relevance_0': {'type': 'choice', 'choice': 'target_professional_event', 'confidence': .63},
            'relevance_1': {'type': 'choice', 'choice': 'different_entity', 'confidence': .95},
            'relevance_2': {'type': 'choice', 'choice': 'target_professional_event', 'confidence': .63},
            'owned_event_0': {'type': 'noul', 'noul': .92},
            'owned_event_1': {'type': 'noul', 'noul': .99},
            'owned_event_2': {'type': 'noul', 'noul': True},
        }
        for i in range(3):
            answers[f'value_{i}'] = {'type': 'choice', 'choice': 'show', 'confidence': .95}
            answers[f'intent_{i}'] = {'type': 'choice', 'choice': 'check_in', 'confidence': .9,
                                     'probabilities': {'congratulate': .01, 'check_in': .9, 'conversation_topic': .01,
                                                       'none': .04, 'insufficient': .04}}
        with patch('core.decision_client.OpenAIDecisionClient') as client:
            client.return_value.ask.return_value = answers
            result = classify_value_intents_llm([{'title': '기업의 소식'}] * 3,
                                                target={'company': {'회사명': '기업'}}, identity_terms=['기업'])
        self.assertEqual([result[i]['value_selection']['status'] for i in range(3)], ['insufficient', 'rejected', 'insufficient'])
        self.assertNotIn('owned_event_0', client.return_value.ask.call_args.args[1])
        self.assertEqual(len(client.return_value.ask.call_args.args[1]), 15)

    def test_low_confidence_target_role_is_not_rescued_by_incidental_alumnus(self):
        answers = {
            'relevance_0': {'type': 'choice', 'choice': 'target_professional_event', 'confidence': .76,
                            'probabilities': {'target_professional_event': .8, 'target_new_development': .07,
                                'historical_comparison': .03, 'different_entity': .01,
                                'incidental_or_different': .03, 'insufficient': .06}},
            'owned_event_0': {'type': 'noul', 'noul': 1.0},
            'value_0': {'type': 'choice', 'choice': 'show', 'confidence': .95},
            'intent_0': {'type': 'choice', 'choice': 'congratulate', 'confidence': .45,
                         'probabilities': {'congratulate': .56, 'check_in': .02, 'conversation_topic': .09,
                                           'none': .32, 'insufficient': .01}},
        }
        with patch('core.decision_client.OpenAIDecisionClient') as client:
            client.return_value.ask.return_value = answers
            result = classify_value_intents_llm([{'title': '졸업생 개인 수상'}],
                target={'company': {'회사명': '대학교'}}, identity_terms=['대학교'])
        self.assertEqual(result[0]['value_selection']['status'], 'insufficient')
        self.assertAlmostEqual(result[0]['confidence'], .76)

    def test_matching_sentence_keeps_adjacent_sentences_and_ignores_distant_text(self):
        text = '먼 내용입니다. 앞 문장입니다. 대륭은 새 사업을 시작했다. 뒤 문장입니다. 다른 이야기입니다.'
        self.assertEqual(news_mention_contexts(text, ['대륭']),
                         ['앞 문장입니다. 대륭은 새 사업을 시작했다. 뒤 문장입니다.'])
        self.assertEqual(news_mention_contexts(text, ['없는기업']), [])

    def test_late_body_mention_is_retained_without_whole_article_tokens(self):
        text = ('관계없는 문장입니다. ' * 400) + '그 기업은 개발사다. 대륭이 시설 운영을 맡았다. 매출 확대가 기대된다.'
        windows = news_mention_contexts(text, ['대륭'])
        self.assertIn('대륭이 시설 운영을 맡았다.', windows[0])
        self.assertIn('그 기업은 개발사다.', windows[0])
        self.assertLessEqual(sum(map(len, windows)), 1800)

    def test_long_sentence_keeps_target_after_a_large_prefix(self):
        context = news_mention_contexts('긴 설명 ' * 300 + '대륭이 직접 개발했다.', ['대륭'])
        self.assertIn('대륭이 직접 개발했다.', context[0])

    def test_unknown_tied_malformed_answers_never_become_accepted_news(self):
        replies = {
            'relevance_0': {'type': 'choice', 'choice': 'target_professional_event', 'confidence': 0.5},
            'relevance_1': {'type': 'invalid'},
            'relevance_2': {'type': 'choice', 'choice': 'target_professional_event', 'confidence': float('nan')},
            'relevance_3': {'type': 'choice', 'choice': 'incidental_or_different', 'confidence': 0.99},
            'value_0': {'type': 'choice', 'choice': 'show', 'confidence': .95},
            'value_3': {'type': 'choice', 'choice': 'show', 'confidence': .95},
        }
        with patch('core.decision_client.OpenAIDecisionClient') as client:
            client.return_value.ask.return_value = replies
            result = classify_value_intents_llm([{'title': '대륭 기사'}] * 5,
                                               target={'company': {'회사명': '대륭'}}, identity_terms=['대륭'])
        self.assertEqual(result[0]['value_selection']['status'], 'insufficient')
        self.assertNotIn(1, result)
        self.assertNotIn(2, result)
        self.assertNotIn(4, result)
        self.assertEqual(result[3]['value_selection']['status'], 'rejected')
        client.return_value.ask.assert_called_once()

    def test_enriched_body_reaches_single_decision_batch_with_company_context(self):
        body = '개발사는 사업을 확대한다. 대륭이 이 건물을 직접 개발했다. 올해 임대 사업을 시작한다.'
        with patch('core.decision_client.OpenAIDecisionClient') as client:
            client.return_value.ask.return_value = {}
            classify_value_intents_llm([{'title': '가산 새 건물 준공', 'article_text_preview': body}],
                                      target={'company': {'회사명': '대륭', '업종': '부동산개발'}}, identity_terms=['대륭'])
        state, questions = client.return_value.ask.call_args.args
        self.assertEqual(state['target']['company']['업종'], '부동산개발')
        self.assertIn('대륭이 이 건물을 직접 개발했다.', state['articles']['article_0']['mention_contexts'][0])
        self.assertEqual(len(questions), 5, 'Role, value, section, focus and sentiment reuse one API call')
        self.assertIn('incidental_or_different', questions['relevance_0']['criteria'])

    def test_snippet_mention_context_and_explicit_roles_reach_the_gate(self):
        with patch('core.decision_client.OpenAIDecisionClient') as client:
            client.return_value.ask.return_value = {
                'relevance_0': {'type':'choice','choice':'target_professional_event','confidence':0.9},
                'intent_0': {'type':'choice','choice':'conversation_topic','confidence':0.9},
                'value_0': {'type':'choice','choice':'show','confidence':0.95},
                'relevance_1': {'type':'choice','choice':'incidental_or_different','confidence':0.9},
                'value_1': {'type':'choice','choice':'show','confidence':0.95},
            }
            result=classify_value_intents_llm([
                {'title':'연구 발표','snippet':'연구가 공개됐다. 서울대학교 소속 교수가 실험했다. 성과가 기대된다.'},
                {'title':'축제 개최','snippet':'대륭 건물 앞 광장에서 축제를 열었다.'}],
                target={'company':{'회사명':'서울대학교'}},identity_terms=['서울대학교'])
        self.assertEqual(result[0]['target_role'],'target_professional_event')
        self.assertEqual(result[0]['value_selection']['status'],'approved')
        self.assertEqual(result[1]['value_selection']['status'],'rejected')
        state,_=client.return_value.ask.call_args.args
        self.assertIn('서울대학교 소속 교수가 실험했다.',state['articles']['article_0']['mention_contexts'][0])

    def test_news_does_not_call_jev_for_any_openai_verdict_or_missing_answer(self):
        from core.decision_client import OpenAIDecisionClient, JevClient

        cases = [
            ({'type': 'choice', 'choice': 'target_professional_event', 'confidence': 0.99}, 'approved'),
            ({'type': 'choice', 'choice': 'incidental_or_different', 'confidence': 0.99}, 'rejected'),
            ({'type': 'choice', 'choice': 'different_entity', 'confidence': 0.99}, 'rejected'),
            ({'type': 'choice', 'choice': 'insufficient', 'confidence': 0.99}, 'insufficient'),
            ({'type': 'choice', 'choice': 'target_professional_event', 'confidence': 0.45}, 'insufficient'),
            ({'type': 'choice', 'choice': 'target_professional_event', 'confidence': 0.79}, 'insufficient'),
            ({'type': 'choice', 'choice': 'target_professional_event', 'confidence': 0.8}, 'approved'),
            ({'type': 'refusal'}, None),
            ({'type': 'invalid'}, None),
            ({}, None),
        ]
        for relevance, expected_status in cases:
            with self.subTest(relevance=relevance), patch.object(
                OpenAIDecisionClient, 'ask', return_value={
                    'relevance_0': relevance,
                    'intent_0': {'type': 'choice', 'choice': 'conversation_topic', 'confidence': 0.9},
                    'value_0': {'type': 'choice', 'choice': 'show', 'confidence': .95},
                },
            ) as openai, patch.object(JevClient, 'ask') as jev:
                result = classify_value_intents_llm(
                    [{'title': '대륭 사업 소식'}], target={'company': {'회사명': '대륭'}}, identity_terms=['대륭'],
                )
            self.assertEqual(result.get(0, {}).get('value_selection', {}).get('status'), expected_status)
            openai.assert_called_once()
            jev.assert_not_called()

    def test_historical_comparison_rejects_but_original_and_new_followup_remain_eligible(self):
        # This verifies the typed contract, not the model's semantic accuracy.
        roles = ['historical_comparison', 'target_professional_event', 'target_new_development']
        replies = {}
        for index, role in enumerate(roles):
            replies[f'relevance_{index}'] = {'type': 'choice', 'choice': role, 'confidence': .95}
            replies[f'intent_{index}'] = {'type': 'choice', 'choice': 'check_in', 'confidence': .9}
            replies[f'value_{index}'] = {'type': 'choice', 'choice': 'show', 'confidence': .95}
        with patch('core.decision_client.OpenAIDecisionClient') as client:
            client.return_value.ask.return_value = replies
            verdicts = classify_value_intents_llm([
                {'title': '다른 회사 유출 사고', 'snippet': '과거 미소테크 제재 사례와 비교했다.'},
                {'title': '미소테크 유출 제재', 'snippet': '당국이 미소테크에 과징금을 부과했다.'},
                {'title': '과거 사건 행정심판', 'snippet': '미소테크의 과거 제재에 대해 새 결정이 내려졌다.'},
            ], target={'company': {'회사명': '미소테크'}}, identity_terms=['미소테크'])
        self.assertEqual([verdicts[i]['value_selection']['status'] for i in range(3)], ['rejected', 'approved', 'approved'])
        client.return_value.ask.assert_called_once()
        self.assertEqual(len(client.return_value.ask.call_args.args[1]), 15)

    def test_legacy_malformed_intent_cannot_change_valid_business_approval(self):
        invalid = [None, [], 'yes', {'type': 'choice', 'choice': []},
                   {'type': 'choice', 'choice': 'congratulate'},
                   *({'type': 'choice', 'choice': 'congratulate', 'confidence': value}
                     for value in [True, '0.9', float('nan'), float('inf'), -1, 1.01])]
        for answer in invalid:
            with self.subTest(answer=answer), patch('core.decision_client.OpenAIDecisionClient') as client:
                client.return_value.ask.return_value = {
                    'relevance_0': {'type': 'choice', 'choice': 'target_professional_event', 'confidence': .99},
                    'intent_0': answer,
                    'value_0': {'type': 'choice', 'choice': 'show', 'confidence': .95},
                }
                diagnostics = {}
                value = classify_value_intents_llm([{'title': '테스트 기업 기사'}],
                    target={'company': {'회사명': '테스트'}}, identity_terms=['테스트'], diagnostics=diagnostics)
                self.assertEqual(value[0]['value_selection']['status'], 'approved')
                self.assertNotIn('intent', value[0])
                self.assertEqual(diagnostics['status'], 'ok')

    def test_evidence_is_bounded_indexed_and_not_claimed_as_model_selected_citation(self):
        records = [{'title': '회사 공시', 'article_text_preview': '본문에만 회사명이 있다.',
                    'published_at': '2026-10-29', 'event_at': '2026-05-01',
                    'target_mention_contexts': ['회사명 ' * 2000, {'injected': 'object'}, 'extra']}]
        with patch('core.decision_client.OpenAIDecisionClient') as client:
            client.return_value.ask.return_value = {
                'relevance_0': {'type': 'choice', 'choice': 'target_new_development', 'confidence': .99},
                'intent_0': {'type': 'choice', 'choice': 'check_in', 'confidence': .8},
                'value_0': {'type': 'choice', 'choice': 'show', 'confidence': .95},
            }
            client.return_value.last_usage = {'input_tokens': 100, 'output_tokens': 20}
            diagnostics = {}
            value = classify_value_intents_llm(records,
                target={'company': {'회사명': '회사명'}, 'reference_time': '2026-10-29T01:00:00Z'},
                identity_terms=['회사명'], diagnostics=diagnostics)
        evidence = client.return_value.ask.call_args.args[0]['articles']['article_0']
        self.assertEqual(sum(map(len, evidence['mention_contexts'])), 1800)
        self.assertEqual(evidence['dates']['published_at'], '2026-10-29')
        self.assertEqual(evidence['dates']['event_at'], '2026-05-01')
        self.assertEqual(value[0]['evidence']['scope'], 'supplied_context_not_model_citation')
        self.assertIn('mention_contexts[0]', value[0]['evidence']['source_ids'])
        self.assertEqual(len(value[0]['evidence']['sha256']), 64)
        self.assertTrue(value[0]['evidence']['body_available'])
        self.assertEqual(diagnostics['usage']['input_tokens'], 100)
        self.assertEqual(diagnostics['status'], 'ok')

    def test_failure_diagnostics_preserve_usage_without_raw_exception(self):
        with patch('core.decision_client.OpenAIDecisionClient') as client:
            client.return_value.last_usage = {'input_tokens': 50}
            client.return_value.ask.side_effect = RuntimeError('private credentials in upstream error')
            diagnostics = {}
            result = classify_value_intents_llm([{'title': '회사 기사'}],
                target={'company': {'회사명': '회사'}}, identity_terms=['회사'], diagnostics=diagnostics)
        self.assertIsNone(result)
        self.assertEqual(diagnostics['status'], 'failed')
        self.assertEqual(diagnostics['usage'], {'input_tokens': 50})
        self.assertNotIn('private', str(diagnostics))

    def test_dates_without_article_evidence_do_not_establish_a_target_event(self):
        with patch('core.decision_client.OpenAIDecisionClient') as client:
            client.return_value.ask.return_value = {
                'relevance_0': {'type': 'choice', 'choice': 'target_professional_event', 'confidence': .99},
                'value_0': {'type': 'choice', 'choice': 'show', 'confidence': .99},
            }
            result = classify_value_intents_llm([{'published_at': '2026-10-29'}],
                target={'company': {'회사명': '회사'}}, identity_terms=['회사'])
        self.assertEqual(result[0]['value_selection']['status'], 'insufficient')
        self.assertEqual(result[0]['evidence']['source_ids'], [])

    def test_ambiguous_article_pair_retains_local_baseline_without_jev_call(self):
        from core import article_event_decision
        from core.decision_client import OpenAIDecisionClient, JevClient

        with patch.dict('os.environ', {'DECISION_MODEL': 'gpt-6-luna', 'OPENAI_API_KEY': 'fixture-key'}), patch.object(
            article_event_decision, '_enabled', return_value=True,
        ), patch.object(article_event_decision, '_FAILED_UNTIL', 0), patch.object(
            OpenAIDecisionClient, 'ask', return_value={'q0': {'type': 'noul', 'noul': 0.5}},
        ) as openai, patch.object(JevClient, 'ask') as jev:
            result, metadata = article_event_decision.adjudicate_same_event_pairs(
                [{'title': '첫 번째 회사 소식'}, {'title': '두 번째 회사 소식'}], [(0, 1)],
            )
        self.assertEqual(result, {})
        self.assertEqual(metadata['fallback_reason'], 'low_confidence_or_incomplete_answers')
        self.assertEqual(metadata['provider'], 'openai')
        openai.assert_called_once()
        jev.assert_not_called()


if __name__ == '__main__':
    unittest.main()
