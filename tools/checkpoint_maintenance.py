"""Inventory checkpoints; pass --apply to collect only reference-checked files."""

import argparse
import importlib.util
import json
from collections import Counter
from pathlib import Path


def module(root, name):
    spec = importlib.util.spec_from_file_location(name, root / 'utils' / (name + '.py'))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    root = args.root.resolve()
    config = json.loads((root / 'config.json').read_text('utf-8'))
    scheduler = module(root, 'scheduler_store').SchedulerStore(root / config.get('scheduler_db', 'scheduler.sqlite3'))
    storage = module(root, 'checkpoint_storage')
    manager = storage.CheckpointStorage(
        scheduler, root / 'workflow_checkpoints', root / config.get('agent_tasks_db', 'agent_tasks.sqlite3'),
        root / config.get('history_db', 'history.sqlite3'), args.output_dir or root.parents[1] / 'output',
        job_bytes=int(config.get('disk_job_budget_gib', 1) * storage.GIB),
        delivery_bytes=int(config.get('disk_delivery_budget_gib', 1) * storage.GIB))
    report = manager.sweep(dry_run=not args.apply)
    print(json.dumps({'apply': args.apply, 'reasons': dict(Counter(r['reason'] for r in report)),
                      'eligible_bytes': sum(r['bytes'] for r in report if r['reason'] == 'eligible'),
                      'reclaimed_bytes': sum(r['reclaimed'] for r in report), 'items': report}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
