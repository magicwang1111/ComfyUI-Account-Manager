from contextlib import closing
import json
from types import SimpleNamespace
import uuid

import pytest
from aiohttp import web

from monitor import pool_gateway as pool
from monitor.canvas_tracking import install
from monitor.source import Source
from monitor.store import Store


def test_limit_requires_verified_admin_editor(monkeypatch):
    monkeypatch.setenv('AM_114_EDITOR_ADMIN', 'test-admin')
    auth = SimpleNamespace(store=None, users_db=None)
    def identity(store, users, uid):
        if uid == 'editor:bad':
            raise pool.Denied('account_changed')
        return uid, dict(username='test-admin' if uid == 'editor:a' else 'test', admin=False)
    monkeypatch.setattr(pool.editor_identity, 'editor_record', identity)
    assert pool.admin_limit(auth, 'editor:a')
    assert not pool.admin_limit(auth, 'editor:bad')
    assert not pool.admin_limit(auth, 'editor:other')
    assert not pool.admin_limit(auth, 'test-admin')
    monkeypatch.delenv('AM_114_EDITOR_ADMIN')
    assert not pool.admin_limit(auth, 'editor:a')


@pytest.mark.asyncio
async def test_confirmed_submission_is_handed_off_once_after_restart(tmp_path):
    index = Store(tmp_path/'monitor.sqlite3')
    install(index.path)
    request, posts, sent = {}, [], []
    async def send():
        sent.append(1)
        return web.json_response(dict(prompt_id=request['canvas_prompt_id']))
    async def read(slot, job):
        return dict(status='queued')
    async def post(job, uid, slot, exempt):
        posts.append((job, uid, slot, exempt))
        if len(posts) == 1:
            raise TimeoutError
        return True
    def new():
        return pool.PoolTracker(index.path, None, post=post, read=read)
    assert (await new().submit(request, 'staff', 2, send)).status == 200
    job = request['canvas_prompt_id']
    with closing(index.connect()) as db, db:
        db.execute('UPDATE canvas_pending SET due=0')
    await new().poll()
    await new().poll()
    assert posts == [(job, 'staff', 2, False)] * 2 and len(sent) == 1
    with closing(index.connect()) as db:
        assert db.execute('SELECT COUNT(*) FROM canvas_pending').fetchone()[0] == 0
        assert db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0] == 0


def test_only_same_task_evidence_can_reach_reports(tmp_path):
    job = str(uuid.uuid4())
    fields = dict(job=job, node_type='HappyWan Preview Reference To Video', node_id='23', error_code='result')
    row = dict(status='failed', prompt_id=job, ingress_port=443, request_source='web', history_check=False,
               diagnostic_error='pool.v1 '+json.dumps(dict(fields, private='hidden-sample')))
    other = dict(row, prompt_id='another')
    Source(tmp_path/'unused.sqlite3').diagnose_rows([row, other])
    assert row['diagnostic']['node_id'] == '23' and row['diagnostic']['error_code'] == 'result'
    assert row['diagnostic']['node_type'] == fields['node_type']
    assert 'hidden-sample' not in str(row['diagnostic'])
    assert other['diagnostic']['node_id'] is None
