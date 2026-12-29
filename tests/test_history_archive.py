import json
import sqlite3
import time
from contextlib import closing

import pytest

from monitor.history_archive import apply, extract
from monitor.reports import Reports
from monitor.source import Source
from monitor.store import Store, SyncEngine
from monitor.upload_storage import merge_archive, report


def sample(path):
    path.mkdir()
    with closing(sqlite3.connect(path / 'uploads-8180.sqlite3')) as db, db:
        db.execute('CREATE TABLE uploads (id TEXT,at REAL,owner TEXT,data TEXT)')
        db.execute('INSERT INTO uploads VALUES (?,?,?,?)', ('old-upload', 120, 'old-user', json.dumps({
            'authenticated_user_id': 'old-user', 'authenticated_username': 'alice', 'instance_port': 8180,
            'stage': 'completed', 'duration_seconds': 5, 'file_bytes': 22, 'file_count': 1,
            'source_ip': '192.0.2.1', 'files': ['private-name'], 'error': 'secret-field'})))
    with closing(sqlite3.connect(path / 'scheduler.sqlite3')) as db, db:
        db.execute('CREATE TABLE scheduler_jobs (sequence INTEGER PRIMARY KEY,prompt_id TEXT, owner_id TEXT,'
                   'status TEXT, submitted_at REAL,finished_at REAL, payload TEXT, error TEXT)')
        for seq, status in enumerate(['failed', 'completed', 'worker_lost', 'cancelled', 'running', 'queued'], 1):
            db.execute('INSERT INTO scheduler_jobs VALUES(?,?,?,?,?,?,?,?)',
                       (seq, f'old-job-{seq}', 'old-user', status, 120, 140, 'private-workflow', 'secret-field'))


def test_archive_isolated_and_repeatable(tmp_path):
    source, archive = tmp_path / 'source', tmp_path / 'clean'
    sample(source)
    extract(source, archive)
    for path in archive.rglob('*.sqlite3'):
        for secret in (b'secret-field', b'private-name', b'old-user', b'old-job', b'private-workflow', b'192.0.2.1'):
            assert secret not in path.read_bytes()
    dest = tmp_path / 'monitor.db'
    store = Store(dest)
    live = tmp_path / 'live.db'
    with closing(sqlite3.connect(live)) as db, db:
        db.execute('CREATE TABLE scheduler_jobs(sequence INTEGER PRIMARY KEY,prompt_id TEXT,owner_id TEXT,'
                   'status TEXT,submitted_at REAL,finished_at REAL)')
        db.execute("INSERT INTO scheduler_jobs VALUES(1,'old-job-1','new-user','completed',100,103)")
    syncer = SyncEngine(Source(live), store, reconcile_seconds=0)
    assert syncer.tick()['ok']
    before = store.sync_status()
    apply(archive, dest, tmp_path / 'backup.db')
    assert Store(tmp_path / 'backup.db').sync_status()['imported'] == 1
    apply(archive, dest, tmp_path / 'backup2.db')
    assert syncer.tick(now=time.time() + 100000)['ok']
    assert store.sync_status()['increment_after'] == before['increment_after'] == 1
    assert store.sync_status()['historical_total'] == 5
    users = Reports(store).users({}, {'new-user': {'username': 'alice'}})['items']
    assert len(users) == 2 and users[0]['username'] == '历史 · alice'
    jobs = Reports(store).jobs({}, {})['items']
    assert len(jobs) == 5 and not any(r['source_missing'] for r in jobs)
    assert all(j['sequence'] < 0 for j in jobs if j['owner_id'].startswith('legacy-'))
    uploads = archive / 'legacy-uploads'
    rows, partial = merge_archive(uploads, [], False, 0, 199, users[0]['owner_id'], 8180)
    assert not partial and len(rows) == 1 and report(rows, 0, 199)['users'][0]['bytes'] == 22
    assert merge_archive(uploads, [], False, 0, 200, port=8181) == ([], False)
    recent = [{'started_at': 140}]
    assert merge_archive(uploads, recent, False, 0, 200, limit=1) == (recent, True)
    assert merge_archive(uploads, [], False, 0, 200, 'new-user') == ([], False)


@pytest.mark.asyncio
async def test_archive_http(tmp_path):
    from test_monitor_http import client_for, signin
    client, state, _, password = await client_for(tmp_path)
    try:
        sample(tmp_path / 'staging')
        extract(tmp_path / 'staging', tmp_path / 'archive')
        apply(tmp_path / 'archive', state.config.database, tmp_path / 'backup.db')
        (tmp_path / 'archive' / 'legacy-uploads').rename(tmp_path / 'legacy-uploads')
        (tmp_path / 'upload-monitor').mkdir(exist_ok=True)
        assert (await client.get('/api/jobs')).status == 401
        assert (await signin(client, state, password)).status == 200
        data = await (await client.get('/api/jobs?from=0&to=200')).json()
        assert len(data['items']) == 4
        detail = await (await client.get('/api/jobs/' + data['items'][0]['prompt_id'])).json()
        assert not detail['cloud_calls_available'] and detail['cancel_audit_unavailable']
        uploads = await (await client.get('/api/uploads?from=0&to=200')).json()
        assert uploads['history'][0]['authenticated_username'] == '历史 · alice'
    finally:
        await client.close()


def test_reject_active_or_colliding_archive(tmp_path):
    source, archive = tmp_path / 'source', tmp_path / 'clean'
    sample(source)
    extract(source, archive)
    dest = tmp_path / 'monitor.db'
    store = Store(dest)
    with closing(sqlite3.connect(archive / 'jobs.sqlite3')) as db, db:
        db.execute("UPDATE jobs SET status='queued' WHERE sequence=-1")
    with pytest.raises(ValueError):
        apply(archive, dest, tmp_path / 'backup.db')
    assert store.sync_status()['imported'] == 0
    with pytest.raises((sqlite3.DatabaseError, ValueError)):
        apply(archive, source / 'scheduler.sqlite3', tmp_path / 'backup2.db')
