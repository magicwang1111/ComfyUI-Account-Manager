"""Offline Edge test for the authenticated editor's exact module graph and CSP."""
import io
import json
import os
import subprocess
from unittest.mock import AsyncMock

from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image
from playwright.async_api import async_playwright
import pytest

from deploy import business_nodes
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
    for size in [(80,40),(6400,1600),(5000,5000),(3000,4000),(4096,4096),(3200,160),(1920,1080)]:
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
            if field.filename.startswith('am_'):
                name=f'copy{len(list(tmp_path.glob("copy*.png")))}.png'
                with Image.open(io.BytesIO(sent[field.filename])) as img:
                    img.convert('RGBA').save(tmp_path/name)
                return web.json_response(dict(name=name,type='input',subfolder=''))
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
            assert len(sent)==8 and hits.count(ext.MEDIA_PREFIX+'video/encode.mjs')==1
            for name,expected in [('alpha4096.png',(1024,1024)),('alpha6400.png',(2048,512)),
                    ('alpha5000.png',(1024,1024)),('alpha3000.png',(887,1182)),
                    ('alpha1920.png',(1365,768)),('alpha80.png',(1448,724)),('alpha3200.png',(4578,229))]:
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
            await check_references(page,tmp_path,sent)
            assert not errors
        finally:
            await browser.close()


# Only dimensions and links of the failed workflow are used. No employee media or provider call.
DIMENSIONS = [(1086,1448)]*2 + [(4096,4096),(4096,4095),(1448,1086),(1536,1024)] + [
    (1448,1086)]*3 + [(941,1672),(1254,1254)]
HAPPY = 'HappyWan Preview Reference To Video'


def references(folder):
    graph = {'5':dict(class_type=HAPPY,inputs={})}
    for index,(w,h) in enumerate(DIMENSIONS,1):
        name = f'input{index}.png'
        Image.new('RGBA',(w,h),(27,68,139,119)).save(folder/name)
        key = str(100+index)
        graph[key] = dict(class_type='LoadImage',inputs=dict(image=name))
        graph['5']['inputs'][f'image_{index:02}']=[key,0]
    graph['6']=dict(class_type='PreviewImage',inputs=dict(images=['103',0]))
    return graph


async def check_references(page,folder,sent):
    graph=references(folder)
    async def submit(targets):
        return await page.evaluate("""async data=>{
            const res=await api.fetchApi('/prompt',{method:'POST',body:JSON.stringify(data)});
            return (await res.json()).prompt;
        }""",dict(prompt=graph,partial_execution_targets=targets))
    assert await submit(['6'])==graph and not sent
    result=await submit(['5','6'])
    assert result['103']==graph['103'] and result['6']==graph['6']
    assert len(sent)==11
    total=0
    for link,(w,h) in zip(result['5']['inputs'].values(),DIMENSIONS,strict=True):
        with Image.open(folder/result[link[0]]['inputs']['image']) as img:
            assert 1023**2<=img.width*img.height<=1024**2 and abs(img.width*h-img.height*w)<=max(w,h)/2
            assert img.getpixel((10,10))[3]==119
            total+=img.width*img.height*12
    business_nodes.check_prompt(result,folder,['5','6'])
    assert 131<<20 < total <= 132<<20
    sent.clear()
    assert await submit(['5','6'])==result and not sent
    for count in (50,3):
        graph['5']['inputs']={f'image_{i+1:02}':['103',0] for i in range(count)}
        result=await submit(['5'])
        ids={link[0] for link in result['5']['inputs'].values()}
        assert len(ids)==1
        copy=result[ids.pop()]['inputs']['image']
        with Image.open(folder/copy) as img:
            assert img.width*img.height*12*count<=448<<20
            if count==3:
                assert img.size==(1024,1024)
    assert len(sent)==1
    sent.clear()
    assert await submit(['5'])==result and not sent
    graph['103']['inputs']['image']=copy
    assert await submit(['5'])==graph and not sent


@pytest.mark.asyncio
async def test_114_reference_budget(tmp_path):
    graph=references(tmp_path)
    business_nodes.check_prompt(graph,tmp_path,['6'])
    with pytest.raises(web.HTTPBadRequest) as exc:
        business_nodes.check_prompt(graph,tmp_path,['5'])
    detail=json.loads(exc.value.text)
    assert detail['error']=='reference_budget' and detail['node_id']=='5'
    assert 'input3.png' not in exc.value.text
    response=exc.value
    response.json=AsyncMock(return_value=detail)
    localized=await canvas_114.worker_media_problem(response,graph)
    assert localized.status==400 and '512 MiB' in localized.text and 'input3.png' not in localized.text
    assert json.loads(localized.body)['node_errors']['5']['errors'][0]['type']=='reference_budget'
    response.json=AsyncMock(return_value=dict(detail,field='not_an_image'))
    assert await canvas_114.worker_media_problem(response,graph) is None
    graph['5']['inputs']={'image_01':['103',0],'image_02':['103',0]}
    business_nodes.check_prompt(graph,tmp_path)
    graph['5']['inputs']['image_03']=['103',0]
    with pytest.raises(web.HTTPBadRequest):
        business_nodes.check_prompt(graph,tmp_path)
