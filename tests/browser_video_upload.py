"""Browser integration test with generated fixtures and a loopback upload sink."""
import json
import os
import subprocess
import tempfile
import threading
from email.parser import BytesParser
from email.policy import default
from fractions import Fraction
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def main():
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as api:
        root = Path(tmp)
        received = []

        class Handler(SimpleHTTPRequestHandler):
            def __init__(self, *args):
                super().__init__(*args, directory=str(ROOT / 'web'))

            def do_GET(self):
                if self.path == '/am/uploads/limits':
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps({'image': 1024**2, 'video': 1024**2}).encode())
                    return
                scripts = {'/scripts/app.js': 'export const app={registerExtension:x=>x.setup()}',
                           '/scripts/api.js': 'export const api=window.api={clientId:123,fetchApi:(url,o)=>fetch(url,o)}'}
                if self.path not in scripts:
                    return super().do_GET()
                self.send_response(200)
                self.send_header('Content-Type', 'text/javascript')
                self.end_headers()
                self.wfile.write(scripts[self.path].encode())

            def do_POST(self):
                if self.path == '/am/uploads/authorize':
                    assert self.headers['X-AM-Client'] == '123'
                    assert self.headers['X-AM-Method'] == 'POST'
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps({'ticket': self.headers['X-AM-Path']}).encode())
                    return
                assert self.headers['X-AM-Web-Grant'] == self.path.removeprefix('/api')
                raw = self.rfile.read(int(self.headers['Content-Length']))
                parts = BytesParser(policy=default).parsebytes(
                    f"Content-Type: {self.headers['Content-Type']}\r\n\r\n".encode() + raw)
                received.append([(p.get_filename(), p.get_payload(decode=True)) for p in parts.iter_parts()])
                self.send_response(200)
                self.end_headers()

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        browser = api.chromium.launch(executable_path=os.getenv('CHROME_PATH'))
        page = browser.new_page()
        page.on('pageerror', lambda e: print(e))
        page.goto(f'http://127.0.0.1:{server.server_port}/')
        page.evaluate("async()=>{await import('/js/uploadExperience.js')}")
        page.set_content('<input type=file>')
        page.evaluate("""() => {
            window.uploadNotices = [];
            new MutationObserver(records => {
                for (const r of records) for (const n of r.addedNodes) {
                    if (n.nodeType === 1) window.uploadNotices.push(n.tagName);
                }
            }).observe(document.body, {childList: true, subtree: true});
        }""")
        for mode, size, fps, expected in [('api','1920x1080',60,(1024,576,24)),
                                          ('xhr','720x1280',30,(576,1024,24)),
                                          ('fetch','320x240',15,(320,240,15)), ('request','1280x720',30,(1024,576,24)), ('invalid','',0,None)]:
            path = root / 'clip.mov'
            if expected:
                subprocess.run(['ffmpeg','-loglevel','error','-y','-f','lavfi','-i',f'testsrc2=s={size}:r={fps}',
                                '-f','lavfi','-i','sine','-t','1','-c:v','libx264','-preset','ultrafast',
                                '-c:a','aac',str(path)], check=True)
            else:
                path.write_bytes(b'broken video')
            page.set_input_files('input', path)
            status = page.evaluate('''async mode=>{
                const body=new FormData();body.append('image',document.querySelector('input').files[0]);
                body.append('subfolder','demo'); const url='/api/upload/image';
                if(mode==='xhr') return new Promise(resolve=>{const x=new XMLHttpRequest();
                    x.onload=()=>resolve(x.status);x.open('POST',url);x.send(body)});
                if(mode==='request') return (await fetch(new Request(url,{method:'POST',body}))).status;
                try{return (await (mode==='api'?window.api.fetchApi:fetch)(url,{method:'POST',body})).status}
                catch(e){return 0}
            }''',mode)
            if not expected:
                assert status == 0 and len(received) == 4
                break
            assert status == 200 and received[-1][1][1] == b'demo'
            name, data = received[-1][0]
            assert name == 'clip.mp4'
            output = root / name
            output.write_bytes(data)
            streams = json.loads(subprocess.check_output(['ffprobe','-v','error','-show_streams','-of','json',str(output)]))['streams']
            video, audio = streams
            result = video['width'], video['height'], Fraction(video['avg_frame_rate'])
            assert result == expected and audio['codec_name'] == 'aac' and abs(float(video['duration'])-1)<.05
        for w, h, expected in [(256, 5760, (256,5760)), (128,256,(256,512)), (6000,3000,(5760,2880)),
                               (10,1000,(256,5760)), (8000,100,(5760,256))]:
            original = page.evaluate("""async ([width,height])=>{
                const canvas=document.createElement('canvas');canvas.width=width;canvas.height=height;
                const ctx=canvas.getContext('2d');ctx.fillStyle='red';ctx.fillRect(0,0,width,height);
                const blob=await new Promise(resolve=>canvas.toBlob(resolve));
                const body=new FormData();body.append('image',blob,'still.png');
                await window.api.fetchApi('/upload/image',{method:'POST',body});
                return width===256 ? Array.from(new Uint8Array(await blob.arrayBuffer())) : [];
            }""", [w,h])
            from PIL import Image
            from io import BytesIO
            data = received[-1][0][1]
            with Image.open(BytesIO(data)) as img:
                assert img.size == expected
                assert img.getpixel((img.width//2,img.height//2))[0] == 255
                if max(w,h)/min(w,h)>22.5:
                    assert img.getpixel((0,0))[3] == 0
            if original:
                assert bytes(original) == data
        from random import Random
        noisy = Image.frombytes('RGB', (1536, 1536), Random(1).randbytes(1536**2 * 3))
        noisy.save(root / 'noise.png')
        path = root / 'motion.mp4'
        subprocess.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','testsrc2=s=1024x576:r=24',
                        '-t','5','-c:v','libx264','-preset','ultrafast',str(path)],check=True)
        for source in (root / 'noise.png', path):
            assert source.stat().st_size > 1024**2
            page.set_input_files('input', source)
            assert page.evaluate("""async()=>{
                const body=new FormData(); body.append('image',document.querySelector('input').files[0]);
                return (await fetch('/upload/image',{method:'POST',body})).status;
            }""") == 200
            name, data = received[-1][0]
            print(source.name, source.stat().st_size, len(data))
            assert 0 < len(data) <= 1024**2
            if source == path:
                output = root / 'compressed.mp4'
                output.write_bytes(data)
                duration = subprocess.check_output(['ffprobe','-v','error','-show_entries','format=duration',
                                                    '-of','csv=p=0',str(output)])
                assert abs(float(duration)-5)<.05
            else:
                width, height = Image.open(BytesIO(data)).size
                assert 256 <= width == height <= noisy.width
        assert page.evaluate('window.uploadNotices') == []
        browser.close()
        server.shutdown()
        server.server_close()


if __name__ == '__main__':
    main()
