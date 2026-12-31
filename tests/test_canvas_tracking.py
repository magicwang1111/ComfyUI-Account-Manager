"""Offline status projection, restart, scheduler coexistence and rollback."""
from contextlib import closing
import json
import sqlite3
import time
from types import SimpleNamespace
import uuid

from aiohttp import web
import pytest

from deploy.canvas_114 import job_status
from monitor.canvas_tracking import Tracker, install, rollback, include_canvas
from monitor.collector import Collector
from monitor.config import Config
from monitor.reports import Reports
from monitor.source import Source
from monitor.store import Store, SyncEngine
from test_monitor_sync import make_source,insert_job


@pytest.fixture
def index(tmp_path):
    store=Store(tmp_path/'monitor.sqlite3')
    install(store.path)
    return store


def test_worker_projection():
    key=str(uuid.uuid4())
    task=(0,key,{'prompt':'private'})
    item=dict(prompt=task,outputs={'private':True},status=dict(status_str='error',messages=[
        ['execution_start',{'timestamp':1200}],['execution_interrupted',{'timestamp':2000,'exception':'private'}]]))
    queue=SimpleNamespace(get_current_queue_volatile=lambda:([task],[]),
        get_history=lambda prompt_id,map_function:{prompt_id:map_function(item)})
    assert job_status(queue,key)==dict(id=key,status='cancelled',start_ms=1200,end_ms=2000)
    queue.get_history=lambda **kwargs:{}
    assert job_status(queue,key)==dict(id=key,status='running')
    queue.get_current_queue_volatile=lambda:([],[task])
    assert job_status(queue,key)==dict(id=key,status='queued')
    assert job_status(queue,str(uuid.uuid4()))['status']=='missing'
    with pytest.raises(web.HTTPBadRequest):
        job_status(queue,'invalid')


@pytest.mark.asyncio
async def test_end_to_end(index,tmp_path):
    path=tmp_path/'source.db'
    make_source(path)
    insert_job(path,'scheduler-job')
    source=Source(path)
    sync=SyncEngine(source,index)
    assert sync.tick()['ok']
    reports=Reports(index)
    request={'payload':'private'}
    async def send():
        return web.json_response({'prompt_id':request['canvas_prompt_id'],'node_errors':{'private':'private'}})
    tracker=Tracker(index.path)
    assert (await tracker.submit(request,'employee',3,send)).status==200
    key=request['canvas_prompt_id']
    job=reports.job(key,{})
    assert job['status']=='queued' and job['owner_id']=='employee' and job['ingress_port']==443
    assert job['worker_port'] is None and job['request_source']=='web'
    start=int(job['submitted_at']*1000)+5
    tracker.update(key,dict(status='running'),time.time())
    assert sync.tick()['ok']
    active=reports.job(key,{})
    assert active['status']=='running' and not active['source_missing']
    config=Config(path,tmp_path/'users',index.path,demo=True,ports=[])
    snap=Collector(source,config).sample()
    assert snap['counts']['running']==1 and snap['counts']['completed']==1
    assert snap['active_jobs'][0]['prompt_id']==key
    with pytest.raises(ValueError):
        rollback(index.path)
    async def read(slot,prompt_id):
        assert slot==3 and prompt_id==key
        return dict(status='completed',start_ms=start,end_ms=start+100,outputs=['private'])
    with closing(index.connect()) as db,db:
        db.execute('UPDATE canvas_pending SET due=0')
    # Reconstruct after a service restart; do not resubmit anything.
    await Tracker(index.path,read=read).poll()
    tracker.update(key,dict(status='running'),time.time())
    assert sync.tick()['ok']
    final=reports.job(key,{})
    assert final['status']=='completed' and final['started_at']==start/1000
    assert final['finished_at']==(start+100)/1000 and not final['source_missing']
    assert reports.jobs({'owner_id':'employee'}, {})['total']==1
    with closing(index.connect()) as db:
        assert 'private' not in '\n'.join(db.iterdump())
    rollback(index.path)
    assert not reports.job(key,{}) and reports.job('scheduler-job',{})


@pytest.mark.asyncio
async def test_refusal_timeout_and_late_correction(index):
    tracker=Tracker(index.path)
    request={}
    async def denied():
        raise web.HTTPBadRequest()
    with pytest.raises(web.HTTPBadRequest):
        await tracker.submit(request,'employee',1,denied)
    assert not tracker.due()
    async def timeout():
        raise web.HTTPServiceUnavailable()
    with pytest.raises(web.HTTPServiceUnavailable):
        await tracker.submit(request,'employee',1,timeout)
    key=request['canvas_prompt_id']
    now=time.time()
    assert not Reports(index).job(key,{})
    tracker.update(key,dict(status='queued'),now)
    tracker.update(key,None,now+10)
    tracker.update(key,None,now+200)
    assert Reports(index).job(key,{})['status']=='worker_lost'
    tracker.update(key,dict(status='failed',exception_message='private'),now+210)
    job=Reports(index).job(key,{})
    assert job['status']=='failed' and not job['error_message'] and 'private' not in json.dumps(job)
    assert job['diagnostic_source']=='canvas.1.status'
    with closing(index.connect()) as db:
        assert not db.execute('SELECT 1 FROM canvas_pending').fetchall()


