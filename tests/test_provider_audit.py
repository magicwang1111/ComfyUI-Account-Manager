import asyncio
import json
import time
import uuid
from contextlib import closing
from pathlib import Path

import httpx
import pytest
from monitor.source import Source

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def modules(monkeypatch):
    for folder in ['deploy','utils','monitor']:
        monkeypatch.syspath_prepend(str(ROOT/folder))
    import provider_audit as adapter
    import provider_audit_writer as writer
    return adapter, writer


def test_private_audit(modules,tmp_path,monkeypatch):
    adapter, w = modules
    db = tmp_path/'jobs.sqlite3'
    store = w.SchedulerStore(str(db))
    job = str(uuid.uuid4())
    store.enqueue((0,job,{}, {},[],{}),'alice',443)
    with closing(store._connect()) as conn:
        conn.execute("UPDATE scheduler_jobs SET status='running',worker_port=8181,started_at=?",(time.time()-1,))
    rec = w.DedupingRecorder(store)
    rows = []
    a = adapter.api_audit
    for obj,field in [(httpx.Client,'send'),(httpx.AsyncClient,'send'),(a,'_installed'),(a,'_recorder'),(a,'_projection'),(a,'_observer')]:
        monkeypatch.setattr(obj,field,getattr(obj,field))
    import requests
    monkeypatch.setattr(requests.Session,'request',requests.Session.request)
    a.install_api_audit(lambda **kw: rows.append(kw),projection=adapter.project)
    url='https://private.example/tasks/123?signature=hidden'
    def reply(req):
        if req.method=='GET':
            return httpx.Response(200,json={'data':{'task_id':'123','task_status':'running'}})
        return httpx.Response(429,json={'code':1101,'message':'private prompt hidden','request_id':'req-123'})
    with a.attribute_to(job):
        with httpx.Client(transport=httpx.MockTransport(reply)) as client:
            client.get(url);client.get(url)
            client.send(httpx.Request('POST',url,headers={'Authorization':'Bearer hidden'},json={'prompt':'hidden'}))
        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
                await client.post(url)
        asyncio.run(run())
    assert len(rows)==4 and 'hidden' not in str(rows) and 'private' not in str(rows)
    for row in rows:
        row.update(uid=123,node='4',node_type='Kling')
        with pytest.raises(ValueError):
            w.ingest(rec,{123:8182},'kling',row)
        w.ingest(rec,{123:8181},'kling',row)
    assert Source(db).provider_audit(job,'bob') == []
    logs = Source(db).provider_audit(job,'alice')
    assert len(logs)==3 and logs[-1]['repeats']==1 and logs[-1]['task_id']=='123'
    assert logs[0]['code']=='1101' and logs[0]['request_id']=='req-123' and logs[0]['reason']=='账户欠费'


@pytest.mark.parametrize('provider,payload,expected',[
    ('wan',{'error_code':'InvalidParameter','mr_req_id':'r1'},'InvalidParameter'),
    ('kling',{'code':1301},'1301'),('llm',{'error':{'code':'invalid_argument'}},'invalid_argument'),
    ('seedance',{'error':{'code':'InvalidParameter.TaskTypeConstraint'}},'InvalidParameter.TaskTypeConstraint'),
    ('dream',{'error':{'code':'BadImage'}},'BadImage'),('banana',{'error':{'code':400}},'400'),
    ('gpt',{'error':{'code':'content_policy_violation'}},'content_policy_violation')])
def test_shapes(modules,provider,payload,expected):
    adapter,w = modules
    req=httpx.Request('POST','https://example.org')
    response=httpx.Response(400,json=payload)
    row=adapter.project(req,response,None,False)
    assert w.evidence(dict(row['detail'],provider=provider))['code']==expected
    assert 'code' not in adapter.project(req,response,None,True)['detail']


def test_home_audit_across_resume(modules, tmp_path):
    adapter, w = modules
    path = tmp_path/'pool.sqlite3'
    store = w.SchedulerStore(str(path))
    job = str(uuid.uuid4())
    item = (0,job,{}, {'home':4},[],{})
    store.enqueue(item,'alice',443,resource_class='api',request_source='web')
    rec = w.DedupingRecorder(store)
    now = time.time()
    event = dict(prompt_id=job, uid=123, recorded_at=now, node='11', node_type='ComfyUI-LLM Gemini',
                 **adapter.project(httpx.Request('POST','https://example.invalid'),
                                   httpx.Response(400,json={'error':{'code':400,'message':'private text'},
                                                           'request_id':'rid-11'}), None, False))
    def submit(port, **changes):
        w.ingest(rec,{123:port},'llm',dict(event,**changes))
    def reject(port, **changes):
        with pytest.raises(ValueError):
            submit(port,**changes)
    with closing(store._connect()) as db:
        db.execute("UPDATE scheduler_jobs SET status='running',worker_port=8187,started_at=?",(now-10,))
        reject(8187)
        reject(8183)
        db.execute("UPDATE scheduler_jobs SET status='waiting',wait_round=1")
        reject(8187)
        reject(8183,recorded_at=now-11)
        reject(8183,uid=999)
        reject(8183,prompt_id=str(uuid.uuid4()))
        submit(8183)
        assert store.resume(job, expected_round=1)
        submit(8183,node_type='ComfyUI-LLM Qwen Agent')
        db.execute("UPDATE scheduler_jobs SET status='running',worker_port=8181")
        reject(8181)
        submit(8183,node_type='ComfyUI-LLM Agent SDK')
        db.execute("UPDATE scheduler_jobs SET status='failed',finished_at=?",(now+1,))
        submit(8183,node_type='ComfyUI-LLM Gemini 4 Agent')
        reject(8183,recorded_at=now+2)
        reject(8181)
        for slot in (None, True, '4', 4.0, 0, 9):
            db.execute('UPDATE scheduler_jobs SET payload=?',(json.dumps([0,job,{},dict(home=slot),[],{}]),))
            reject(8183)
            reject(8181)
        db.execute('UPDATE scheduler_jobs SET payload=?',(json.dumps([0,'wrong',{},dict(home=4),[],{}]),))
        reject(8183)
    rows = Source(path).provider_audit(job,'alice')
    assert len(rows)==4 and 'private text' not in str(rows)
    assert all(r['http']==400 and r['code']=='400' and r['request_id']=='rid-11' for r in rows)
    assert not Source(path).provider_audit(job,'bob')
