import json
import os
import secrets
import sys
import tempfile
import types
from pathlib import Path

import pytest
from aiohttp import web
from monitor import local_policy, policy_service
from test_monitor_http import client_for, signin


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='SO_PEERCRED')
@pytest.mark.asyncio
async def test_split_workbench(tmp_path, monkeypatch):
    namespace = types.ModuleType('am_runtime')
    namespace.__path__ = [str(Path(__file__).parents[1])]
    monkeypatch.setitem(sys.modules, 'am_runtime', namespace)
    utils = types.ModuleType('am_runtime.utils')
    utils.__path__ = [str(Path(__file__).parents[1]/'utils')]
    monkeypatch.setitem(sys.modules, 'am_runtime.utils', utils)
    from am_runtime.utils.port_leases import PortLeases
    from am_runtime.utils.scheduler_store import SchedulerStore
    from am_runtime.utils.direct_gate import ResourceGate
    root = tmp_path/'workers'
    leases = PortLeases(root/'leases.sqlite3')
    leases.initialize()
    queue = SchedulerStore(root/'jobs/scheduler.sqlite3')
    ResourceGate(leases, queue, root).initialize()
    (root/'jobs/upload-monitor').mkdir()
    server = web.AppRunner(policy_service.application(root, {}, os.getuid()))
    await server.setup()
    with tempfile.TemporaryDirectory(dir='/tmp') as folder:
        sock = folder+'/control'
        await web.UnixSite(server, sock).start()
        monkeypatch.setenv('AM_POLICY_SOCKET',sock)
        client,state,_,password = await client_for(tmp_path)
        try:
            assert (await client.get('/api/administration')).status == 401
            assert (await signin(client,state,password)).status == 200
            for url in ['/accounts?embed=1','/uploads?embed=1','/administration?embed=1',
                        '/administration?embed=1&tab=direct','/api/uploads','/api/connections',
                        '/api/connections/history','/am/access/administration.css','/am/access/administration.js']:
                assert (await client.get(url)).status == 200, url
            async def send(action, status=200, **kwargs):
                r=await client.post('/api/administration',json=dict(action=action,**kwargs),headers={'Origin':state.config.origin})
                assert r.status == status
                if status==200:
                    return await r.json()
            secret = secrets.token_hex(15)
            transport = local_policy.call
            async def checked(path,kind,payload):
                assert secret not in json.dumps(payload) and 'password' not in json.dumps(payload)
                return await transport(path,kind,payload)
            monkeypatch.setattr(local_policy,'call',checked)
            data=await send('create_user',username='testuser',password=secret)
            assert data['direct']['config'] and data['scheduler_defaults']
            uid=next(r['id'] for r in data['users'] if r['username']=='testuser')
            assert (await send('quota',user_id=uid,max_active_ports=2))['quotas'][uid]==2
            await send('concurrency',user_id=uid,limit=3)
            assert queue.user_limits()[uid]==3
            assert (await send('direct',config={'enabled':0}))['direct']['config']['enabled']==0
            await send('reset_password',user_id=uid,password=secrets.token_hex(14))
            await send('delete_user',400,user_id='a',username='admin')
            await send('remove_limits',400,user_id=uid)
            await send('delete_user',user_id=uid,username='testuser')
            assert uid not in queue.user_limits() and uid not in leases.overview()['quotas']
        finally:
            await client.close()
            await server.cleanup()
