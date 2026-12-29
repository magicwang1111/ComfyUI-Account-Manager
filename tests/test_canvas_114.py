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
