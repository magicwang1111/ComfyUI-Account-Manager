"""Read-only Linux disk and scheduler pulse sample. No benchmark writes."""
import argparse
import json
from pathlib import Path
import sqlite3
import time
from contextlib import closing


def disk_delta(start, end, seconds):
    d = [b - a for a, b in zip(start, end)]
    return dict(iops=round((d[0]+d[4])/seconds, 1), busy_pct=round(d[9]/(seconds*10), 1),
                read_ms=round(d[3]/max(1,d[0]), 2), write_ms=round(d[7]/max(1,d[4]), 2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--disk', default='sda')
    parser.add_argument('--seconds', type=int, default=5)
    parser.add_argument('--database', type=Path, default=Path('scheduler.sqlite3'))
    args = parser.parse_args()
    stat = Path('/sys/block') / args.disk / 'stat'
    before = list(map(int, stat.read_text().split()))
    start = time.monotonic()
    time.sleep(max(1, args.seconds))
    report = disk_delta(before, list(map(int, stat.read_text().split())), time.monotonic()-start)
    report['io_pressure'] = (Path('/proc/pressure/io').read_text().splitlines())
    with closing(sqlite3.connect(args.database.resolve().as_uri()+'?mode=ro', uri=True, timeout=2)) as db:
        rows = db.execute('SELECT port,pid,last_heartbeat,active_prompt_id IS NOT NULL FROM scheduler_workers')
        report['workers'] = [dict(port=p, pid=pid, age=round(time.time()-at,1), busy=bool(active))
                             for p,pid,at,active in rows]
    report['cgroup_io_limits'] = []
    for pid in {w['pid'] for w in report['workers']}:
        path = Path('/proc') / str(pid) / 'cgroup'
        if not path.is_file():
            continue
        for line in path.read_text().splitlines():
            if line.startswith('0::/'):
                group = Path('/sys/fs/cgroup') / line[4:]
                while group.is_relative_to('/sys/fs/cgroup'):
                    limit = group / 'io.max'
                    if limit.is_file() and limit.read_text().strip():
                        report['cgroup_io_limits'].append(limit.read_text().strip())
                    group = group.parent
    report['cgroup_io_limits'] = sorted(set(report['cgroup_io_limits']))
    print(json.dumps(report))  # noqa: T201


if __name__ == '__main__':
    main()
