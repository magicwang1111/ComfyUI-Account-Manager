"""Count node types in local workflow JSON, without importing ComfyUI or executing graphs."""
import argparse
import importlib.util
import json
from collections import Counter
from pathlib import Path

spec = importlib.util.spec_from_file_location('workflow_policy', Path(__file__).parents[1] / 'utils/workflow_policy.py')
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)


def kinds(data):
    if not isinstance(data, dict):
        raise ValueError
    if isinstance(data.get('nodes'), list):
        for node in data['nodes']:
            yield node['type']
        for sub in data.get('definitions', {}).get('subgraphs', []):
            yield from kinds(sub)
    else:
        for node in data.get('prompt', data).values():
            yield node['class_type']


def inventory(files):
    review = Counter()
    results = []
    for path in files:
        try:
            names = list(kinds(json.loads(path.read_text(encoding='utf-8-sig'))))
            if not names or not all(isinstance(n, str) and n for n in names):
                raise ValueError
            pending = set(names) - policy.CORE
            review.update(pending)
            results.append({'file': path.name, 'review': sorted(pending), 'node_count': len(names)})
        except (OSError, ValueError, KeyError, AttributeError, TypeError, RecursionError) as exc:
            results.append({'file': path.name, 'error': type(exc).__name__})
    return {'files': results, 'review_file_counts': dict(review.most_common()),
            'errors': sum('error' in r for r in results), 'needs_review': sum(bool(r.get('review')) for r in results)}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    files = sorted(p for p in args.directory.glob('*.json') if p.resolve() != args.output.resolve())
    if not files:
        parser.error('No workflow JSON files found')
    report = inventory(files)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf-8')
    print(len(files), 'files,', report['needs_review'], 'need review,', report['errors'], 'errors')
    raise SystemExit(int(bool(report['errors'])))
