"""Only synthetic media, sent through an isolated Unix worker or a temporary local server."""
import io
from pathlib import Path
import re
import shutil
import subprocess
import sys
import wave

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image, PngImagePlugin

from deploy import canvas_media as worker
from monitor import canvas_media as proxy


def sample_image(width=12, height=5):
    data = io.BytesIO()
    info = PngImagePlugin.PngInfo()
    info.add_text('comment','synthetic-marker')
    Image.new('RGB',(width,height),'red').save(data,format='PNG',pnginfo=info)
    return data.getvalue()


def sample_audio():
    data = io.BytesIO()
    with wave.open(data,'wb') as stream:
        stream.setparams((1,2,16000,0,'NONE',''))
        stream.writeframes(b'\x00'*32000)
    return data.getvalue()


def sample_video(binary):
    return subprocess.run([binary,'-nostdin','-v','error','-f','lavfi','-i','color=size=64x48:d=1:r=8',
                           '-c:v','libx264','-threads','1','-f','mp4','-movflags','frag_keyframe+empty_moov',
                           '-metadata','comment=synthetic-marker','pipe:1'],stdout=subprocess.PIPE,check=True).stdout


async def send(client, data, name, folder='', kind='input', route='image'):
    form = aiohttp.FormData()
    form.add_field('image',data,filename=name,content_type='application/octet-stream')
    form.add_field('type',kind)
    if folder:
        form.add_field('subfolder',folder)
    return await client.post('/api/upload/'+route,data=form)


async def exercise(client, ffmpeg):
    for data in (b'bad',sample_image(5761),sample_image(4097,4096)):
        failure=await send(client,data,'sample.png')
        assert failure.status==400
        assert failure.headers.get('X-AM-Image-Error')==(None if data==b'bad' else 'dimensions')
        assert (await failure.json())['error']==('media_request_failed' if data==b'bad' else 'image_dimensions')
    raw=io.BytesIO()
    large=Image.new('RGBA',(2048,1024),(31,2,255,197))
    large.save(raw,format='PNG',compress_level=0)
    assert raw.tell()>4<<20
    uploaded=await send(client,raw.getvalue(),'large.png')
    assert uploaded.status==200
    saved=await client.get('/api/view',params=dict(filename=(await uploaded.json())['name'],type='input'))
    with Image.open(io.BytesIO(await saved.read())) as decoded:
        assert decoded.size==large.size and decoded.tobytes()==large.tobytes()
    resized=await send(client,sample_image(5760,256),'wide.png')
    assert resized.status==200
    name=(await resized.json())['name']
    image=await client.get('/api/view',params=dict(filename=name,type='input'))
    with Image.open(io.BytesIO(await image.read())) as decoded:
        assert decoded.size==(5760,256)
    for data, name, canonical, mime, route in (
            (sample_image(),'sample.png','png','image/png','/api/view'),
            (sample_audio(),'audio.wav','wav','audio/wav','/api/vhs/viewaudio'),
            (sample_video(ffmpeg),'clip.mp4','mp4','video/mp4','/api/vhs/viewvideo')):
        result=await send(client,data,name)
        assert result.status==200,(name,result.status)
        item=await result.json()
        assert re.fullmatch('[a-f0-9]{32}\\.'+canonical,item['name'])
        assert item['type']=='input' and item['subfolder']==''
        params=dict(filename=item['name'],type='input')
        assert item['name'] in await (await client.get('/internal/files/input')).json()
        original=await client.get(route,params=params)
        raw=await original.read()
        assert original.status==200 and original.content_type==mime and b'synthetic-marker' not in raw
        tag=original.headers['ETag']
        assert re.fullmatch('"[0-9a-f]{64}"',tag)
        metadata=await client.head('/api/view',params=params)
        assert metadata.content_length==len(raw) and not await metadata.read()
        for byte_range,expected in [('bytes=0-12',raw[:13]),('bytes=-7',raw[-7:]),('bytes=17-',raw[17:])]:
            part=await client.get('/api/view',params=params,headers={'Range':byte_range})
            assert part.headers['ETag']==tag
            assert part.status==206 and part.headers['Content-Range'].endswith('/'+str(len(raw)))
            assert await part.read()==expected
        large=await client.get('/api/view',params=params,headers={'Range':'bytes=999999999-'})
        assert large.status==416 and large.headers['Content-Range']=='bytes */'+str(len(raw))
        if canonical=='mp4':
            stats=await (await client.get('/api/vhs/queryvideo',params=dict(params,select_every_nth=2))).json()
            assert stats['source']['size']==[64,48] and stats['loaded']['frames']==4
    res=await send(client,sample_image(),'data.png','batch/pack/')
    assert res.status==200
    item=await res.json()
    assert item['subfolder']=='batch/pack'
    nested=await client.get('/api/view',params=dict(filename=item['name'],subfolder=item['subfolder'],type='input'))
    assert nested.status==200 and await nested.read()==await (await client.get('/api/view',params=dict(
        filename='batch/pack/'+item['name'],type='input'))).read()


