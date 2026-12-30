import io
import json
import os
import time

import aiohttp
import pytest_asyncio
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
from PIL import Image

from deploy import canvas_media as worker
from monitor import canvas_accounts, canvas_media, local_policy
from monitor.connection_storage import atomic_json
from test_monitor_http import client_for, signin


@pytest_asyncio.fixture
async def panel(tmp_path, monkeypatch):
    monkeypatch.setenv('AM114_POOL', '1')
    monkeypatch.setenv('AM_POLICY_SOCKET', 'test')
    monkeypatch.setattr(canvas_accounts, 'SLOTS', tmp_path/'slots.db')
    config = dict(upload_monitor_enabled=True, upload_min_bytes=1000,
                  upload_slow_bytes_per_second=2000, upload_slow_seconds=10, upload_stall_seconds=15,
                  upload_retention_days=7, upload_keep_curves=True, upload_alerts_enabled=True)
    async def call(path, kind, payload):
        if kind == 'uploads': return [], False
        if kind == 'upload_config': return config
        assert kind == 'policy'
        return dict(config=config, users=[], leases=[], quotas={}, events=[])
    monkeypatch.setattr(local_policy, 'call', call)
    client, state, _, password = await client_for(tmp_path)
    try:
        assert (await signin(client, state, password)).status == 200
        yield client, state, config
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_workspace_activity_and_scoped_disconnect(panel):
    client, state, _ = panel
    now = time.time()
    for uid in ['b', 'c', 'editor:a']:
        canvas_accounts.account(uid, canvas_accounts.SLOTS, (8,))
    with state.security.db(True) as db:
        for uid, port, age, ttl in [('b',443,10,120), ('c',443,450,120), ('b',8180,3,120),
                                    ('editor:a',443,3,-1)]:
            db.execute('INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?,?,?,0)',
                       (uid+str(port),uid,'private',0,'dev','ip',str(port),now-500,now-age,now+ttl))
    result = await (await client.get('/api/administration')).json()
    pool = result['workspace_pool']
    assert pool['ports'] == list(range(8180,8188))
    assert [(r['user_id'],r['port'],r['status']) for r in pool['rows']] == [
        ('b',8187,'online'), ('c',8187,'idle'), ('editor:a',8187,'offline')]
    assert not any(k in json.dumps(pool) for k in ['token','private','b443'])
    async def action(**data):
        return await client.post('/api/administration',json=data,headers={'Origin':state.config.origin})
    assert (await action(action='release',user_id='b',port=8187)).status == 409
    req = dict(action='disconnect_workspace', user_id='b', port=8187, created=now-500)
    assert (await action(**{**req,'port':8186})).status == 409
    assert (await action(**{**req,'created':now-600})).status == 409
    assert (await action(**req)).status == 200
    with state.security.db() as db:
        assert {r[0] for r in db.execute('SELECT id FROM sessions WHERE admin=0')} == {'b8180','c443','editor:a443'}
        assert db.execute("SELECT count(*) FROM events WHERE kind='disconnect_workspace'").fetchone()[0] == 1
    assert canvas_accounts.account('b', canvas_accounts.SLOTS, (8,))[0] == 8


