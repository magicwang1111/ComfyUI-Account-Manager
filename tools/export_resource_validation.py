"""Export allowlisted, anonymous metrics from the isolated resource experiments."""
import argparse
import hashlib
import json
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--evidence-dir', type=Path, default=Path('outputs'))
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    sources = {
        'browser': 'resource-browser-20261208-verified.jsonl',
        'media': 'resource-media-20261208.jsonl',
        'linux': 'resource-linux-20261208.json',
        'blackhole': 'resource-blackhole-20261208.json',
        'identity': 'resource-identity-20261208.json',
    }
    scalar_fields = ('experiment', 'at', 'fd_total', 'rss_bytes', 'inbound_tcp', 'enabled',
                     'cycles', 'elapsed_seconds', 'cpu_seconds', 'active_records', 'responses', 'result')
    count_fields = ('ws_tracked', 'ws_main', 'ws_registered', 'pages_reported', 'users_reported',
                    'workflows_reported', 'video_request_tasks', 'audio_request_tasks',
                    'range_request_tasks', 'dropped', 'monitor_errors', 'websocket_open',
                    'websocket_closed', 'websocket_abnormal_close', 'media_response_prepared',
                    'media_request_task_ended', 'media_interrupted')
    result = {'schema': 1, 'production_deployed': False, 'soak_24_72_hours_completed': False,
              'frontend': '1.55.18', 'aiohttp': '3.13.5',
              'core_commit': '8f04fd6ecf4a548937971e840af2a985529fab76',
              'source_sha256': {}, 'experiments': {}}
    for group, filename in sources.items():
        raw = (args.evidence_dir / filename).read_bytes()
        result['source_sha256'][filename] = hashlib.sha256(raw).hexdigest()
        rows = ([json.loads(line) for line in raw.decode('utf-8').splitlines() if line.strip()]
                if filename.endswith('.jsonl') else json.loads(raw))
        exported = []
        for row in rows:
            clean = {key: row[key] for key in scalar_fields if key in row}
            if 'counts' in row:
                clean['counts'] = {key: row['counts'][key] for key in count_fields if key in row['counts']}
            if 'tcp_directions' in row:
                clean['tcp_directions'] = {key: row['tcp_directions'].get(key, 0)
                                           for key in ('inbound', 'outbound', 'listen')}
            if row['experiment'] == 'tmux_nofile':
                clean['old_limits'] = row['old']['limits']
                clean['new_limits'] = row['new']['limits']
            if group == 'identity':
                pages = row['pages']
                clean['distinct_page_ids'] = len({p['page_id'] for p in pages})
                clean['distinct_tab_ids'] = len({p['tab_id'] for p in pages})
                clean['distinct_browser_ids'] = len({p['browser_id'] for p in pages})
            exported.append(clean)
        result['experiments'][group] = exported
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print('Exported anonymous experiment metrics:', args.out)


if __name__ == '__main__':
    main()
