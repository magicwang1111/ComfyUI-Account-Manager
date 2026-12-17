"""Offline SchedulerStore fault injection. No service, credentials or production DB."""
import argparse
import importlib.util
import json
import math
from pathlib import Path
import random
import sqlite3
import tempfile
import threading
import time
from contextlib import closing
from types import SimpleNamespace


def run(instances=8, hold=0, delay=65, stage="suspend", seed=42):
    if instances < 2 or min(hold, delay) < 0 or not all(map(math.isfinite, (hold, delay))):
        raise ValueError("need at least two instances and non-negative delays")
    spec = importlib.util.spec_from_file_location(
        "isolated_scheduler", Path(__file__).resolve().parents[1] / "utils" / "scheduler_store.py")
    scheduler = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(scheduler)
    now = 1000.0
    scheduler.time = SimpleNamespace(time=lambda: now, monotonic=time.monotonic, sleep=time.sleep)
    events, waits = [], []
    start = time.monotonic()
    rng = random.Random(seed)

    def record(event, **data):
        events.append(dict(event=event, elapsed=round(time.monotonic() - start, 4),
                           logical_time=now, **data))

    with tempfile.TemporaryDirectory() as root:
        db = Path(root) / "scheduler.sqlite3"
        ports = list(range(8180, 8180 + instances))
        rng.shuffle(ports)
        stores = {p: scheduler.SchedulerStore(db) for p in ports}
        for p in ports:
            stores[p].register_worker(p, p)
        worker, peer = ports[:2]
        store = stores[worker]
        store.enqueue((0, "test", {}, {}, [], {}), "synthetic", peer)
        if not store.claim(worker, worker):
            raise RuntimeError("claim failed")
        record("claimed", port=worker)
        now += delay
        ready = threading.Event()

        def recover():
            ready.set()
            before = time.monotonic()
            try:
                lost = stores[peer].heartbeat(peer, peer, 60)
            except sqlite3.OperationalError as error:
                if not scheduler.is_sqlite_busy(error):
                    raise
                record("busy", port=peer)
                return False
            finally:
                waits.append(time.monotonic() - before)
            record("reap", lost=lost)
            return True

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=1) as pool, closing(sqlite3.connect(db)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            future = pool.submit(recover)
            ready.wait()
            time.sleep(hold)
            lock.rollback()
            record("released")
            if not future.result() and not recover():
                raise RuntimeError("recovery still blocked after release")

        def callback():
            try:
                if stage == "suspend":
                    store.suspend("test", worker)
                elif stage == "complete":
                    if not store.complete("test", worker, True):
                        record("rejected", reason="late_completion")
                        return
                else:
                    store.register_worker(worker, 99999)
                    store.heartbeat(worker, worker, 60)
            except (scheduler.SuspensionConflict, scheduler.WorkerReplaced) as exc:
                record("rejected", reason=type(exc).__name__)
                return
            except Exception as exc:
                record("exception", error=type(exc).__name__)
                return
            record("returned")

        thread = threading.Thread(target=callback)
        thread.start()
        thread.join()
        with closing(sqlite3.connect(db)) as conn:
            pid = conn.execute("SELECT pid FROM scheduler_workers WHERE port=?", (worker,)).fetchone()[0]
        waits.sort()
        state = store.get_job("test")["status"]
        rejected = stage == "heartbeat" or delay > 60
        expected = "worker_lost" if rejected else ("waiting" if stage == "suspend" else "completed")
        passed = (state == expected and events[-1]["event"] == ("rejected" if rejected else "returned")
                  and pid == (99999 if stage == "heartbeat" else worker))
        return {"passed": passed, "stage": stage, "events": events, "state": state, "pid": pid,
                "heartbeat_attempts": len(waits), "heartbeat_ms": {
                    p: round(waits[math.ceil(len(waits) * p / 100) - 1] * 1000, 2)
                    for p in (50, 95, 99)}, "callback_returned": events[-1]["event"] == "returned"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instances", type=int, default=8)
    parser.add_argument("--hold", type=float, default=0, help="real SQLite lock seconds")
    parser.add_argument("--delay", type=float, default=65, help="logical heartbeat age in seconds")
    parser.add_argument("--stage", choices=("suspend", "complete", "heartbeat"), default="suspend")
    parser.add_argument("--seed", type=int, default=42)
    result = run(**vars(parser.parse_args()))
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result["passed"] else 1)