@pytest.mark.parametrize('code,reason', [
    ('dns','connection_failed'), ('tls','connection_failed'), ('network','connection_failed'),
    ('timeout','network_timeout'), ('auth','api_auth'), ('permission','api_auth'),
    ('quota','api_quota'), ('rate','api_rate_limit'), ('request','workflow_parameters'),
    ('media','workflow_parameters'), ('response','service_error'), ('result','service_error'),
    ('upload','service_error'), ('setup','service_error'), ('unknown','unknown'),
])
def test_failure_report_keeps_only_fixed_fields(index,code,reason):
    key=str(uuid.uuid4())
    tracker=Tracker(index.path)
    tracker.reserve(key,'employee',1)
    kind='ComfyUI-LLM Qwen Agent' if code!='media' else 'HappyWan Preview Reference To Video'
    event=dict(node_id='31:4',node_type=kind,exception_message=f'private [AM114:{code}] private',
               traceback=['private'],current_inputs={'secret':'private'},timestamp=int(time.time()*1000))
    item={'status':{'status_str':'error','messages':[['execution_error',event]]},'outputs':['private']}
    queue=SimpleNamespace(get_current_queue_volatile=lambda:([],[]),
        get_history=lambda prompt_id,map_function:{prompt_id:map_function(item)})
    status=job_status(queue,key)
    assert 'private' not in json.dumps(status) and status['error_code']==code
    assert status['node_id']=='31:4' and status['node_type']==kind
    tracker.update(key,status,time.time())
    job=Reports(index).job(key,{})
    assert job['status']=='failed' and job['reason_code']==reason
    assert job['error_code']==(None if code=='unknown' else code)
    assert '31:4' in job['summary'] and kind in job['summary'] and job['suggestion']
    assert not job['error_message'] and not job['message_state']
    assert Reports(index).jobs({'reason_code':reason},{})['total']==1
    with closing(index.connect()) as db:
        assert 'private' not in '\n'.join(db.iterdump())


def test_unclassified_failure_and_cancelled_do_not_relay_text():
    from deploy.canvas_114 import history_status
    event=dict(node_id=7,node_type='HappyWan Preview Reference To Video',exception_message='private')
    messages=[['execution_error',event]]
    item={'status':{'status_str':'error','messages':messages}}
    assert history_status(item)==dict(status='failed',start_ms=None,end_ms=None,
                                      node_id='7',node_type=event['node_type'])
    for node,text in [('１','[AM114:private]'), ('7/private','[AM114:auth] [AM114:tls]'),
                      (True,{'private':1}), ('123456789','')]:
        event.update(node_id=node,node_type='ComfyUI-LLM private',exception_message=text)
        assert history_status(item)==dict(status='failed',start_ms=None,end_ms=None)
    event.update(node_id='7',node_type='LoadImage',exception_message='[AM114:network]')
    messages.append(['execution_interrupted',{'timestamp':500}])
    assert history_status(item)==dict(status='cancelled',start_ms=None,end_ms=500)


@pytest.mark.asyncio
async def test_monitor_revalidates_worker_reply(monkeypatch,index):
    from contextlib import nullcontext
    from monitor import canvas_tracking as tracking
    key=str(uuid.uuid4())
    payload=dict(id=key,status='failed',node_type='ComfyUI-LLM private',node_id='7:private',
                 error_code=['private'],summary='private',exception_message='private')
    async def body():
        return payload
    response=SimpleNamespace(status=200,content_type='application/json',content_length=200,json=body)
    client=SimpleNamespace(get=lambda *a,**k:nullcontext(response))
    monkeypatch.setattr(tracking.aiohttp,'UnixConnector',lambda **k:None)
    monkeypatch.setattr(tracking.aiohttp,'ClientSession',lambda **k:nullcontext(client))
    result=await tracking.observe(1,key)
    assert 'private' not in json.dumps(result)
    tracker=Tracker(index.path)
    tracker.reserve(key,'employee',1)
    tracker.update(key,payload,time.time())
    job=Reports(index).job(key,{})
    assert job['reason_code']=='unknown' and not job['node_type'] and not job['node_id']
    assert 'private' not in json.dumps(job)
    payload.update(node_id='27',node_type='ComfyUI-LLM Qwen Agent',error_code='dns')
    result=await tracking.observe(1,key)
    assert result['node_id']=='27' and result['node_type']==payload['node_type'] and result['error_code']=='dns'


def test_backup_preserves_wal(tmp_path):
    store=Store(tmp_path/'monitor.db')
    store.keep_open()
    try:
        with closing(store.connect()) as db,db:
            db.execute("INSERT INTO monitor_meta VALUES('baseline','yes')")
        install(store.path)
        install(store.path)
        backup,=tmp_path.glob('*.bak')
        with closing(sqlite3.connect(backup)) as db:
            assert db.execute("SELECT value FROM monitor_meta WHERE key='baseline'").fetchone()==('yes',)
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='canvas_pending'").fetchone()
        rollback(store.path)
        install(store.path)
        assert len(list(tmp_path.glob('*.bak*')))==2
    finally:
        store.close()


def test_failure_statistics_preserve_owner_filter(index):
    from monitor.reports import failure_context
    tracer=Tracker(index.path)
    for owner in ['a','b','a']:
        job=str(uuid.uuid4())
        tracer.reserve(job,owner,1)
        tracer.update(job,dict(status='failed',node_id='1',node_type='Wan 3.0 API Reference To Video',
                               error_code='wantotal'),time.time())
    report=Reports(index).jobs({'owner_id':'a','status':'failed','limit':1},{})
    assert report['total']==2 and len(report['items'])==1
    assert report['failure_groups']==[dict(node_type='Wan 3.0 API Reference To Video',reason_code='workflow_parameters',
                                         error_code='wantotal',failures=2)]
    assert failure_context('wantotal')[1]=='本次节点调用未提交'
    assert failure_context('unconfirmed')[1]=='受理状态不明'