async def media_flow(tmp_path):
    roots={k:tmp_path/k for k in ('input','output','temp')}
    for root in roots.values():root.mkdir()
    async def handle(request):
        assert 'Cookie' not in request.headers and 'Authorization' not in request.headers
        if request.method=='POST':return await worker.upload(request,roots['input'])
        return await worker.view(request,roots)
    app=web.Application(client_max_size=worker.MAX_REQUEST)
    app.router.add_route('*','/{route:.*}',handle)
    runner=web.AppRunner(app)
    await runner.setup()
    sock=str(tmp_path/'worker.sock')
    await web.UnixSite(runner,sock).start()
    policy=dict(web_view=True,web_upload=True)
    try:
        async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=sock)) as session:
            async def gateway(request):
                assert proxy.supports(request)
                return await proxy.forward(request,session,policy)
            app=web.Application(client_max_size=proxy.MAX_REQUEST)
            app.router.add_route('*','/{route:.*}',gateway)
            async with TestClient(TestServer(app)) as client:
                await exercise(client,worker.FFMPEG)
                assert (await send(client,b'not media','clip.mp4')).status==400
                assert (await send(client,sample_image(),'data.png',kind='output')).status==400
                assert (await send(client,sample_image(),'data.png','../elsewhere')).status==403
                out=roots['output']/'2026-12-29'
                out.mkdir()
                (out/'photo.png').write_bytes(sample_image())
                params=dict(type='output',filename='photo.png',subfolder=out.name)
                assert (await client.get('/api/view',params=params)).status==200
                (roots['input']/'link').symlink_to(out,target_is_directory=True)
                (roots['input']/'file.png').symlink_to(out/'photo.png')
                for name in ('../output/2026-12-29/photo.png','/photo.png','file.png','link/photo.png',
                             'http://example.invalid/photo.png','a\\b.png','x.json'):
                    assert (await client.get('/api/view',params=dict(filename=name,type='input'))).status in (403,404)
                assert (await client.get('/api/view',params=dict(params,type='path'))).status==403
                assert (await client.get('/api/view',params=params,headers={'Range':'bytes=0-1,2-3'})).status==416
                policy.update(web_view=False,web_upload=False)
                assert (await client.get('/api/view',params=params)).status==403
                assert (await send(client,sample_image(),'sample.png')).status==403
    finally:
        await runner.cleanup()


if __name__=='__main__':
    import asyncio
    import tempfile
    with tempfile.TemporaryDirectory() as test_root:
        worker.FFMPEG,worker.FFPROBE=shutil.which('ffmpeg'),shutil.which('ffprobe')
        assert worker.FFMPEG and worker.FFPROBE
        asyncio.run(media_flow(Path(test_root)))
    print('media_flow passed')
    sys.exit(0)


import pytest


@pytest.mark.skipif(sys.platform!='linux',reason='114 worker relies on Linux dir_fd and AF_UNIX')
@pytest.mark.asyncio
async def test_media_flow(tmp_path, monkeypatch):
    for tool in ('ffmpeg','ffprobe'):
        binary=shutil.which(tool)
        assert binary,tool
        monkeypatch.setattr(worker,tool.upper(),binary)
    await media_flow(tmp_path)


def test_range_and_relative_directory():
    assert worker.interval('bytes=-9',5)==(0,4)
    for invalid in ('bytes=9-','bytes=1-0','bytes=-','bytes=-0','bytes=1-5,8-12'):
        with pytest.raises(web.HTTPRequestRangeNotSatisfiable):worker.interval(invalid,8)
    for invalid in ('../other','/','a//b','a\\b','a:foo','.','a/.secret'):
        with pytest.raises(web.HTTPForbidden):worker.folders(invalid)
