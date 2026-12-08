"""8191 session -> signed narrow business API, with no monitor-side business writes."""
import asyncio
import hashlib
import json
import sqlite3
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer

from monitor.admin_bridge import AdminBridge, sign, signature
from monitor.upload_storage import read_uploads
from test_monitor_http import client_for, signin
from test_port_upload import make_app, token


def test_crash_between_snapshot_and_commit_and_stale_snapshot_after_success(tmp_path):
    now=time.time()
    row={'upload_id':'test','started_at':now-30,'authenticated_user_id':'a','stage':'receiving','success':None}
    (tmp_path/'uploads-8180.json').write_text(json.dumps({'at':now-20,'active':[row]}))
    rows,partial=read_uploads(tmp_path,now-60,now)
    assert not partial and rows[0]['stage']=='unknown_interrupted' and rows[0]['success'] is None
    with sqlite3.connect(tmp_path/'uploads-8180.sqlite3') as db:
        db.execute('CREATE TABLE uploads(data TEXT,updated REAL,at REAL,owner TEXT)')
        row.update(stage='completed',success=True)
        db.execute('INSERT INTO uploads VALUES(?,?,?,?)',(json.dumps(row),now,now-30,'a'))
    rows,partial=read_uploads(tmp_path,now-60,now)
    assert not partial and rows[0]['stage']=='completed' and rows[0]['success'] is True


@pytest.mark.asyncio
async def test_unified_workbench_signed_writes_uploads_and_readonly_sources(tmp_path):
    client,state,records,password=await client_for(tmp_path)
    records['root']=records.pop('a')
    state.config.users.write_text(json.dumps(records))
    business_root=tmp_path/'business';business_root.mkdir()
    app,access,monitor=make_app(business_root)
    business=TestClient(TestServer(app));await business.start_server()
    state.administration=AdminBridge(business_root/'admin_bridge.key',[business.server.port])
    state.config.upload_dir=business_root/'uploads'
    try:
        for path in ('/administration','/uploads','/api/administration','/api/uploads','/am/access/administration.js'):
            assert (await client.get(path)).status==401
        assert (await signin(client,state,password,'normal')).status==403
        assert (await signin(client,state,password)).status==200
        for path in ('/resources','/administration','/uploads'):
            shell=await client.get(path)
            assert '主导航' in await shell.text()
            assert shell.headers['X-Frame-Options']=='DENY'
            embedded=await client.get(path+'?embed=1')
            assert embedded.status==200 and '/static/embedded.js' in await embedded.text()
            assert embedded.headers['X-Frame-Options']=='SAMEORIGIN'
            assert "frame-ancestors 'self'" in embedded.headers['Content-Security-Policy']
        assert (await client.get('/login?embed=1')).headers['X-Frame-Options']=='DENY'
        for path in ('/administration','/uploads','/am/access/administration.js','/static/workbench.css'):
            assert (await client.get(path)).status==200
        result=await client.get('/api/administration');assert result.status==200
        original_users=state.config.users.read_bytes()
        action={'action':'quota','user_id':'a','max_active_ports':2}
        assert (await client.post('/api/administration',json=action)).status==403
        assert (await signin(client,state,password)).status==200
        response=await client.post('/api/administration',json=action,headers={'Origin':state.config.origin})
        assert response.status==200
        assert (await response.json())['quotas']['a']==2
        assert access.store.overview()['events'][0]['actor']=='root'
        assert state.config.users.read_bytes()==original_users
        await business.post('/upload/image',data=b'monitor-test',headers={'Authorization':'Bearer '+token()})
        await monitor.flush()
        source=business_root/'uploads/uploads-8280.sqlite3'
        digest=hashlib.sha256(source.read_bytes()).hexdigest()
        response=await client.get('/api/uploads');assert response.status==200
        data=await response.json();assert len(data['history'])==1
        row=data['history'][0];assert 'source_ip' not in row and row['success']
        detail=await client.get('/api/uploads',params={'upload_id':row['upload_id']})
        assert detail.status==200 and 'curve' in await detail.json()
        assert hashlib.sha256(source.read_bytes()).hexdigest()==digest
        assert (await client.get('/api/uploads?size_group=bogus')).status==400
        records['root']['admin']=False;state.config.users.write_text(json.dumps(records))
        assert (await client.get('/api/administration')).status==403
    finally:
        await business.close();await client.close()


@pytest.mark.asyncio
async def test_bridge_rejects_forgery_replay_expiry_nonadmin_and_wrong_scope(tmp_path):
    app,access,monitor=make_app(tmp_path)
    client=TestClient(TestServer(app));await client.start_server()
    try:
        key=(tmp_path/'admin_bridge.key').read_bytes()
        action={'action':'quota','user_id':'a','max_active_ports':2}
        data=sign(key,'root',action)
        first=await client.post('/am/admin/bridge',json=data);assert first.status==200
        assert (await client.post('/am/admin/bridge',json=data)).status==403
        data=sign(key,'a',action)
        assert (await client.post('/am/admin/bridge',json=data)).status==403
        data=sign(key,'root',action);data['action']['max_active_ports']=0
        assert (await client.post('/am/admin/bridge',json=data)).status==403
        data=sign(key,'root',{'action':'read'});data.pop('signature');data['at']-=60;data['signature']=signature(key,data)
        assert (await client.post('/am/admin/bridge',json=data)).status==403
        data=sign(key,'root',{'action':'delete_user','user_id':'a'})
        assert (await client.post('/am/admin/bridge',json=data)).status==400
        assert (await client.post('/prompt',json=sign(key,'root',{'action':'read'}))).status==401
        assert access.store.overview()['quotas']['a']==2
    finally: await client.close()
