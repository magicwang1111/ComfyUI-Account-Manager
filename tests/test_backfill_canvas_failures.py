import argparse
from contextlib import closing
from io import BytesIO
import os
import sqlite3
import stat
import uuid

import pytest

from monitor.store import Store
from tools import backfill_canvas_failures as tool


NAME = 'ComfyUI-LLM Qwen Agent'


def stream(*lines):
    return BytesIO(('\n'.join(lines)+'\n').encode('ascii'))


def pair(job, code=''):
    return [f'invoke {job} 24:1 {NAME}', f'unconfirmed {job} 24:1{code}']


def add(path, **updates):
    job = str(uuid.uuid4())
    row = dict(prompt_id=job, owner_id='synthetic', sequence=0, status='failed',
               reason_code='unknown', summary=tool.LEGACY, diagnostic_source='canvas.3.status',
               last_checked_at=500, submitted_at=100, started_at=110, finished_at=120)
    row.update(updates)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(f"INSERT INTO jobs({','.join(row)}) VALUES({','.join('?' for _ in row)})", tuple(row.values()))
    return job


def read(path, job):
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        return dict(db.execute('SELECT * FROM jobs WHERE prompt_id=?', (job,)).fetchone())


def test_dry_run_backup_selective_update_and_retry(tmp_path):
    store = Store(tmp_path/'monitor.sqlite3')
    path = store.path
    store.keep_open()
    try:
        first, second, excluded = add(path), add(path), add(path)
        records = [f'invoke {first} 7 MiniMaxTextToSpeech', f'delivered {first} 7',
                   *pair(excluded), *pair(first), *pair(second, ' auth')]
        before = {j:read(path, j) for j in (first, second, excluded)}
        assert tool.backfill(path, [first, second], stream(*records)) == (2, 0, None)
        assert not list(tmp_path.glob('*.bak')) and read(path,first)==before[first]
        count, changed, backup = tool.backfill(path, [first, second], stream(*records), True)
        assert count == changed == 2
        if os.name == 'posix':
            assert stat.S_IMODE(backup.stat().st_mode) == 0o600
        for job, previous in before.items():
            assert read(backup,job)==previous
            updated = read(path,job)
            if job == excluded:
                assert updated == previous
                continue
            assert {k for k in updated if updated[k]!=previous[k]} == {'node_id','node_type','summary','suggestion'}
            assert updated['node_id']=='24:1' and updated['node_type']==NAME
            assert updated['summary']==f'节点 24:1 {NAME} · 未确认返回结果'
            assert updated['reason_code']=='unknown' and updated['error_code'] is None
        assert tool.backfill(path, [first,second], stream(*records), True)==(0,0,None)
        assert list(tmp_path.glob('*.bak'))==[backup]
    finally:
        store.close()


def test_cli_dry_run_then_apply(tmp_path,monkeypatch,capsys):
    from types import SimpleNamespace
    path = Store(tmp_path/'monitor.sqlite3').path
    job = add(path)
    args = ['backfill', '--database', str(path), '--job', job]
    for mode, changed in [('dry-run',0), ('apply',1)]:
        monkeypatch.setattr(tool.sys,'argv',args if not changed else [*args, '--apply'])
        monkeypatch.setattr(tool.sys,'stdin',SimpleNamespace(buffer=stream(*pair(job))))
        tool.main()
        output = capsys.readouterr().out
        assert f'mode={mode} selected=1 eligible=1 changed={changed}' in output
        assert job not in output and NAME not in output and 'synthetic' not in output
        assert (read(path,job)['node_id']=='24:1') == bool(changed)


def test_ambiguous_or_invalid_evidence_is_skipped():
    job = str(uuid.uuid4())
    start, end = pair(job)
    for lines in ([start], [end], [end,start], [start,start,end], [start,end,end],
                  [start,end,f'delivered {job} 24:1'], [start,end.replace('24:1','25')],
                  [start,end,f'delivered  {job} 24:1'],
                  [start,end + ' invalid'], [start,end+' auth private'], [start+' private',end],
                  [start.replace('24:1','../'), end], [start, end, f'invoke {job} 7 {NAME}'],
                  [start,end,f'invoke {job} 7 {NAME}',f'unconfirmed {job} 7']):
        assert tool.evidence([job],stream(*lines))=={}
    with pytest.raises(ValueError):
        tool.evidence([job],stream(start,end,'x'*513))
    with pytest.raises(argparse.ArgumentTypeError):
        tool.job_id('not-a-job')


def test_protect_other_jobs_and_already_improved_diagnostics(tmp_path):
    path = Store(tmp_path/'monitor.sqlite3').path
    jobs = [add(path,**change) for change in (
        dict(status='completed'), dict(sequence=-1), dict(sequence=1), dict(reason_code='api_auth'),
        dict(summary='updated'), dict(node_id='4'), dict(node_type=NAME), dict(error_code='tls'),
        dict(diagnostic_source='canvas.9.status'), dict(diagnostic_source='canvas.3.status.extra'),
        dict(diagnostic_source='scheduler_jobs.status'), dict(error_message='private'))]
    records=[line for job in jobs for line in pair(job)]
    assert tool.backfill(path,jobs,stream(*records),True)==(0,0,None)
    assert not list(tmp_path.glob('*.bak'))


def test_backup_failure_and_concurrent_improvement(tmp_path,monkeypatch):
    path = Store(tmp_path/'monitor.sqlite3').path
    job = add(path)
    old = read(path,job)
    original = tool.backup
    def failure(db,path):
        raise sqlite3.DatabaseError('backup failed')
    monkeypatch.setattr(tool,'backup',failure)
    with pytest.raises(sqlite3.DatabaseError):
        tool.backfill(path,[job],stream(*pair(job)),True)
    assert read(path,job)==old
    def improved(db,path):
        saved = original(db,path)
        with closing(sqlite3.connect(path)) as writer, writer:
            writer.execute('UPDATE jobs SET summary=? WHERE prompt_id=?', ('updated',job))
        return saved
    monkeypatch.setattr(tool,'backup',improved)
    assert tool.backfill(path,[job],stream(*pair(job)),True)[:2]==(1,0)
    assert read(path,job)==dict(old,summary='updated')
