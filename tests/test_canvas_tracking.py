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
