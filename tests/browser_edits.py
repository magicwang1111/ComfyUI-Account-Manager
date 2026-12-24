"""Offline Chrome fixtures for FFmpeg edits. No real users, uploads or providers."""
import base64
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def fixtures(tmp):
    files = {}
    for width, height, fps in [(640, 360, 24), (1280, 720, 30)]:
        name = f'example{fps}.mp4'
        path = Path(tmp)/name
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', f'testsrc2=s={width}x{height}:rate={fps}',
                        '-f', 'lavfi', '-i', 'sine=frequency=590:sample_rate=48000', '-t', '3',
                        '-c:v', 'libx264', '-c:a', 'aac', str(path)], check=True)
        files[name] = path.read_bytes()
    wav = Path(tmp)/'example.wav'
    subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','sine=frequency=545:sample_rate=44100:duration=3',
                    '-ac','2',str(wav)],check=True)
    files[wav.name] = wav.read_bytes()
    return files


def probe(path):
    return json.loads(subprocess.check_output(['ffprobe','-v','error','-show_streams','-of','json',str(path)]))['streams']


def samples(path):
    return subprocess.check_output(['ffmpeg','-v','error','-i',str(path),'-map','0:a:0','-f','f32le','-'])


def main():
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
        files = fixtures(tmp)
        class Handler(SimpleHTTPRequestHandler):
            def __init__(self,*args):
                super().__init__(*args,directory=str(ROOT/'web'))

            def log_message(self,*args): pass

            def do_GET(self):
                if self.path[1:] not in files:
                    return super().do_GET()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(files[self.path[1:]])

        srv = ThreadingHTTPServer(('127.0.0.1',0),Handler)
        threading.Thread(target=srv.serve_forever,daemon=True).start()
        browser = pw.chromium.launch(executable_path=os.getenv('CHROME_PATH'))
        page = browser.new_page()
        page.goto(f'http://127.0.0.1:{srv.server_port}/')
        page.on('console', lambda msg: print(msg.text[:400]) if msg.type=='error' else None)

        def run(name,edit,fail=False):
            result = page.evaluate('''async ([name,edit])=>{
                const file=await (await fetch('/'+name)).blob();
                const worker=new Worker('/video/edit-worker.mjs',{type:'module'});
                const data=await new Promise((resolve,reject)=>{
                    worker.onmessage=e=>resolve(e.data);
                    worker.onerror=e=>reject(Error(e.message));
                    setTimeout(()=>reject(Error('timeout')),30000);
                    worker.postMessage({file,edit});
                });
                worker.terminate();
                if (!data.bytes) return null;
                const reader=new FileReader();
                return new Promise(resolve=>{reader.onload=()=>resolve(reader.result.split(',')[1]);
                    reader.readAsDataURL(new Blob([data.bytes]));});
            }''',[name,edit])
            if fail:
                assert not result, edit
                return
            assert result, edit
            path = Path(tmp)/('out.wav' if edit.get('audio') else 'out.mp4')
            path.write_bytes(base64.b64decode(result))
            return path

        trim=dict(start_time=.5,duration=1.25,strict_duration=True)
        crop=dict(x=21,y=31,width=321,height=181)
        for fps in (24,30):
            path=run(f'example{fps}.mp4',dict(trim=trim,crop=crop))
            video,audio=probe(path)
            assert (video['width'],video['height'],video['nb_frames'])==(320,180,'30')
            assert abs(float(audio['duration'])-1.25)<.025
        video,audio=probe(run('example30.mp4',dict(trim=dict(start_time=-1,duration=0))))
        assert video['width']==1024 and video['nb_frames']=='24'
        silent=run('example24.mp4',dict(silent=True))
        assert len(probe(silent))==1
        def stream(p):
            return subprocess.check_output(['ffmpeg','-v','error','-i',str(p),'-c:v','copy','-f','h264','-'])
        assert stream(silent)==stream(Path(tmp)/'example24.mp4')
        for start in (.5,-2.5):
            cut=run('example.wav',dict(audio=True,trim=dict(start_index=start,duration=.25)))
            assert samples(cut)==samples(Path(tmp)/'example.wav')[22050*8:33075*8]
        extracted=run('example24.mp4',dict(audio=True))
        assert len(probe(extracted))==1 and abs(float(probe(extracted)[0]['duration'])-3)<.025
        run('example24.mp4',dict(trim=dict(start_time=2,duration=2,strict_duration=True)),True)
        run('example.wav',dict(audio=True,trim=dict(start_index=5,duration=1)),True)
        print('Chrome video crop, trim, cap, mute, extraction, exact PCM slices and validation passed')
        browser.close()
        srv.shutdown()
        srv.server_close()


