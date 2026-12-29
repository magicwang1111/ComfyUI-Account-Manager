"""Regression coverage for the isolated 114 process sampler, without live workers."""
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import psutil

from monitor import policy_service


def test_pool_resources_reject_stale_mismatched_and_reused_workers(tmp_path, monkeypatch):
    now = 1800000010
    monkeypatch.setattr(policy_service, 'time', SimpleNamespace(time=lambda: now))
    db = sqlite3.connect(tmp_path / 'scheduler.sqlite3')
    with db:
        db.execute('CREATE TABLE scheduler_workers(port,pid,last_heartbeat,worker_epoch,registered_at,active_prompt_id)')
        db.executemany('INSERT INTO scheduler_workers VALUES(?,?,?,?,?,?)', [
            (8180, 101, now, 'a', now-10, 'busy'),
            (8181, 102, now-60, 'b', now-100, None),
            (8182, 103, now, 'c', now-10, None),
            (8183, 104, now, 'd', now-1000, None),
        ])
    db.close()
    proc = Mock()
    proc.cmdline.return_value = ['/ComfyUI/main.py', '--port', '8180']
    proc.create_time.return_value = now-20
    proc.cpu_percent.return_value = 12.5
    proc.memory_info.return_value.rss = 123456
    reused = Mock()
    reused.cmdline.return_value = ['/ComfyUI/main.py', '--port', '8183']
    reused.create_time.return_value = now-1
    monkeypatch.setattr(psutil, 'Process', {101: proc, 103: proc, 104: reused}.__getitem__)
    storage = Mock()
    monkeypatch.setattr(policy_service, 'MonitorStorage', storage)
    pool = policy_service.PoolResources(tmp_path)
    pool.sample()
    rows = pool.current()
    assert len(rows) == 8 and [r['instance_port'] for r in rows if not r['stale']] == [8180]
    assert rows[0]['busy'] and rows[0]['resource']['cpu_percent'] is None
    storage.return_value.write.assert_not_called()
    for _ in range(2):
        now += 5
        pool.sample()
        assert pool.current()[0]['resource']['cpu_percent'] == 12.5
    storage.return_value.write.assert_called_once()
    now += 15
    assert all(row['stale'] for row in pool.current())
    pool.sample()
    assert not pool.snapshots
