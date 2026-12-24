"""Linux PSI and per-process storage rates. No arguments, paths or file contents."""
from pathlib import Path
import psutil


def pressure(path=Path('/proc/pressure/io')):
    result = {}
    try:
        for line in path.read_text().splitlines():
            kind, *fields = line.split()
            values = dict(v.split('=') for v in fields)
            result[kind] = [float(values[k]) for k in ('avg10', 'avg60', 'avg300')]
    except (OSError, KeyError, ValueError):
        return {}
    return result


class StorageRates:
    def __init__(self):
        self.previous = {}
        self.at = None

    def sample(self, now, instances, interval):
        processes = {}
        for proc in psutil.process_iter(['pid', 'ppid', 'create_time', 'name', 'io_counters']):
            row = proc.info
            if row['create_time'] is not None and row['io_counters'] is not None:
                processes[row['pid']] = row
        return self.rates(now, instances, processes, interval)

    def rates(self, now, instances, processes, interval):
        workers = {r['pid']: r for r in instances if r.get('identity_verified')}
        elapsed = now - self.at if self.at is not None else 0
        current = {}
        ranking = []
        for pid, proc in processes.items():
            parent = pid
            for _ in range(12):
                if parent in workers or parent not in processes:
                    break
                parent = processes[parent]['ppid']
            worker = workers.get(parent, {})
            if worker and worker.get('process_created_at') != processes[parent]['create_time']:
                worker = {}
            identity = (pid, proc['create_time'])
            task = (worker.get('port'), worker.get('prompt_id'), worker.get('owner_id'))
            io = proc['io_counters']
            current[identity] = (io.read_bytes, io.write_bytes, task)
            if identity not in self.previous or not 0 < elapsed <= interval * 2:
                continue
            read, written, last_task = self.previous[identity]
            reading = max(0, io.read_bytes - read) / elapsed
            writing = max(0, io.write_bytes - written) / elapsed
            if not (reading or writing):
                continue
            ranking.append(dict(pid=pid, name=(proc['name'] or '-')[:32], port=task[0],
                                prompt_id=task[1] if task == last_task else None,
                                read_bps=round(reading), write_bps=round(writing)))
        self.previous, self.at = current, now
        return sorted(ranking, key=lambda r: r['read_bps'] + r['write_bps'], reverse=True)[:10]
