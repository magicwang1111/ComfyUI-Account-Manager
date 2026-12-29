"""Exercise only the temporary acceptance worker, via the same Unix transport as the staff gateway."""
import asyncio
import sys
from pathlib import Path
import re
import struct
import zlib

import aiohttp


def image(width):
    def chunk(tag, body):
        return struct.pack('>I',len(body))+tag+body+struct.pack('>I',zlib.crc32(tag+body))
    return (b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',width,5,8,2,0,0,0))
            +chunk(b'tEXt',b'label\x00synthetic-marker')
            +chunk(b'IDAT',zlib.compress((b'\0'+b'\xff\x00\x00'*width)*5))+chunk(b'IEND',b''))


SOCKET = Path('/run/am114-canvas-9/editor.sock')


async def check():
    if not sys.argv[1:]:
        return await exercise('http://localhost', aiohttp.UnixConnector(path=str(SOCKET)))
    if sys.argv[1:] not in (['--dispatch'],['--business']):
        raise SystemExit('Use no arguments for the worker or --dispatch for the isolated gateway test')
    from aiohttp import web as aw
    from aiohttp.test_utils import TestServer
    from monitor.canvas_114 import dispatch
    business = sys.argv[1:] == ['--business']

    async def handler(request):
        request['security'] = {'origin':'https://example.invalid'}
        policy = dict(web_submit=True, web_upload=True, web_view=True, web_history=True)
        return await dispatch(request, SOCKET, policy, lambda: True, business=business, workspace='8'*32 if business else None)
    app = aw.Application(client_max_size=(4<<20)+16384)
    app.router.add_route('*','/{path:.*}',handler)
    server = TestServer(app)
    await server.start_server()
    try:
        await exercise(str(server.make_url('/')))
    finally:
        await server.close()


async def exercise(url, connector=None):
    async with aiohttp.ClientSession(base_url=url, connector=connector, headers={'Origin':'https://example.invalid'}) as web:
        for path in ('/', '/api/features','/api/i18n','/internal/files/input','/api/users','/api/settings','/api/extensions','/api/default_workflow','/api/system_stats','/api/jobs'):
            r = await web.get(path)
            print(path, r.status)
            assert r.status == 200
            await r.read()
        html = await (await web.get('/')).text()
        for asset in set(re.findall(r'(?:href|src)="([^"?#]+)',html)):
            if asset.startswith(('http','data:')):
                continue
            asset='/'+asset.removeprefix('./').lstrip('/')
            r = await web.get(asset)
            print('asset',asset,r.status)
            assert r.status == 200
            await r.read()
        info = await (await web.get('/api/object_info')).json()
        print('available nodes',len(info))
        if sys.argv[1:] == ['--business']:
            assert len(info) >= 150 and 'LoadVideo' in info
            assert list(await (await web.get('/api/object_info/LoadImage')).json()) == ['LoadImage']
            for path in await (await web.get('/api/extensions')).json():
                js = await web.get(path)
                assert js.status == 200 and await js.read(), path
            for path in ('/api/magicwrapper/prompts',):
                assert (await web.get(path)).status == 200
            r = await web.post('/api/media-input/preflight',json={'prompt':{
                '1':{'class_type':'CR Text','inputs':{'text':'test'}}}})
            assert r.status == 200 and 'items' in await r.json(), r.status
            assert (await web.get('/am114/nodes')).status == 404
        else:
            assert len(info)==10

        for raw, status in [(b'not an image',400),(image(2049),400),(image(12),200)]:
            form = aiohttp.FormData()
            form.add_field('image',raw,filename='sample.png',content_type='image/png')
            response = await web.post('/api/upload/image',data=form)
            assert response.status == status, response.status
        upload = await response.json()
        assert re.fullmatch('[a-f0-9]{32}.png',upload['name'])
        png = await (await web.get('/api/view',params={'filename':upload['name'],'type':'input'})).read()
        assert png.startswith(b'\x89PNG') and b'synthetic-marker' not in png
        graph = {
            '1':dict(class_type='EmptyImage',inputs=dict(width=64,height=48,batch_size=1,color=0xFF0000)),
            '2':dict(class_type='ImagePass',inputs=dict(image=['1',0])),
            '3':dict(class_type='PreviewImage',inputs=dict(images=['2',0])),
            '4':dict(class_type='LoadImage',inputs=dict(image=upload['name'])),
            '5':dict(class_type='ImageInvert',inputs=dict(image=['4',0])),
            '6':dict(class_type='SaveImage',inputs=dict(images=['5',0],filename_prefix='proof')),
        }
        ws = await web.ws_connect('/ws?clientId=local9')
        assert (await ws.receive_json(timeout=5))['type']=='status'
        await ws.send_json({'type':'feature_flags','data':{}})
        r = await web.post('/api/prompt',json={'client_id':'local9', 'prompt':graph})
        assert r.status == 200, await r.text()
        pid = (await r.json())['prompt_id']
        for _ in range(40):
            msg=await ws.receive_json(timeout=8)
            print(msg['type'])
            if msg['type']=='execution_success' and msg['data'].get('prompt_id') == pid:
                break
        else:
            raise AssertionError('Missing execution_success event')
        await ws.close()
        for _ in range(120):
            await asyncio.sleep(.25)
            result = await (await web.get('/api/history/'+pid)).json()
            if pid in result:
                break
        assert result[pid]['status']['status_str']=='success'
        for node,size in [('3',(64,48)),('6',(12,5))]:
            params = result[pid]['outputs'][node]['images'][0]
            png = await (await web.get('/api/view',params={k:params[k] for k in ('filename','subfolder','type')})).read()
            assert png.startswith(b'\x89PNG') and struct.unpack('>II',png[16:24])==size
        print('Unix HTTP, WS, upload sanitization and two CPU images OK')


asyncio.run(check())
