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
    completed = subprocess.run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', args.host,
                                'python3 -'], input=source.encode(), capture_output=True, timeout=60, check=True)
    rows = json.loads(completed.stdout)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding='utf-8')
    for row in rows:
        print(json.dumps({k: row.get(k) for k in ('instance_port', 'pid', 'fd_total', 'fd_soft',
              'fd_hard', 'fd_categories', 'tcp_states', 'tcp_directions', 'files_top10', 'error')}))


if __name__ == '__main__': main()
