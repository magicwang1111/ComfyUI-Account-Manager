"""Chrome integration test on the four local 48-frame fixtures. No external traffic."""
import argparse
import base64
import json
import os
import subprocess
import tempfile
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageFilter
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def check(path, source, reference):
    streams = json.loads(subprocess.check_output([
        'ffprobe', '-v', 'error', '-show_streams', '-of', 'json', str(path)]))['streams']
    video, audio = streams
    assert int(video['nb_frames']) == len(reference) and video['avg_frame_rate'] == '24/1'
    assert audio['codec_name'] == 'aac' and abs(float(audio['duration']) - len(reference)/24) < 1/24
    original, output = cv2.VideoCapture(str(source)), cv2.VideoCapture(str(path))
    errors = []
    for boxes in reference:
        before, after = original.read()[1], output.read()[1]
        assert before.shape == after.shape == (1024, 576, 3)
        for x,y,w,h in boxes:
            left,top = max(0,x-int(.35*w)), max(0,y-int(.35*h*1.4))
            region = before[top:y+h+int(.35*h),left:x+w+int(.35*w)]
            radius = max(4, min(region.shape[:2])//4)
            expected = np.asarray(Image.fromarray(region).filter(ImageFilter.BoxBlur(radius)))
            roi = expected[y-top:y-top+h,x-left:x-left+w]
            actual = after[y:y+h,x:x+w]
            error = cv2.absdiff(roi,actual).mean()
            assert error < cv2.absdiff(roi,before[y:y+h,x:x+w]).mean(), error
            errors.append(error)
    original.release()
    output.release()
    assert len(errors) and max(errors) < 15
    print('reference boxes',len(errors),'mean absolute error',round(float(np.mean(errors)),2))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('directory',type=Path)
    parser.add_argument('--long', action='store_true', help='Loop the two-person fixture to 15 seconds')
    args = parser.parse_args()
    reference = json.loads((args.directory/'ref.json').read_text())[1]
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
        class Handler(SimpleHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_GET(self):
                if self.path == '/':
                    self.send_response(200)
                    self.send_header('Content-Type','text/html')
                    self.end_headers()
                elif self.path == '/clip.mp4':
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(clip.read_bytes())
                else:
                    super().do_GET()
        srv = ThreadingHTTPServer(('127.0.0.1',0),partial(Handler,directory=str(ROOT/'web/video')))
        threading.Thread(target=srv.serve_forever,daemon=True).start()
        origin = f'http://127.0.0.1:{srv.server_port}'
        browser = pw.chromium.launch(executable_path=os.getenv('CHROME_PATH'))
        page = browser.new_page()
        page.route('**/*',lambda r:r.continue_() if r.request.url.startswith(origin+'/') else r.abort())
        page.goto(origin)
        clip = Path(tmp)/'clip.mp4'
        for i in ([1] if args.long else range(4)):
            subprocess.run(['ffmpeg','-loglevel','error','-y','-ss',str(i*2),'-i',str(args.directory/'sample.mp4'),
                '-f','lavfi','-i','sine=frequency=600:duration=2','-t','2','-c:v','libx264','-c:a','aac',str(clip)],check=True)
            frames = 360 if args.long else 48
            if args.long:
                short = clip.rename(Path(tmp)/'short.mp4')
                subprocess.run(['ffmpeg','-loglevel','error','-i',str(short),
                                '-f','lavfi','-i','sine=frequency=600:duration=15','-map','0:v','-map','1:a',
                                '-vf','loop=loop=7:size=48:start=0,setpts=N/(24*TB)','-r','24',
                                '-t','15','-c:v','libx264','-c:a','aac',str(clip)],check=True)
            result = page.evaluate('''async frames=>{
                const file=await (await fetch('/clip.mp4',{cache:'no-store'})).blob();
                const worker=new Worker('/face-worker.mjs',{type:'module'});
                const data=await new Promise((resolve,reject)=>{
                    const timer=setTimeout(()=>reject(Error('worker timeout')),90000);
                    worker.onmessage=e=>{clearTimeout(timer);resolve(e.data)};
                    worker.onerror=()=>reject(Error('worker'));
                    worker.postMessage({file,width:576,height:1024,frames,fps:24,
                        settings:{min_confidence:.5,cross_check:true,pad:.35}});
                });
                worker.terminate();
                if (!data.bytes) return null;
                const reader=new FileReader();
                return new Promise(resolve=>{reader.onload=()=>resolve(reader.result.split(',')[1]);
                    reader.readAsDataURL(new Blob([data.bytes]));});
            }''',frames)
            print(i,'masked' if result else 'fallback',flush=True)
            if i in (0,3):
                assert not result
            else:
                assert result
                path = Path(tmp)/'result.mp4'
                path.write_bytes(base64.b64decode(result))
                check(path,clip,(reference[i*48:(i+1)*48]*8)[:frames])
        browser.close()
        srv.shutdown()
        srv.server_close()


if __name__ == '__main__':
    main()
