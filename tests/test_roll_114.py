import importlib.util
from pathlib import Path
import sqlite3
from unittest.mock import Mock
import pytest

spec = importlib.util.spec_from_file_location('rolling',Path(__file__).parents[1]/'deploy/roll_114.py')
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)


def test_roll(monkeypatch):
    db = sqlite3.connect(':memory:')
    db.executescript('CREATE TABLE scheduler_draining_workers(port INTEGER PRIMARY KEY); CREATE TABLE scheduler_jobs(status,worker_port,payload);')
    db.execute('insert into scheduler_jobs values(?,?,?)',('waiting',8181,'[0,0,0,{"home":1}]'))
    db.commit()
    run = Mock()
    monkeypatch.setattr(r.sp,'run',run)
    def probe(slot):
        assert db.execute('select port from scheduler_draining_workers').fetchall()==[(8179+slot,)]
        if slot==3:
            raise RuntimeError('failed probe')
    monkeypatch.setattr(r,'probe',probe)
    assert not r.roll(db,8180)
    run.assert_not_called()
    assert r.roll(db,8181)
    assert [c.args[0] for c in run.call_args_list]==[['systemctl',a,'comfyui@8181'] for a in ('stop','start')]
    with pytest.raises(RuntimeError,match='failed probe'):
        r.roll(db,8182)
    assert db.execute('select port from scheduler_draining_workers').fetchall()==[(8182,)]
