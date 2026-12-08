"""Real frontend, upload/preview/range/seek and idle WS checks on copied-core sandboxes."""
import argparse
import asyncio
import io
import json
from pathlib import Path
import subprocess
import tempfile
import time

from PIL import Image
from playwright.async_api import async_playwright


async def run(args):
    ports=[int(p) for p in args.ports.split(',')]
    if any(p not in range(8280,8290) for p in ports): raise ValueError('Loopback test ports only')
    output=Path(args.output);output.parent.mkdir(parents=True,exist_ok=True)
    records=[]
    def emit(row):
        records.append(row);output.write_text(json.dumps(records,indent=2),encoding='utf-8');print(json.dumps(row),flush=True)
    png=io.BytesIO();Image.new('RGB',(2048,2048),'navy').save(png,format='PNG',compress_level=0)
    with tempfile.TemporaryDirectory(prefix='http-media-test-') as directory:
        video=Path(directory)/'synthetic.mp4'
        subprocess.run([args.ffmpeg,'-hide_banner','-loglevel','error','-f','lavfi','-i','testsrc2=size=320x180:rate=24',
            '-f','lavfi','-i','sine=frequency=440:sample_rate=44100','-t','12','-c:v','libx264','-pix_fmt','yuv420p',
            '-c:a','aac','-movflags','+faststart',str(video)],check=True)
        async with async_playwright() as pw:
            browser=await pw.chromium.launch(headless=True,executable_path=args.browser)
            context=await browser.new_context()
            pages={}
            try:
                for port in ports:
                    url=f'http://127.0.0.1:{port}'
                    page=await context.new_page();pages[port]=page
                    errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
                    start=time.perf_counter()
                    await page.goto(url,wait_until='domcontentloaded')
                    await page.wait_for_function('()=>window.comfyAPI?.api?.api?.socket?.readyState===1',timeout=90000)
                    await page.wait_for_function('()=>!!window.comfyAPI?.app?.app?.extensionManager?.workflow?.activeWorkflow',timeout=90000)
                    ready=time.perf_counter()-start
                    for filename,payload,mime in [('http-large.png',png.getvalue(),'image/png'),('http-video.mp4',video.read_bytes(),'video/mp4')]:
                        response=await context.request.post(url+'/upload/image',multipart={'image':{'name':filename,'mimeType':mime,'buffer':payload}})
                        assert response.status==200,(response.status,await response.text())
                    response=await context.request.get(url+'/view?filename=http-video.mp4&type=input',headers={'Range':'bytes=100-199'})
                    assert response.status==206
                    assert len(await response.body())==100
                    await page.evaluate('''async()=>{
                        const image=new Image(); image.src='/view?filename=http-large.png&type=input';
                        await image.decode();if(image.width!==2048)throw Error('image decode');
                        const video=document.createElement('video');video.id='http-test-video';video.muted=true;video.controls=true;
                        video.src='/view?filename=http-video.mp4&type=input';document.body.append(video);
                        await new Promise((resolve,reject)=>{video.onloadedmetadata=resolve;video.onerror=reject;});
                        await video.play(); await new Promise(resolve=>{video.onseeked=resolve;video.currentTime=8;});
                        video.pause();video.removeAttribute('src');video.load();video.remove();
                    }''')
                    emit({'experiment':'frontend_compatibility','port':port,'ready_seconds':ready,'upload_bytes':len(png.getvalue()),
                        'range_status':206,'range_bytes':100,'image_decoded':True,'video_play_and_seek':True,'page_errors':errors})
                start=time.monotonic()
                for elapsed in (60,180,300,900):
                    await asyncio.sleep(max(0,start+elapsed-time.monotonic()))
                    for port,page in pages.items():
                        ws=await page.evaluate('()=>window.comfyAPI.api.api.socket.readyState')
                        assert ws==1
                        response=await context.request.get(f'http://127.0.0.1:{port}/__resource_test/state')
                        snapshot=await response.json()
                        emit({'experiment':'idle_frontend','seconds':elapsed,'port':port,'ws_ready_state':ws,
                              'http':snapshot['http_summary'],'errors':snapshot['counts']['monitor_errors']})
                    if elapsed==300:
                        for page in pages.values():
                            await page.reload(wait_until='domcontentloaded')
                            await page.wait_for_function('()=>window.comfyAPI?.api?.api?.socket?.readyState===1',timeout=60000)
                        emit({'experiment':'reload_after_idle','passed':True})
            finally:
                await context.close();await browser.close()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ports',default='8283,8284')
    parser.add_argument('--browser',required=True)
    parser.add_argument('--ffmpeg',default='ffmpeg')
    parser.add_argument('--output',default='outputs/http-browser-keepalive.json')
    asyncio.run(run(parser.parse_args()))
