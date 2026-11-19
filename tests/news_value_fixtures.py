"""Typed producer verdicts for tests of routing and persistence, not semantics."""
from core.news_quality import _decision_evidence, _public_news_target, VALUE_SELECTION_POLICY


def approved_decision(record=None, *, target=None, confidence=.95):
    target = _public_news_target(target or {'company': {'회사명': '테스트'}})
    snapshot, evidence = _decision_evidence(record or {'title': '공동연구 협약'}, [], target)
    return {'confidence': confidence, 'relevance': 'related',
            'target_role': 'target_professional_event', 'evidence': evidence,
            'value_selection': {'policy': VALUE_SELECTION_POLICY, 'status': 'approved',
                'choice': 'show', 'confidence': .95, 'evidence': evidence},
            'decision_input': {'target': target, 'article': snapshot}}


def approved_batch(records, *, target, **_kwargs):
    """Semantic boundary fixture for tests of search/crawl formatting only."""
    return {i: approved_decision(record, target=target) for i, record in enumerate(records)}
