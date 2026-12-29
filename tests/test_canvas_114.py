import concurrent.futures
from aiohttp import web
from aiohttp.test_utils import TestServer,TestClient
import pytest
from monitor import canvas_114 as canvas


def test_one_editor_per_user(tmp_path):
    path = tmp_path/'slots.db'
    with concurrent.futures.ThreadPoolExecutor(6) as workers:
        results = list(workers.map(lambda uid: canvas.assign(uid,path),list('abcdefghijkl')))
    assert results.count(1) == 1
    assert results.count(None) == 11
    uid = 'abcdefghijkl'[results.index(1)]
    assert canvas.assign(uid,path) == 1
    assert canvas.assign('new',path) is None
    assert canvas.assign('new',path,(1,2)) == 2
    assert canvas.assign('new',path) is None


@pytest.mark.asyncio
async def test_denied_before_forwarding():
    async def handle(request):
        request['security'] = {'origin':'https://localhost'}
        return await canvas.dispatch(request,'not-a-worker',dict(web_view=True,web_submit=True,web_history=False,web_upload=False),None)
    app = web.Application()
    app.router.add_route('*','/{p:.*}',handle)
    async with TestClient(TestServer(app)) as client:
        for url in ('/api/jobs','/api/view?filename=bad.jpg','/api/view?filename=a/b.png', '/ws'):
            assert (await client.get(url)).status == 403
        assert (await client.post('/api/prompt',json={'prompt':{}})).status == 400
        assert (await client.post('/api/upload/image')).status == 403
        assert (await client.get('/api/administration')).status == 404
        assert (await client.get('/api/default_workflow')).status == 200

@pytest.mark.asyncio
async def test_media_errors_are_localized(monkeypatch,tmp_path):
    import json
    from contextlib import asynccontextmanager
    from deploy.business_nodes import check_prompt
    from aiohttp.test_utils import make_mocked_request
    from unittest.mock import AsyncMock

    class MockSession:
        async def __aenter__(self):
            return self
        async def __aexit__(self,*args):
            pass
        @asynccontextmanager
        async def request(self,method,url,**options):
            with pytest.raises(web.HTTPBadRequest) as exc:
                check_prompt(options['json']['prompt'],tmp_path)
            response=exc.value
            response.json=AsyncMock(return_value=json.loads(response.text))
            yield response

    monkeypatch.setattr(canvas,'worker_session',lambda sock:MockSession())
    for name,key,value,expected in [
        ('LoadVideo','file','','file'),('LoadAudio','audio','private.mp3','audio'),
        ('LoadImage','image','../private.png','image'),
        ('MediaInput.Files','manifest',json.dumps({'version':1,'items':[{'kind':'image','file':'private.png'}]}),'manifest.items[0].file')]:
        request=make_mocked_request('POST','/api/prompt',headers={'Content-Type':'application/json','Content-Length':'100'})
        request._read_bytes=json.dumps({'prompt':{'23:7':{'class_type':name,'inputs':{key:value}}}}).encode()
        result=await canvas.dispatch(request,'test',dict(web_submit=True),None,business=True)
        payload=json.loads(result.body)
        assert result.status==400 and 'private' not in result.text
        assert '23:7' in payload['error']['message'] and expected in payload['error']['message']
        assert payload['node_errors']['23:7']['errors'][0]['extra_info']['input_name']==expected
