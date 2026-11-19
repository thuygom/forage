"""Overflow-only strict selection, same-event ranking and coverage-ordered review."""
import unittest
from unittest.mock import patch

from core import noteapp_complete as news
from core.article_cluster import select_cluster_diverse_items
from core.news_quality import names_target_in_title, overflow_threshold, prominence_selection


def focus(choice):
    return {'status': 'classified', 'choice': choice, 'label': choice}


class OverflowSelectionTest(unittest.TestCase):
    def setUp(self):
        self.prom = {0: {'grade': 'central'}, 1: {'grade': 'central'}, 2: {'grade': 'major'},
                     3: {'grade': 'central'}, 4: {'grade': 'central'}}
        self.focus = {0: focus('lead'), 1: focus('lead'), 2: focus('lead'), 3: focus('roundup'), 4: focus('partner')}
        self.groups = {0: 'e1', 1: 'e1', 2: 'e2', 3: 'e3', 4: 'e4'}

    def test_threshold_scales_with_limit(self):
        self.assertEqual((overflow_threshold(5), overflow_threshold(10)), (50, 100))
        self.assertTrue(names_target_in_title({'title': '삼성 전자, 실적 발표'}, ['삼성전자']))

    def test_non_overflow_only_ranks_duplicates_last(self):
        kept = prominence_selection([0, 1, 2, 3, 4], self.prom, 4, self.focus, event_groups=self.groups)
        self.assertEqual(kept, [0, 2, 3, 4])  # duplicate 1 deferred, nothing else removed
        everything = prominence_selection([0, 1, 2, 3, 4], self.prom, 10, self.focus, event_groups=self.groups)
        self.assertEqual(everything, [0, 1, 2, 3, 4])

    def test_overflow_drops_duplicates_roundups_and_untitled(self):
        excluded = {}
        kept = prominence_selection([0, 1, 2, 3, 4], self.prom, 10, self.focus, event_groups=self.groups,
                                    strict=True, excluded=excluded)
        # Untitled lead (2) stays: a short-name headline still counts when the target leads the event.
        self.assertEqual(kept, [0, 2, 4])
        self.assertEqual(excluded, {'duplicate': 1, 'roundup': 1})
        untitled_partner = prominence_selection([0, 1], {0: {'grade': 'central'}, 1: {'grade': 'major'}}, 10,
                                                {0: focus('lead'), 1: focus('partner')}, strict=True, excluded=excluded)
        self.assertEqual(untitled_partner, [0])
        self.assertEqual(excluded['not_central'], 1)

    def test_representative_is_the_best_ranked_member(self):
        focus_map = {0: focus('partner'), 1: focus('lead')}
        kept = prominence_selection([0, 1], {0: {'grade': 'central'}, 1: {'grade': 'central'}}, 10, focus_map,
                                    event_groups={0: 'e', 1: 'e'}, strict=True)
        self.assertEqual(kept, [1])

    def test_unconfirmed_lexical_groups_never_dedupe(self):
        items = [{'title': f'가온테크, {n}개 국가 의료장비 {n * 13}억원 공급 계약', 'published_at': '2026-11-12'} for n in range(3)]
        with patch.object(news, 'cluster_news_items', return_value={
                'items': [{'cluster_id': 'cluster-001'} for _ in items],
                'decision_adjudication': {'status': 'fallback', 'same_event_count': 0}}):
            self.assertEqual(news.approved_event_groups(items, ['가온테크']), {})
        with patch.object(news, 'cluster_news_items', return_value={
                'items': [{'cluster_id': 'cluster-001'}, {'cluster_id': 'cluster-001'}, {'cluster_id': None}],
                'decision_adjudication': {'status': 'applied', 'same_event_count': 1}}):
            self.assertEqual(news.approved_event_groups(items, ['가온테크']),
                             {0: 'cluster-001', 1: 'cluster-001', 2: 'single:2'})

    def test_exhaustive_pairs_merge_only_confirmed_same_events(self):
        items = [{'title': f't{i}'} for i in range(4)]
        with patch.object(news, 'adjudicate_same_story_pairs',
                          return_value=({(0, 2): True, (1, 3): False, (0, 1): False}, {})) as adjudicate:
            groups = news.approved_event_groups(items, ['x'], exhaustive=True)
        self.assertEqual(len(adjudicate.call_args.args[1]), 6)
        self.assertEqual(groups[0], groups[2])
        self.assertEqual(len({groups[0], groups[1], groups[3]}), 3)
        with patch.object(news, 'adjudicate_same_story_pairs', return_value=({}, {})):
            self.assertEqual(news.approved_event_groups(items, ['x'], exhaustive=True), {})

    def test_coverage_order_visits_bigger_events_first(self):
        clustered = {'items': [{'cluster_id': c, 'article_id': f'a{i}'} for i, c in enumerate(['x', 'y', 'y', 'y'])],
                     'clusters': []}
        rows = [{'title': f't{i}'} for i in range(4)]
        with patch('core.article_cluster.cluster_news_items', return_value=clustered):
            first, _ = select_cluster_diverse_items(rows, limit=2)
            biggest, stats = select_cluster_diverse_items(rows, limit=2, group_order='coverage')
        self.assertEqual([r['title'] for r in first], ['t0', 't1'])
        self.assertEqual([r['title'] for r in biggest], ['t1', 't0'])
        self.assertEqual(stats['group_order'], 'coverage')


if __name__ == '__main__':
    unittest.main()
