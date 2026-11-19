"""Bounded producer-only evaluation of frozen inputs; no search or database calls."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from collections import Counter
from pathlib import Path
import time

from core.news_quality import VALUE_LLM_ITEM_LIMIT, classify_value_intents_llm, _public_news_target


def evaluate(rows, *, execute=False, max_articles=60, max_calls=0):
    if (not isinstance(rows, list) or not rows or not 1 <= max_articles <= 200
            or len(rows) > max_articles or not 0 <= max_calls <= 200):
        raise ValueError('nonempty fixtures within explicit article/call limits required')
    groups, seen = {}, set()
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get('id'), str) or not row['id']
                or row['id'] in seen or not isinstance(row.get('record'), dict)
                or not isinstance(row.get('target'), dict)
                or not isinstance(row.get('identity_terms'), list)
                or any(not isinstance(term, str) for term in row['identity_terms'])):
            raise ValueError('each fixture needs a unique id, target, record and identity_terms')
        target = _public_news_target(row['target'])
        if not target.get('query') and not target.get('company', {}).get('회사명'):
            raise ValueError('public company name or query required')
        seen.add(row['id'])
        key = json.dumps([target, row['identity_terms']], ensure_ascii=False, sort_keys=True)
        groups.setdefault(key, []).append({**row, 'target': target})
    batches = [group[i:i + VALUE_LLM_ITEM_LIMIT] for group in groups.values()
               for i in range(0, len(group), VALUE_LLM_ITEM_LIMIT)]
    if execute and len(batches) > max_calls:
        raise ValueError(f'{len(batches)} planned calls exceeds max_calls={max_calls}')
    output = {'mode': 'execute' if execute else 'dry_run', 'article_count': len(rows),
              'planned_calls': len(batches), 'classification_attempts': 0, 'counts': {}, 'batches': [],
              'results': [], 'usage_missing_calls': 0, 'cost_krw': None}
    if not execute:
        return output
    counts = Counter()
    for batch in batches:
        diagnostics = {}
        started = time.monotonic()
        verdicts = classify_value_intents_llm([row['record'] for row in batch],
            target=batch[0]['target'], identity_terms=batch[0]['identity_terms'],
            timeout_seconds=30, diagnostics=diagnostics)
        output['classification_attempts'] += 1
        usage = diagnostics.get('usage')
        if not isinstance(usage, dict) or not all(
            type(usage.get(k)) in (int, float) and math.isfinite(usage[k]) and usage[k] >= 0
            for k in ('input_tokens', 'output_tokens')
        ):
            output['usage_missing_calls'] += 1
        output['batches'].append({'article_count': len(batch), 'diagnostics': diagnostics,
                                  'elapsed_seconds': round(time.monotonic() - started, 6)})
        for i, row in enumerate(batch):
            decision = (verdicts or {}).get(i)
            status = decision['value_selection']['status'] if decision else 'failed'
            counts[status] += 1
            output['results'].append({'id': row['id'], 'split': row.get('split'),
                'provenance': row.get('provenance'), 'expected_status': row.get('expected_status'),
                'status': status, 'decision': decision})
    output['counts'] = dict(counts)
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixtures', type=Path, required=True)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--max-articles', type=int, default=60)
    parser.add_argument('--max-calls', type=int, default=0)
    args = parser.parse_args()
    raw = args.fixtures.read_bytes()
    rows = json.loads(raw)
    # Validate and reserve a new result directory before any paid call.
    evaluate(rows, execute=False, max_articles=args.max_articles, max_calls=args.max_calls)
    args.output_dir.mkdir(parents=True, exist_ok=False, mode=0o700)
    result = evaluate(rows, execute=args.execute, max_articles=args.max_articles, max_calls=args.max_calls)
    result['fixture_sha256'] = hashlib.sha256(raw).hexdigest()
    path = args.output_dir / 'evaluation.json'
    with path.open('x', encoding='utf-8') as output:
        json.dump(result, output, ensure_ascii=False, indent=2, allow_nan=False)
    path.chmod(0o600)
    print(json.dumps({key: value for key, value in result.items() if key not in {'results', 'batches'}}, ensure_ascii=False))


if __name__ == '__main__':
    main()
