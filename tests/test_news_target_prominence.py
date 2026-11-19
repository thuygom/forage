"""Code-only target prominence: grading rules and limited-slot selection."""
import unittest

from core.news_quality import focus_rank, prominence_selection, target_prominence


class TargetProminenceTest(unittest.TestCase):
    def grade(self, **record):
        return target_prominence(record, ['마음AI', '마음 에이아이'])

    def test_title_mention_is_central_and_spacing_is_ignored(self):
        result = self.grade(title='마음 AI, 신제품 공개', article_text_preview='본문 마음AI 설명')
        self.assertEqual((result['grade'], result['first_mention'], result['mention_count']), ('central', 'title', 2))

    def test_lead_or_frequent_mentions_are_major(self):
        self.assertEqual(self.grade(title='업계 소식', snippet='마음AI가 협약을 맺었다',
                                    article_text_preview='마음AI가 협약을 맺었다. 세부 내용')['grade'], 'major')
        filler = '가' * 400
        body = filler + '마음AI 참여. 마음AI 발표. 마음AI 계획.'
        self.assertEqual(self.grade(title='업계 소식', article_text_preview=body)['grade'], 'major')

    def test_snippet_only_mention_without_body_is_its_own_grade(self):
        result = self.grade(title='업계 소식', snippet='… 마음AI 등 기업이 참여 …')
        self.assertEqual((result['grade'], result['first_mention'], result['body_available']), ('snippet', 'lead', False))

    def test_late_rare_mention_is_passing(self):
        body = '가' * 400 + ' 참여 기업으로 마음AI 등이 있다.'
        result = self.grade(title='지자체 사업 발표', snippet='시가 사업을 발표했다', article_text_preview=body)
        self.assertEqual((result['grade'], result['first_mention'], result['mention_count']), ('passing', 'body', 1))

    def test_missing_name_is_unknown_not_passing(self):
        result = self.grade(title='다른 표기', snippet='', article_text_preview='')
        self.assertEqual((result['grade'], result['body_available']), ('unknown', False))

    def test_alias_inside_full_name_is_not_double_counted(self):
        result = target_prominence({'title': '한국과학기술연구원(KIST) 연구'}, ['한국과학기술연구원', '과학기술연구원'])
        self.assertEqual(result['mention_count'], 1)

    def test_selection_defers_passing_and_keeps_original_order(self):
        grades = {0: 'passing', 1: 'central', 2: 'major', 3: 'unknown', 4: 'central'}
        prominence = {i: {'grade': g} for i, g in grades.items()}
        self.assertEqual(prominence_selection([0, 1, 2, 3, 4], prominence, 4), [1, 2, 3, 4])
        self.assertEqual(prominence_selection([0, 1, 2, 3, 4], prominence, 10), [0, 1, 2, 3, 4])
        self.assertEqual(prominence_selection([0, 1], prominence, 0), [])


    def test_focus_ranks_before_prominence_and_missing_is_neutral(self):
        def focus(choice, status='classified'):
            return {'status': status, 'choice': choice, 'label': choice if status == 'classified' else None}
        prominence = {0: {'grade': 'central'}, 1: {'grade': 'major'}, 2: {'grade': 'central'}, 3: {'grade': 'central'}}
        labels = {0: focus('roundup', 'uncertain'), 1: focus('lead'), 2: focus('partner'), 3: None}
        # lead(1) first, then missing focus(3) as neutral, then partner(2); low-confidence roundup(0) is deferred.
        self.assertEqual(prominence_selection([0, 1, 2, 3], prominence, 3, labels), [1, 2, 3])
        self.assertEqual(prominence_selection([0, 1, 2, 3], prominence, 4, labels), [0, 1, 2, 3])
        self.assertEqual(focus_rank(None), 1)
        self.assertEqual(focus_rank({'status': 'uncertain', 'choice': 'partner', 'label': None}), 2)

if __name__ == '__main__':
    unittest.main()
