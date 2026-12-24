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
                scripts = {'/scripts/app.js': 'export const app={registerExtension:x=>x.setup()}',
                           '/scripts/api.js': 'export const api=window.api={fetchApi:(url,o)=>fetch(url,o)}'}
                if self.path not in scripts:
                    return super().do_GET()
                self.send_response(200)
                self.send_header('Content-Type', 'text/javascript')
                self.end_headers()
                self.wfile.write(scripts[self.path].encode())

            def do_POST(self):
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
        for mode, size, fps, expected in [('api','1920x1080',60,(1024,576,24)),
                                          ('xhr','720x1280',30,(576,1024,24)),
                                          ('fetch','320x240',15,(320,240,15)), ('invalid','',0,None)]:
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
                try{return (await (mode==='api'?window.api.fetchApi:fetch)(url,{method:'POST',body})).status}
                catch(e){return 0}
            }''',mode)
            if not expected:
                assert status == 0 and len(received) == 3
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
        browser.close()
        server.shutdown()
        server.server_close()


if __name__ == '__main__':
    main()
