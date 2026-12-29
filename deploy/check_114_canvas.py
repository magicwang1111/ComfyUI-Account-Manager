"""Exercise only the temporary acceptance worker, via the same Unix transport as the staff gateway."""
import asyncio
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


async def check():
    connector = aiohttp.UnixConnector(path='/run/am114-canvas-9/editor.sock')
    async with aiohttp.ClientSession(base_url='http://localhost', connector=connector) as web:
        for path in ('/', '/api/features','/api/i18n','/internal/files/input','/api/users','/api/settings','/api/extensions'):
            r = await web.get(path)
            print(path, r.status)
            assert r.status == 200
            await r.read()
        info = await (await web.get('/api/object_info')).json()
        print('available nodes',sorted(info))
        assert len(info)==10
        async with web.ws_connect('/ws') as ws:
            assert (await ws.receive_json(timeout=5))['type']=='status'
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
        r = await web.post('/api/prompt',json={'prompt':graph})
        assert r.status == 200, await r.text()
        pid = (await r.json())['prompt_id']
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
