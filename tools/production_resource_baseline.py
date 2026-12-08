"""Read-only SSH sampling; writes evidence ONLY on the local machine."""
import argparse
import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='root@172.16.4.220')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--check-ws-auth', action='store_true', help='Also issue unauthenticated GETs, never establish a WS')
    args = parser.parse_args()
    source = (ROOT / 'utils/resource_metrics.py').read_text(encoding='utf-8')
    source += '''
import json
result = []
for port, pids in sorted(process_ids().items()):
    for pid in pids:
        try:
            row = sample_process(pid, port)
            result.append(row)
        except (OSError, ValueError) as error:
            result.append({'instance_port': port, 'pid': pid, 'error': type(error).__name__})
print(json.dumps(result))
'''
    if args.check_ws_auth:
        source = source.replace('print(json.dumps(result))', '''
import urllib.request, urllib.error
for port in range(8180, 8184):
    for route in ('/ws', '/api/ws'):
        try:
            with urllib.request.urlopen('http://127.0.0.1:' + str(port) + route, timeout=3) as response:
                status = response.status
        except urllib.error.HTTPError as error:
            status = error.code
            error.close()
        except OSError:
            status = None
        result.append({'instance_port': port, 'route': route, 'unauthenticated_http_status': status})
print(json.dumps(result))
''')
    completed = subprocess.run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', args.host,
                                'python3 -'], input=source.encode(), capture_output=True, timeout=60, check=True)
    rows = json.loads(completed.stdout)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding='utf-8')
    for row in rows:
        print(json.dumps({k: row.get(k) for k in ('instance_port', 'pid', 'fd_total', 'fd_soft',
              'fd_hard', 'fd_categories', 'tcp_states', 'tcp_directions', 'files_top10', 'error',
              'route', 'unauthenticated_http_status')}))


if __name__ == '__main__': main()
