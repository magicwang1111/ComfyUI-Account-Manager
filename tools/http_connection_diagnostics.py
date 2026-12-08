"""Read existing monitor files only; redact identities/endpoints in exported reports."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from monitor.connection_storage import MonitorStorage, atomic_json


def pseudonym(value): return 'account-' + hashlib.sha256(str(value).encode()).hexdigest()[:12]


def record(root, ports, user=None, minutes=60, note=''):
    store = MonitorStorage(root, 0)
    instances = []
    for row in store.current():
        if row['instance_port'] not in ports: continue
        http = row.get('http') or {}
        connections = http.get('connections', [])
        if user:
            connections = [c for c in connections if user in c['authenticated_user_ids'] or user in c['authenticated_usernames']]
        accounts = {}
        for c in connections:
            for uid in c['authenticated_user_ids']:
                item = accounts.setdefault(pseudonym(uid), {'associated':0,'idle':0,'shared':0})
                item['associated'] += 1
                item['idle'] += int(c['connection_state'] == 'idle_http')
                item['shared'] += int(c['identity_confidence'] == 'observed_multiple')
        instances.append({'port':row['instance_port'], 'at':row.get('at'), 'lifecycle':row.get('lifecycle'),
            'stale':row['stale'], 'counts':row.get('counts'), 'resource_summary':row.get('resource_summary'),
            'http_summary':http.get('summary'), 'peaks':row.get('peaks'), 'routes':http.get('routes'),
            'account_associations':accounts, 'selected_associations':len(connections) if http else None,
            'selection_scope':'observed_connection_association_not_ownership' if user else 'all',
            'unknown_connections':sum(not c['authenticated_user_ids'] for c in connections) if http else None})
    history = []
    hours = max(1, min(168, (minutes+59)//60))
    for row in store.history(hours):
        if row['instance_port'] in ports and row['at'] >= time.time()-minutes*60:
            history.append({k:row.get(k) for k in ('at','instance_port','lifecycle','resource_summary','http_summary','peaks')})
    return {'schema':1, 'recorded_at':time.time(), 'note':note, 'user_filter':pseudonym(user) if user else None,
            'instances':instances, 'history':history,
            'privacy':'No IP, port tuples, cookies, tokens, URLs, filenames or raw account names in export; hashed identifiers are pseudonyms.',
            'scope':'HTTP totals/routes are instance-wide; account_associations obeys the filter. Shared associations overlap.'}


def compare(before, after):
    result = []
    for a in after['instances']:
        b = next((r for r in before['instances'] if r['port'] == a['port']), None)
        same = b is not None and b['lifecycle'] is not None and b['lifecycle'] == a['lifecycle']
        valid = same and not b['stale'] and not a['stale']
        def delta(path):
            old, new = b, a
            for key in path:
                old = old.get(key) if isinstance(old, dict) else None
                new = new.get(key) if isinstance(new, dict) else None
            return new-old if valid and old is not None and new is not None else None
        result.append({'port':a['port'], 'same_process':same, 'valid_comparison':valid,
            'fd_delta':delta(('resource_summary','fd_total')),
            'inbound_tcp_delta':delta(('resource_summary','tcp_directions','inbound')),
            'observed_http_opened':delta(('http_summary','totals','opened')),
            'observed_http_closed':delta(('http_summary','totals','closed')),
            'observed_http_net':delta(('http_summary','observed_connections')),
            'idle_http_delta':delta(('http_summary','idle_http')),
            'account_association_delta':delta(('selected_associations',))})
    return {'schema':1,'before_at':before['recorded_at'],'after_at':after['recorded_at'], 'comparison':result,
            'note':'Unknown counters stay null. Restarts/stale snapshots invalidate deltas. No connection ownership is inferred.'}


def markdown(data):
    lines = ['# HTTP 连接诊断报告', '', '数据来源：现有只读快照与独立监控历史。未知不补零，重启不计算释放量。', '']
    if 'comparison' in data:
        lines += ['|端口|同一进程且样本有效|FD变化|入站TCP变化|HTTP首次观察|HTTP关闭|HTTP净变化|空闲HTTP变化|',
                  '|---|---|---|---|---|---|---|---|']
        for row in data['comparison']:
            lines.append('|'+'|'.join('未知' if row[k] is None else str(row[k]) for k in
                ('port','valid_comparison','fd_delta','inbound_tcp_delta','observed_http_opened','observed_http_closed','observed_http_net','idle_http_delta'))+'|')
    else:
        for row in data['instances']:
            lines += [f'## {row["port"]}', '', f'快照过期：{row["stale"]}；账号关联连接：{row["selected_associations"]}', '',
                      '```json',json.dumps({k:row.get(k) for k in ('http_summary','routes','account_associations')}, ensure_ascii=False, indent=2),'```','']
    return '\n'.join(lines)+'\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    for command in ('current','record-before','record-after'):
        p = sub.add_parser(command)
        p.add_argument('--directory', type=Path, required=True)
        p.add_argument('--ports', default='8180,8181,8182,8183,8184,8185,8186,8187')
        p.add_argument('--user', help='Authenticated user ID or username, never an IP')
        p.add_argument('--minutes', type=int, default=60)
        p.add_argument('--note', default='', help='Non-sensitive operation description, <=256 characters')
        p.add_argument('--out', type=Path, required=True)
    p = sub.add_parser('compare')
    p.add_argument('before', type=Path); p.add_argument('after', type=Path); p.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    if args.command == 'compare':
        data = compare(json.loads(args.before.read_text(encoding='utf-8')), json.loads(args.after.read_text(encoding='utf-8')))
    else:
        ports = [int(p) for p in args.ports.split(',')]
        if any(p not in range(8180,8188) for p in ports) or not 1 <= args.minutes <= 10080 or len(args.note) > 256:
            parser.error('ports 8180..8187, minutes 1..10080, note <=256 characters')
        data = record(args.directory, ports, args.user, args.minutes, args.note)
    atomic_json(args.out, data)
    args.out.with_suffix('.md').write_text(markdown(data), encoding='utf-8')
    print(json.dumps({'json':str(args.out),'markdown':str(args.out.with_suffix('.md'))}))


if __name__ == '__main__': main()
