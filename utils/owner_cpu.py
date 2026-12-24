"""One sampler for the local worker pool. Attribute only stable scheduler claims."""
from collections import Counter
from contextlib import closing
import logging
import os
import threading
import time

from filelock import FileLock, Timeout
import psutil


class OwnerCpuMonitor:
    def __init__(self, scheduler):
        self.scheduler = scheduler
        self.stop = threading.Event()
        self.previous = {}
        self.last = None

    def sample(self, now, counters, cores):
        usage = Counter()
        if self.last is not None and 0 < now - self.last <= 12:
            for key, seconds in counters.items():
                delta = seconds - self.previous.get(key, seconds)
                usage[key[0]] += max(0, delta) * 100 / (cores * (now - self.last))
        self.previous, self.last = counters, now
        return {owner: percent for owner, percent in usage.items() if percent > 40}

    def poll(self):
        with closing(self.scheduler._connect()) as db:
            rows = db.execute('''SELECT j.owner_id, j.prompt_id, j.claim_id, w.pid, w.registered_at
                FROM scheduler_workers w JOIN scheduler_jobs j ON j.prompt_id=w.active_prompt_id
                WHERE j.status='running' AND j.worker_port=w.port AND w.claim_id=j.claim_id
                AND w.worker_epoch IS j.worker_epoch AND w.last_heartbeat>?''', (time.time()-30,)).fetchall()
        counters = {}
        for owner, prompt, claim, pid, registered in rows:
            try:
                worker = psutil.Process(pid)
                if worker.create_time() > registered + 1:
                    continue
                processes = [worker, *worker.children(recursive=True)]
            except psutil.Error:
                continue
            for proc in processes:
                try:
                    cpu = proc.cpu_times()
                    counters[owner, prompt, claim, proc.pid, proc.create_time()] = cpu.user + cpu.system
                except psutil.Error:
                    continue
        hot = self.sample(time.monotonic(), counters, os.cpu_count() or 1)
        if hot:
            self.scheduler.limit_hot_owners(hot)

    def run(self):
        lock = FileLock(self.scheduler.database + '.cpu-monitor.lock', timeout=0)
        while not self.stop.is_set():
            try:
                with lock:
                    self.last = None
                    logging.getLogger(__name__).info('Owner CPU monitor active, threshold=40%, cooldown=120s')
                    while not self.stop.is_set():
                        self.poll()
                        self.stop.wait(5)
            except Timeout:
                pass
            except Exception:
                logging.getLogger(__name__).exception('Owner CPU sampling deferred')
            self.stop.wait(5)

    def start(self):
        threading.Thread(target=self.run, daemon=True, name='owner-cpu').start()
