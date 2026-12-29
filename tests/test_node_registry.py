"""Synthetic registry and administrator session, without a production canvas."""
import json
import sys

import pytest
from aiohttp import web

from monitor import node_registry as registry


def test_public_metadata():
    entry = dict(name='LocalNode',display='本地',category='图像/处理',source='test',mode='cpu',output=True,
                 input={'default':'private'},path='/private/path')
    result = registry.extract({'nodes':[entry,dict(entry,name='API',display='/private/path',
        source='C:\\private',category='../private',mode='gateway')]})
    assert result['nodes'][0] == dict(name='LocalNode',display='本地',category='图像 › 处理',
                                      source='test',mode='cpu',output=True)
    assert result['nodes'][1]['display'] == 'API'
    assert result['nodes'][1]['mode'] == 'gateway'
    assert 'private' not in json.dumps(result)
    modes = ['cpu','provider','gateway','other',None]
    result = registry.extract({'nodes':[dict(entry, name=f'node-{i}', mode=m) for i,m in enumerate(modes)]})
    assert [row['mode'] for row in result['nodes']] == ['cpu','provider','gateway','unknown','unknown']
    assert 'private' not in json.dumps(result)
    legacy = registry.extract({'Old':dict(entry,python_module='custom_nodes.Basic',output_node=True)},True)
    assert legacy['nodes'][0]['mode'] == 'unknown'
    assert legacy['nodes'][0]['source'] == 'Basic'
    assert 'private' not in json.dumps(legacy)
    for invalid in ([],{}, {'nodes':[]},{'nodes':[{'name':'/path'}]}):
        with pytest.raises(ValueError):
            registry.extract(invalid)


@pytest.mark.asyncio
async def test_admin_only(tmp_path,monkeypatch):
    from test_monitor_http import client_for, signin
    client,state,_,password=await client_for(tmp_path)
    async def unavailable():
        raise OSError('private')
    async def synthetic():
        return registry.extract({'nodes':[dict(name='test',mode='cpu')]})
    monkeypatch.setattr(registry,'read_registry',unavailable)
    try:
        for path in ['/nodes?embed=1','/api/nodes','/static/nodes.js','/static/nodes.css']:
            assert (await client.get(path)).status == 401
        assert (await signin(client,state,password)).status == 200
        embedded=await client.get('/nodes?embed=1')
        assert embedded.headers['X-Frame-Options']=='SAMEORIGIN' and '/static/nodes.js' in await embedded.text()
        assert (await client.get('/nodes')).headers['X-Frame-Options']=='DENY'
        assert (await client.get('/static/nodes.js')).status==200
        resp=await client.get('/api/nodes')
        assert resp.status==503 and 'private' not in await resp.text()
        monkeypatch.setattr(registry,'read_registry',synthetic)
        resp=await client.get('/api/nodes')
        assert resp.headers['Cache-Control']=='no-store' and (await resp.json())['nodes'][0]['name']=='test'
    finally:
        await client.close()


@pytest.mark.skipif(sys.platform!='linux',reason='worker socket requires Linux')
@pytest.mark.asyncio
async def test_worker_socket(tmp_path,monkeypatch):
    path=str(tmp_path/'registry.sock')
    monkeypatch.setattr(registry,'SOCKET',path)
    calls=[]
    async def handle(request):
        calls.append(request.path)
        if request.path=='/am114/nodes':
            if len(calls)==1:
                return web.json_response({'nodes':[dict(name='Test',mode='gateway')]})
            raise web.HTTPNotFound()
        return web.json_response({'Legacy':dict(input={'default':'secret'})})
    app=web.Application()
    app.router.add_get('/{path:.*}',handle)
    runner=web.AppRunner(app)
    await runner.setup()
    try:
        await web.UnixSite(runner,path).start()
        assert (await registry.read_registry())['nodes'][0]['mode']=='gateway'
        assert (await registry.read_registry())['legacy'] is True
        assert calls==['/am114/nodes','/am114/nodes','/api/object_info']
    finally:
        await runner.cleanup()
