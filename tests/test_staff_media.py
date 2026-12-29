"""Offline Edge test for the authenticated editor's exact module graph and CSP."""
import io
import json
import os
import subprocess

from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image
from playwright.async_api import async_playwright
import pytest

from monitor import canvas_extensions as ext, canvas_114, staff_114


def test_public_modules_and_worker_scope():
    assert ext.UPLOAD in ext.extension_paths()
    for filename in ext.ASSETS:
        response = ext.static(ext.MEDIA_PREFIX+filename)
        assert response.headers['Content-Type'] == ext.MIME[response._path.suffix]
        assert response._path.is_file()
    for filename in ('../config.json','js/logout.js','js/apiApplication.js','js/autoRefresh.js'):
        with pytest.raises(web.HTTPNotFound):
            ext.static(ext.MEDIA_PREFIX+filename)
    for path in ['/', '/login', '/api/prompt', ext.UPLOAD, *ext.WORKERS]:
        csp = staff_114.editor_headers(web.Response(), path, True).headers['Content-Security-Policy']
        assert "'unsafe-eval'" not in csp
        assert ("'wasm-unsafe-eval'" in csp) == (path == '/' or path in ext.WORKERS)


@pytest.mark.asyncio
async def test_114_browser_upload_and_reuse(tmp_path):
    sent, hits = {}, []
    source = tmp_path/'source.mov'
    subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=s=1280x720:r=30',
        '-t','1','-c:v','libx264','-preset','ultrafast',str(source)], check=True)
    for size in [(80,40),(6400,1600),(5000,5000)]:
        Image.new('RGBA',size,(60,137,219,119)).save(tmp_path/f'alpha{size[0]}.png')
    scripts = {'/scripts/app.js': 'export const app={registerExtension:e=>e.setup()}',
        '/scripts/api.js': 'export const api=window.api={fetchApi:(path,o)=>fetch("/api"+path,o)}'}

    async def routes(req):
        path = req.path
        hits.append(path)
        if path == '/':
            response=web.Response(text='<input type=file><script type=module src="'+ext.UPLOAD+'"></script>', content_type='text/html')
        elif path in scripts:
            response=web.Response(text=scripts[path],content_type='application/javascript')
        elif path=='/am/uploads/limits':
            response=await canvas_114.dispatch(req,None,{'web_upload':True},None,business=True)
        elif path in ('/api/upload/image','/api/upload/video'):
            field=(await req.post())['image']
            sent[field.filename]=field.file.read()
            response=web.json_response(dict(name=field.filename,type='input',subfolder=''))
        elif path=='/api/view':
            name=req.query['filename']
            response=web.FileResponse(tmp_path/name)
        elif path=='/api/prompt':
            response=web.json_response(await req.json())
        else:
            response=ext.static(path)
            if response is None:
                raise web.HTTPNotFound()
        return staff_114.editor_headers(response,path,True)

    app=web.Application(client_max_size=16<<20)
    app.router.add_route('*','/{path:.*}',routes)
    async with TestServer(app) as server, async_playwright() as pw:
        browser=await pw.chromium.launch(channel=os.getenv('AM_BROWSER_CHANNEL','msedge'))
        try:
            page=await browser.new_page()
            errors=[]
            page.on('pageerror',lambda error:errors.append(str(error)[:140]))
            await page.goto(str(server.make_url('/')))
            for path in [*sorted(tmp_path.glob('*.png')),source]:
                await page.set_input_files('input',path)
                status=await page.evaluate('''async()=>{
                    const body=new FormData();body.append('image',document.querySelector('input').files[0]);
                    return (await window.api.fetchApi('/upload/image',{method:'POST',body})).status;
                }''')
                assert status==200, (errors,hits)
            assert not errors and '/am/uploads/authorize' not in hits
            assert len(sent)==4 and hits.count(ext.MEDIA_PREFIX+'video/encode.mjs')==1
            for name,expected in [('alpha80.png',(512,256)),('alpha6400.png',(5760,1440)),('alpha5000.png',(4096,4096))]:
                with Image.open(io.BytesIO(sent[name])) as im:
                    assert im.size==expected and im.getpixel((30,30))[3]==119
            output=tmp_path/'source.mp4'
            output.write_bytes(sent[output.name])
            stream=json.loads(subprocess.check_output(['ffprobe','-v','error','-show_streams','-of','json',str(output)]))['streams'][0]
            assert (stream['width'],stream['height'],stream['r_frame_rate'])==(1024,576,'24/1')
            assert stream['codec_name']=='h264'
            # A normalized input should be revalidated, then reused without another upload.
            sent.clear()
            for _ in range(2):
                graph=await page.evaluate('''async()=>{
                    const prompt={1:{class_type:'LoadVideo',inputs:{file:'source.mp4'}}};
                    return (await (await api.fetchApi('/prompt',{method:'POST',body:JSON.stringify({prompt})})).json()).prompt;
                }''')
                assert graph['1']['inputs']['file']=='source.mp4'
            assert not sent and hits.count('/api/view')>=2 and not errors
            assert ext.MEDIA_PREFIX+'video/MediaInfoModule.wasm' in hits
            assert ext.MEDIA_PREFIX+'video/ffmpeg-core.wasm' in hits
        finally:
            await browser.close()