def graph_tests(tmp,page,call,files,uploads,jobs):
    files.update(fixtures(tmp))
    def submit(g):
        before=len(jobs)
        assert page.evaluate(call,g)==200
        assert len(jobs)==before+1
        return jobs[-1]['prompt']

    def video(file='example24.mp4'):
        return dict(class_type='LoadVideo',inputs={'file':file})

    def sink(**inputs):
        return dict(class_type='Sink',inputs=inputs)

    def check_output(name):
        path=Path(tmp)/name
        path.write_bytes(files[name])
        return probe(path)

    crop={'crop':dict(x=20,y=30,width=320,height=180)}
    trim=dict(start_time=.5,duration=1,strict_duration=True)
    g={'1':video('example30.mp4'), '2':dict(class_type='Video Slice',inputs=dict(video=['1',0],**trim)),
       '3':dict(class_type='VideoCrop',inputs=dict(video=['2',0],crop=crop)), '4':sink(video=['3',0])}
    out=submit(g)
    assert len(uploads)==1 and '2' not in out and '1' not in out,out
    assert out['3']['inputs']['crop']['crop']['width']==0
    name=out[out['3']['inputs']['video'][0]]['inputs']['file']
    v,a=check_output(name)
    assert v['width']==320 and v['height']==180 and v['nb_frames']=='24'
    assert out==submit(g) and len(uploads)==1
    files.pop(name)
    assert out!=submit(g) and len(uploads)==2
    g={'1':video(),'2':dict(class_type='VideoTrim',inputs=dict(video=['1',0],trim={'trim':trim},strict_duration=True)),
       '3':sink(original=['1',0],edited=['2',0])}
    out=submit(g)
    assert out['1']==g['1'] and out['3']==g['3'] and out['2']['inputs']['trim']['trim']['duration']==0
    assert check_output(uploads[-1])[0]['nb_frames']=='24'
    g['2']=dict(class_type='Video Preprocess Remove Audio',inputs=dict(video=['1',0]))
    out=submit(g)
    assert out['1']==g['1'] and out['2']['class_type']=='LoadVideo' and len(check_output(out['2']['inputs']['file']))==1
    g['3']['inputs']['report']=['2',1]
    assert submit(g)==g
    g={'1':video(),'2':dict(class_type='GetVideoComponents',inputs={'video':['1',0]}),'3':sink(audio=['2',1])}
    out=submit(g)
    assert out['2']['class_type']=='LoadAudio' and out['3']['inputs']['audio']==['2',0]
    assert check_output(out['2']['inputs']['audio'])[0]['codec_type']=='audio'
    g['3']['inputs']['images']=['2',0]
    assert submit(g)==g
    g['3']=dict(class_type='TrimAudioDuration',inputs=dict(audio=['2',1],start_index=.25,duration=.5))
    g['4']=sink(audio=['3',0])
    out=submit(g)
    assert '2' not in out and check_output(out['3']['inputs']['audio'])[0]['duration_ts']==24000
    g['2']=dict(class_type='LoadAudio',inputs=dict(audio='example.wav'))
    g['3']['inputs']['audio']=['2',0]
    out=submit(g)
    assert check_output(out['3']['inputs']['audio'])[0]['duration_ts']==22050
    g['3']['inputs']['duration']=['5',0]
    g['5']=dict(class_type='Float',inputs={})
    assert submit(g)==g
    g={'1':video(),'2':dict(class_type='Video Slice',inputs=dict(video=['1',0],start_time=2,duration=2,strict_duration=True)),
       '3':sink(video=['2',0])}
    assert submit(g)==g
    g['2']['inputs']['strict_duration']=False
    out=submit(g)
    assert check_output(out['2']['inputs']['file'])[0]['nb_frames']=='24'
    print('Video/audio prompt integration, cache invalidation, original branches, dynamic and strict fallback passed')

    partial=call.replace('prompt:g','prompt:g,partial_execution_targets:["3"]')
    assert page.evaluate(partial,g)==200 and jobs[-1]['prompt']==g


if __name__=='__main__':
    main()