@pytest.mark.asyncio
async def test_upload_through_gateway_and_panel(tmp_path, panel, monkeypatch):
    if os.name == 'nt':
        # The Linux worker uses directory file descriptors. Exercise the full store on Linux.
        monkeypatch.setattr(worker, 'store', lambda *args: dict(name='test.png', type='input', subfolder=''))
    client, state, config = panel
    root = tmp_path/'gateway-uploads'
    from monitor.pool_panel import sync_settings
    await sync_settings(state)
    from monitor.gateway_uploads import GatewayUploads
    meter = GatewayUploads(root)
    await meter.tick()
    media = tmp_path/'media'
    media.mkdir()
    async def receive(request):
        return await worker.upload(request, media)
    app=web.Application()
    app.router.add_post('/api/upload/image',receive)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        class Worker:
            def request(self, method, url, **opts):
                return session.request(method,server.make_url('/api/upload/image'),**opts)
        async def proxy(request):
            async def send():
                return await canvas_media.forward(request,Worker(),{'web_upload':True})
            return await meter.observe(request, 'b', 'normal', 8, send)
        gateway=web.Application()
        gateway.router.add_post('/api/upload/image',proxy)
        async with TestClient(TestServer(gateway)) as staff:
            stream=io.BytesIO()
            Image.new('RGB',(32,32),'green').save(stream,format='PNG')
            for raw,status in ((stream.getvalue(),200),(b'broken',400)):
                form=aiohttp.FormData()
                form.add_field('image',raw,filename='secret-name.png')
                result=await staff.post('/api/upload/image',data=form)
                assert result.status==status
                assert 'X-AM-File-Bytes' not in result.headers
                await result.read()
        await meter.tick()
        data=await (await client.get('/api/uploads?user_id=b&port=8187')).json()
        assert data['overview']['today_files']==1
        assert data['overview']['today_bytes']==len(stream.getvalue())
        assert data['overview']['hour_failed']==1
        assert 'secret-name' not in json.dumps(data)
        row=next(r for r in data['history'] if r['success'])
        assert row['body_bytes']>row['file_bytes'] and row['file_average_bps']>0
        assert row['authenticated_username']=='normal' and row['instance_port']==8187
        assert (await (await client.get('/api/uploads?user_id=c')).json())['history']==[]
        assert (await (await client.get('/api/uploads?port=8180')).json())['history']==[]
        assert (await (await client.get('/api/uploads?upload_id='+row['upload_id'])).json())['curve']
    await meter.close()

@pytest.mark.asyncio
async def test_partial_upload_retries_and_disabled_sampling(panel, monkeypatch):
    from monitor.gateway_uploads import GatewayUploads, UploadStore
    from monitor.pool_panel import sync_settings
    client, state, config = panel
    await sync_settings(state)
    meter = GatewayUploads(state.gateway)
    await meter.tick()
    req = make_mocked_request('POST','/api/upload/video',headers={'Content-Length':'1024'})
    async def send():
        upload = req['gateway_upload']
        async def read():
            yield b'a'*512
            yield b'b'*512
        stream = upload.stream(read())
        assert len(await anext(stream)) == 512
        await meter.tick()
        live = await (await client.get('/api/uploads')).json()
        assert live['active'][0]['body_progress'] == .5 and not live['history']
        assert live['overview']['current_body_bps'] > 0
        assert len(await anext(stream)) == 512
        await meter.tick()
        assert (await (await client.get('/api/uploads')).json())['active'][0]['stage']=='processing'
        upload.accepted(None, {'name':'test.mp4'})
        return web.Response()
    try:
        await meter.observe(req,'b','normal',1,send)
        with monkeypatch.context() as patch:
            def unavailable(*args): raise OSError('test')
            patch.setattr(UploadStore,'persist',unavailable)
            await meter.tick()
            assert meter.failures == 1
        await meter.tick()
        data = await (await client.get('/api/uploads')).json()
        assert not data['active'] and len(data['history'])==1
        assert data['gateway']['unmeasured']==1 and data['history'][0]['file_bytes'] is None
        config['upload_monitor_enabled']=False
        await sync_settings(state)
        await meter.tick()
        async def unobserved(): return web.Response(status=201)
        other=make_mocked_request('POST','/api/upload/audio')
        assert (await meter.observe(other,'c','other',2,unobserved)).status==201
        assert 'gateway_upload' not in other
        atomic_json(state.gateway/'health.json',dict(at=time.time()-30,enabled=False,failures=1,dropped=0))
        partial=await (await client.get('/api/uploads')).json()
        assert partial['partial'] and not partial['gateway']['online']
    finally:
        await meter.close()


def test_shared_panel_release_members():
    from deploy.stage_114_pool import FILES, PORTAL
    assert {'monitor/gateway_uploads.py','monitor/upload_metrics.py','monitor/pool_panel.py',
            'monitor/staff_114.py','monitor/local_policy.py','monitor/policy_service.py','monitor/api.py',
            'account-manager-web/administration.js','account-manager-web/administration.css',
            'account-manager-web/administration.html','deploy/canvas_media.py'} <= set(FILES+PORTAL)
