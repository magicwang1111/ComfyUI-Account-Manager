"""Read-only comparison; prints presence/counts, never exception text or inputs."""
import argparse
import ast
import json
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from monitor.diagnostics import diagnose


def connect(path):
    db = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA query_only=ON')
    return db


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scheduler', required=True)
    parser.add_argument('--history', required=True)
    parser.add_argument('--monitor', required=True)
    parser.add_argument('--limit', type=int, default=3)
    parser.add_argument('--reason', help='Optional existing monitor reason_code filter')
    parser.add_argument('--prompt-id', help='Exact task ID to investigate')
    args = parser.parse_args()
    started = time.monotonic()
    with closing(connect(args.scheduler)) as scheduler, closing(connect(args.history)) as history, closing(connect(args.monitor)) as monitor:
        samples = monitor.execute("SELECT prompt_id,reason_code FROM jobs WHERE status='failed' AND (? IS NULL OR reason_code=?) AND (? IS NULL OR prompt_id=?) ORDER BY finished_at DESC LIMIT ?", (args.reason, args.reason, args.prompt_id, args.prompt_id, max(1, min(args.limit, 30)))).fetchall()
        for sample in samples:
            row = scheduler.execute('SELECT prompt_id,owner_id,ingress_port,worker_port,finished_at,length(error) AS error_length,substr(error,1,262145) AS error FROM scheduler_jobs WHERE prompt_id=?', (sample['prompt_id'],)).fetchone()
            if not row:
                print(json.dumps({'prompt_id': sample['prompt_id'], 'scheduler_present': False}))
                continue
            events = []
            for line in (row['error'] or '').splitlines()[:64]:
                try:
                    event = ast.literal_eval(line)
                except (ValueError, SyntaxError, RecursionError):
                    continue
                if isinstance(event, tuple) and len(event) == 2 and event[0] == 'execution_error' and isinstance(event[1], dict):
                    events.append(event[1])
            saved = history.execute("SELECT owner_id,json_valid(data),CASE WHEN json_valid(data) THEN json_extract(data,'$.status') END FROM history WHERE prompt_id=?", (row['prompt_id'],)).fetchone()
            status = json.loads(saved[2]) if saved and saved[2] else {}
            errors = [e[1] for e in status.get('messages', []) if isinstance(e, list) and len(e) == 2 and e[0] == 'execution_error' and isinstance(e[1], dict)]
            columns = {r[1] for r in monitor.execute('PRAGMA table_info(jobs)')}
            cached = monitor.execute('SELECT error_message,message_state FROM jobs WHERE prompt_id=?', (row['prompt_id'],)).fetchone() if 'error_message' in columns else None
            safe = diagnose('failed', row['error'], context=dict(row))
            print(json.dumps({'prompt_id': row['prompt_id'], 'category': sample['reason_code'],
                'cross_port': row['ingress_port'] != row['worker_port'], 'scheduler_error_length': row['error_length'],
                'scheduler_messages': sum(bool(e.get('exception_message')) for e in events),
                'history_present': bool(saved), 'owner_matches': bool(saved and saved[0] == row['owner_id']),
                'history_failed': status.get('status_str') == 'error',
                'history_messages': sum(bool(e.get('exception_message')) for e in errors),
                'final_error_delta_seconds': [(row['finished_at'] - e['timestamp'] / 1000) for e in errors if isinstance(e.get('timestamp'), (int, float)) and row['finished_at'] is not None],
                'same_message': bool(events and errors and events[-1].get('exception_message') == errors[-1].get('exception_message')),
                'cached_message_present': bool(cached and cached[0]),
                'cached_message_state': cached[1] if cached else None,
                'cached_matches_scheduler_safe_message': bool(cached and cached[0] and cached[0] == safe['error_message'])}))
    print(json.dumps({'samples': len(samples), 'query_seconds': round(time.monotonic() - started, 4)}))


if __name__ == '__main__':
    main()
