"""Loopback Chrome integration with the real editor grant middleware."""
import asyncio
import importlib.util
import os
import uuid
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('web_grants', ROOT / 'utils/web_grants.py')
grants = importlib.util.module_from_spec(spec)
spec.loader.exec_module(grants)


async def main():
    server = SimpleNamespace(sockets={})
    writes = []

    @web.middleware
    async def identity(request, handler):
        request['user_id'] = 'demo'
        return await handler(request)

    async def index(request):
        return web.Response(text='<html></html>', content_type='text/html')

    async def scripts(request):
        source = ('export const app={registerExtension:x=>{x.beforeRegisterNodeDef?.(null,{name:"PreviewImage",output_node:true});x.setup()}}' if request.path.endswith('/app.js')
                  else 'export const api=window.api={fetchApi:(url,o)=>fetch(url,o)}')
        return web.Response(text=source, content_type='text/javascript')

    async def socket(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        sid = uuid.uuid4().hex
        server.sockets[sid] = ws
        await ws.send_str(sid)
        await ws.receive()
        server.sockets.pop(sid)
        return ws

    async def sink(request):
        writes.append(request.path)
        return web.json_response({})

    app = web.Application(middlewares=[identity])
    grants.install_web_grants(app, server, 8180, lambda uid: False)
    app.router.add_get('/', index)
    app.router.add_get('/scripts/{name}', scripts)
    app.router.add_get('/ws', socket)
    app.router.add_post('/api/prompt', sink)
    app.router.add_post('/upload/mask', sink)
    app.router.add_static('/', ROOT / 'web')
    async with TestServer(app) as loopback, async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=os.getenv('CHROME_PATH'))
        context = await browser.new_context()
        url = str(loopback.make_url('/'))
        await context.add_cookies([dict(url=url, name='jwt_token', value='test', httpOnly=True)])
        pages = [await context.new_page() for _ in range(2)]
        for index, page in enumerate(pages):
            await page.goto(url)
            await page.evaluate('''async reverse=>{
                window.direct = window.fetch;
                const hooks = ['uploadExperience','apiRecovery','portAccess'];
                if (reverse) hooks.reverse();
                for (const hook of hooks) {
                    await import('/js/' + hook + '.js');
                    if (window.original && window.original !== api.fetchApi) throw Error('wrapper replaced');
                    window.original = api.fetchApi;
                }
                window.ws = new WebSocket('ws://'+location.host+'/ws');
                api.clientId = await new Promise(resolve=>ws.onmessage=e=>resolve(e.data));
            }''', bool(index))
        for page in pages:
            message = await page.evaluate("""async()=>{
                const prompt = {15:{class_type:'LoadImage',inputs:{image:''}},
                    43:{class_type:'BatchImagesNode',inputs:{'images.image0':['15',0]}},
                    44:{class_type:'PreviewImage',inputs:{images:['43',0]}}};
                try { await api.fetchApi('/prompt',{method:'POST',body:JSON.stringify({prompt})}); }
                catch (error) { return error.message; }
            }""")
            assert message == '15 号节点「加载图像」尚未选择图片，请上传或选择图片后再运行。', message
            statuses = await page.evaluate('''async()=>{
                const opt={method:'POST',body:'{}'};
                return [(await direct('/api/prompt',opt)).status,
                    (await api.fetchApi('/api/prompt',opt)).status,
                    await new Promise(resolve=>{const x=new XMLHttpRequest();
                        x.onload=()=>resolve(x.status); x.open('POST','/upload/mask'); x.send(new FormData())})];
            }''')
            assert statuses == [403, 200, 200], statuses
            blocked = await page.evaluate('''async()=>{
                window.dispatchEvent(new CustomEvent('am-port-released'));
                return (await api.fetchApi('/api/prompt', {method:'POST',body:'{}'})).status;
            }''')
            assert blocked == 409
        assert writes == ['/api/prompt', '/upload/mask'] * 2
        await browser.close()


if __name__ == '__main__':
    asyncio.run(main())
