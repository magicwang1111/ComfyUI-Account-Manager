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
    scripts = {'/scripts/app.js': 'export const app={registerExtension:e=>e.setup(),extensionManager:{toast:{add:t=>(window.notes??=[]).push(t)}}}',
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
            if field.filename=='alpha6400.png':
                return web.json_response({'error':'image_dimensions'},status=400,headers={'X-AM-Image-Error':'dimensions'})
            if field.filename=='too-big.png':
                raise web.HTTPRequestEntityTooLarge(max_size=256<<20,actual_size=257<<20)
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
                assert status==(400 if path.name=='alpha6400.png' else 200), (path,status,errors)
                if path!=source:
                    assert sent[path.name]==path.read_bytes()
                    assert '/am/uploads/limits' not in hits
            assert not errors and '/am/uploads/authorize' not in hits
            assert len(sent)==8 and hits.count(ext.MEDIA_PREFIX+'video/encode.mjs')==1
            for path in tmp_path.glob('*.png'):
                with Image.open(io.BytesIO(sent[path.name])) as im:
                    assert im.getpixel((30,30))[3]==119
            await page.set_input_files('input',tmp_path/'alpha80.png')
            status=await page.evaluate("""async()=>{
                const file=document.querySelector('input').files[0], body=new FormData();
                body.append('image',file,'xhr.png');
                const post=()=>new Promise(resolve=>{
                    const xhr=new XMLHttpRequest(); xhr.open('POST','/api/upload/image');
                    xhr.onload=()=>resolve(xhr.status); xhr.send(body);
                });
                const a=await post(); body.set('image',file,'too-big.png');
                const b=await post(); body.set('image',file,'fetch.png');
                const c=await fetch(new Request('/api/upload/image',{method:'POST',body}));
                return [a,b,c.status];
            }""")
            assert status==[200,413,200] and sent['xhr.png']==sent['fetch.png']==sent['alpha80.png']
            notes=await page.evaluate('window.notes.map(note=>note.detail)')
            assert len(notes)==2 and '5760' in notes[0] and '4096' in notes[0] and '256 MiB' in notes[1]
            same=await page.evaluate('''async path=>{
                const {prepareMedia}=await import(path);
                const photo=document.querySelector('input').files[0], body=new FormData();
                body.append('image',photo); body.append('type','input');
                const ready=await prepareMedia(body);
                return ready.get('image')===photo && ready.get('type')==='input';
            }''',ext.MEDIA_PREFIX+'video/prepare.mjs?v=8')
            assert same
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
            hits.clear()
            await check_references(page,tmp_path,sent)
            assert '/api/view' not in hits and '/am/uploads/limits' not in hits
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
    for _ in range(2):
        assert await submit(['5','6'])==graph and not sent
    for count in (50,3,2):
        graph['5']['inputs']={f'image_{i+1:02}':['103',0] for i in range(count)}
        assert await submit(['5'])==graph and not sent
        if count==2:
            business_nodes.check_prompt(graph,folder,['5'])
        else:
            with pytest.raises(web.HTTPBadRequest):
                business_nodes.check_prompt(graph,folder,['5'])
    graph['7']=dict(class_type='ImageBatch',inputs=dict(image1=['103',0],image2=['104',0]))
    graph['8']=dict(class_type='ComfyUI-LLM Gemini',inputs=dict(image=['7',0]))
    assert await submit(['8'])==graph and not sent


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
    message=json.loads(localized.body)['error']['message']
    assert '降低' in message and '刷新' not in message and '节点 5' in message
    assert json.loads(localized.body)['node_errors']['5']['errors'][0]['type']=='reference_budget'
    response.json=AsyncMock(return_value=dict(detail,field='not_an_image'))
    assert await canvas_114.worker_media_problem(response,graph) is None
    graph['5']['inputs']={'image_01':['103',0],'image_02':['103',0]}
    business_nodes.check_prompt(graph,tmp_path)
    graph['5']['inputs']['image_03']=['103',0]
    with pytest.raises(web.HTTPBadRequest):
        business_nodes.check_prompt(graph,tmp_path)
