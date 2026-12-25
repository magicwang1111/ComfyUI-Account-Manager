"""Run the real browser extension against an isolated input store, without a provider."""

import argparse
import io
import json
import os
import subprocess
import tempfile
import threading
from email.parser import BytesParser
from email.policy import default
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from PIL import Image
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--faces', type=Path, help='Aligned four-clip face fixture directory')
    parser.add_argument('--edits', action='store_true')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
        files = {}
        for name, size in [
            ("a.png", (4177, 5983)),
            ("b.jpg", (8548, 5701)),
            ("c.jpg", (7964, 5312)),
            ("ok.png", (400, 600)),
        ]:
            buf = io.BytesIO()
            Image.new("RGB", size, "green").save(
                buf, "PNG" if name.endswith(".png") else "JPEG"
            )
            files[name] = buf.getvalue()
        for name, size, fps in [
            ("clip.mp4", "1280x720", 30),
            ("ok.mp4", "640x360", 24),
        ]:
            output = Path(tmp) / name
            subprocess.run(
                [
                    "ffmpeg",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    f"testsrc2=s={size}:r={fps}",
                    "-t",
                    "2",
                    "-c:v",
                    "libx264",
                    str(output),
                ],
                check=True,
            )
            files[name] = output.read_bytes()
        uploads, jobs = [], []
        fallback_reads = []

        class Handler(SimpleHTTPRequestHandler):
            def __init__(self, *args):
                super().__init__(*args, directory=str(ROOT / "web"))

            def do_GET(self):
                scripts = {
                    "/scripts/app.js": "export const app={registerExtension:x=>x.setup()}",
                    "/scripts/api.js": "export const api=window.api={clientId:123,fetchApi:(url,o)=>fetch(url,o)}",
                }
                if self.path == '/object_info/AMBrowserFaceResult':
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"AMBrowserFaceResult":{"input":{"optional":{"fill":[["blur","black","white","blur_circle","black_circle","white_circle"]]}}}}')
                    return
                if self.path in scripts:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/javascript")
                    self.end_headers()
                    self.wfile.write(scripts[self.path].encode())
                elif self.path.startswith("/view?"):
                    name = parse_qs(urlsplit(self.path).query)["filename"][0]
                    if name not in files:
                        return self.send_error(404)
                    data = files[name]
                    part = self.headers.get("Range")
                    if name.startswith("retry") and not part:
                        fallback_reads.append(name)
                    if name.startswith("retry") and part and not part.startswith("bytes=0-"):
                        if name == "retry200.mp4":
                            part = None
                            fallback_reads.append(name)
                        elif name == "retryTag.mp4":
                            self.send_response(206)
                            self.send_header("ETag", '"changed"')
                            self.end_headers()
                            return
                        else:
                            self.send_response(int(name[5:8]))
                            self.end_headers()
                            return
                    self.send_response(206 if part else 200)
                    self.send_header("Content-Type", self.guess_type(name))
                    self.send_header("ETag", f'"{len(data)}"')
                    if part:
                        a, b = map(int, part[6:].split("-"))
                        self.send_header(
                            "Content-Range",
                            f"bytes {a}-{min(len(data) - 1, b)}/{len(data)}",
                        )
                        data = data[a : b + 1]
                    self.end_headers()
                    self.wfile.write(data)
                else:
                    super().do_GET()

            def do_POST(self):
                if self.path == '/am/uploads/authorize':
                    assert self.headers['X-AM-Client'] == '123'
                    assert self.headers['X-AM-Method'] == 'POST'
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps({'ticket': self.headers['X-AM-Path']}).encode())
                    return
                assert self.headers['X-AM-Web-Grant'] == self.path.removeprefix('/api')
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path == "/prompt":
                    jobs.append(json.loads(raw))
                    result = {}
                else:
                    assert self.path == "/upload/image"
                    parts = BytesParser(policy=default).parsebytes(
                        f"Content-Type: {self.headers['Content-Type']}\r\n\r\n".encode()
                        + raw
                    )
                    item = next(parts.iter_parts())
                    name = item.get_filename()
                    uploads.append(name)
                    files[name] = item.get_payload(decode=True)
                    result = dict(name=name, subfolder="", type="input")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(result).encode())

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        browser = pw.chromium.launch(executable_path=os.getenv("CHROME_PATH"))
        page = browser.new_page()
        page.goto(f"http://127.0.0.1:{server.server_port}/")
        page.evaluate("async()=>{await import('/js/uploadExperience.js')}")
        graph = {
            str(i): dict(class_type="LoadImage", inputs=dict(image=f))
            for i, f in enumerate(["a.png", "b.jpg", "c.jpg", "ok.png"], 17)
        }
        # Historical Wan inputs can pass through a six-image batch shared by other branches.
        graph["43"] = dict(class_type="BatchImagesNode", inputs={
            f"images.image{i}": [node, 0] for i, node in enumerate(["17", "20", "20", "20", "18", "19"])
        })
        graph["44"] = dict(class_type="Wan 3.0 API Reference To Video", inputs={"reference_images": ["43", 0]})
        graph["45"] = dict(class_type="PreviewImage", inputs={"images": ["43", 0]})
        call = "async g=>(await window.api.fetchApi('/prompt',{method:'POST',body:JSON.stringify({prompt:g})})).status"
        if args.edits:
            from browser_edits import graph_tests
            graph_tests(tmp, page, call, files, uploads, jobs)
            browser.close()
            server.shutdown()
            server.server_close()
            return
        if args.faces:
            for section in (1, 0):
                name = f'faces{section}.mp4'
                dest = Path(tmp)/name
                subprocess.run(['ffmpeg','-loglevel','error','-ss',str(section*2),'-i',str(args.faces/'sample.mp4'),
                    '-f','lavfi','-i','sine=frequency=600:duration=2','-t','2','-c:v','libx264','-c:a','aac',str(dest)],check=True)
                files[name] = dest.read_bytes()
                mask = {'1':dict(class_type='LoadVideo',inputs=dict(file=name)),
                        '2':dict(class_type='Video Preprocess Validate',inputs=dict(video=['1',0])),
                        '3':dict(class_type='Video Preprocess Mask Faces',inputs=dict(video=['2',0],scope='all',
                            min_confidence=.5,cross_check=True,max_gap=5,pad=.35,on_failure='error')),
                        '4':dict(class_type='Consumer',inputs=dict(video=['3',0],ok=['3',1],hint=['3',2],
                            report=['3',3],original=['1',0]))}
                assert page.evaluate(call,mask)==200
                out=jobs[-1]['prompt']
                if section==0:
                    assert out==mask and len(uploads)==7
                    continue
                assert out['3']['class_type']=='AMBrowserFaceResult',out['3']
                assert out['3']['inputs']['faces']==2 and out['3']['inputs']['frames']==48
                assert out['3']['inputs']['source']==['2',0]
                assert all(out[k]==mask[k] for k in ('1','2','4'))
                assert len(uploads)==1 and uploads[0].startswith('am_mask_')
                assert out[out['3']['inputs']['masked'][0]]['inputs']['file']==uploads[0]
                assert page.evaluate(call,mask)==200 and len(uploads)==1 and jobs[-1]['prompt']==out
                mask['5']=dict(class_type='Video Preprocess Process Captions',inputs=dict(
                    video=['2',0],method='blur',caption_boxes='[[30,660,480,120]]'))
                mask['3']['inputs']['video']=['5',0]
                assert page.evaluate(call,mask)==200
                out=jobs[-1]['prompt']
                assert '5' not in out and out['3']['inputs']['source']==['2',0] and len(uploads)==2
                import cv2
                def detail(filename):
                    path=Path(tmp)/filename
                    path.write_bytes(files[filename])
                    cap=cv2.VideoCapture(str(path))
                    frame=cap.read()[1]
                    cap.release()
                    return cv2.Laplacian(frame[670:770,40:500],cv2.CV_64F).var()
                assert detail(uploads[1]) < detail(uploads[0])*.5
                mask['4']['inputs']['caption_report']=['5',1]
                assert page.evaluate(call,mask)==200 and jobs[-1]['prompt']==mask
                del mask['4']['inputs']['caption_report']
                mask['5']['inputs']['method']='ims_auto'
                assert page.evaluate(call,mask)==200 and jobs[-1]['prompt']==mask
                mask['5']['inputs'].update(method='blur',caption_boxes=['6',0])
                mask['6']=dict(class_type='Video Preprocess Detect Captions',inputs={'video':['2',0]})
                assert page.evaluate(call,mask)==200 and jobs[-1]['prompt']==mask
                del mask['5'],mask['6']
                mask['3']['inputs']['video']=['2',0]
                for fill in ('black','white','black_circle','white_circle','blur_circle'):
                    mask['3']['inputs']['fill']=fill
                    assert page.evaluate(call,mask)==200
                    result=jobs[-1]['prompt']['3']
                    assert result['class_type']=='AMBrowserFaceResult' and result['inputs']['fill']==fill
                    assert len(set(uploads))==len(uploads)
                    assert page.evaluate(call,mask)==200 and jobs[-1]['prompt']['3']==result
                mask['3']['inputs']['fill']='unknown'
                assert page.evaluate(call,mask)==200 and jobs[-1]['prompt']==mask
                del mask['3']['inputs']['fill']
                mask['3']['class_type']='Video Preprocess Mask Faces (IMM)'
                assert page.evaluate(call,mask)==200 and jobs[-1]['prompt']==mask
            print('Browser face branch, fallback, reuse and IMM isolation passed')
            browser.close()
            server.shutdown()
            server.server_close()
            return
        assert page.evaluate(call, graph) == 200
        out = jobs[-1]["prompt"]
        assert out["43"] == graph["43"] and out["45"] == graph["45"]
        batch = out[out["44"]["inputs"]["reference_images"][0]]
        assert [out[link[0]]["inputs"]["image"] for link in batch["inputs"].values()] == [
            "am_a.png", "ok.png", "ok.png", "ok.png", "am_b.jpg", "am_c.jpg"
        ]
        assert len(uploads) == 3
        graph["1"] = dict(
            class_type="ComfyUI-Seedance Multimodal-to-Video",
            inputs={"image_7": ["18", 0]},
        )
        graph["15"] = dict(
            class_type="HappyWan Preview Reference To Video",
            inputs={f"image_0{i - 16}": [str(i), 0] for i in range(17, 21)},
        )
        graph["2"] = dict(class_type="LoadVideo", inputs=dict(file="clip.mp4"))
        graph["3"] = dict(class_type="VHS_LoadVideo", inputs=dict(video="clip.mp4"))
        graph["4"] = dict(class_type="VHS_LoadVideoFFmpeg", inputs=dict(video="ok.mp4"))
        graph["15"]["inputs"]["reference_task_type"] = "auto"
        for index, mode, video in [
            (5, "auto", True),
            (6, "edit", True),
            (7, "extend", False),
        ]:
            inputs = dict(image_01=["20", 0], reference_task_type=mode)
            if video:
                inputs["video_01"] = ["2", 0]
            graph[str(index)] = dict(
                class_type=graph["15"]["class_type"], inputs=inputs
            )
        for _ in range(2):
            assert page.evaluate(call, graph) == 200
            out = jobs[-1]["prompt"]
            assert out["15"]["inputs"]["reference_task_type"] == "reference"
            for index in ("5", "6", "7"):
                assert out[index] == graph[index]
            assert out["18"] == graph["18"]
            assert out["1"]["inputs"]["image_7"] == out["15"]["inputs"]["image_02"]
            assert out["15"]["inputs"]["image_04"] == ["20", 0]
            assert (
                out["2"]["inputs"]["file"]
                == out["3"]["inputs"]["video"]
                == "am_clip.mp4"
            )
            assert out["4"] == graph["4"]
            assert sorted(uploads) == [
                "am_a.png",
                "am_b.jpg",
                "am_c.jpg",
                "am_clip.mp4",
            ], uploads
        for name in uploads:
            if name.endswith(".mp4"):
                out = Path(tmp) / name
                out.write_bytes(files[name])
                v = json.loads(
                    subprocess.check_output(
                        [
                            "ffprobe",
                            "-v",
                            "error",
                            "-show_streams",
                            "-of",
                            "json",
                            str(out),
                        ]
                    )
                )["streams"][0]
                assert (v["width"], v["height"], v["avg_frame_rate"]) == (
                    1024,
                    576,
                    "24/1",
                )
            else:
                with Image.open(io.BytesIO(files[name])) as im:
                    assert max(im.size) == 5760 and im.width * im.height <= 36000000
        files["clip.mp4"] = files["ok.mp4"]
        assert page.evaluate(call, graph) == 200
        assert jobs[-1]["prompt"]["2"] == graph["2"]
        # Already compliant dimensions and fps, but a large inline video still needs a byte limit.
        files["large.mp4"] = (
            files["ok.mp4"] + (12000000).to_bytes(4, "big") + b"free" + bytes(11999992)
        )
        gemini = {
            "2": dict(class_type="LoadVideo", inputs=dict(file="large.mp4")),
            "3": dict(class_type="ComfyUI-LLM Gemini", inputs=dict(video=["2", 0])),
        }
        assert page.evaluate(call, gemini) == 200
        assert jobs[-1]["prompt"]["2"]["inputs"]["file"] == "am_large.mp4"
        assert 0 < len(files["am_large.mp4"]) <= 10 * 1024**2
        assert page.evaluate(call.replace("window.api.fetchApi", "fetch"), gemini) == 200
        assert jobs[-1]["prompt"]["2"]["inputs"]["file"] == "am_large.mp4"
        assert page.evaluate("""async g=>{
            const req = new Request('/prompt', {method:'POST', body:JSON.stringify({prompt:g})});
            return (await fetch(req)).status;
        }""", gemini) == 200
        assert jobs[-1]["prompt"]["2"]["inputs"]["file"] == "am_large.mp4"
        assert page.evaluate("""g=>new Promise(resolve=>{
            const x = new XMLHttpRequest(); x.open('POST','/prompt');
            x.onload=()=>resolve(x.status); x.send(JSON.stringify({prompt:g}));
        })""", gemini) == 200
        assert jobs[-1]["prompt"]["2"]["inputs"]["file"] == "am_large.mp4"
        assert uploads.count("am_large.mp4") == 1
        # A shared 9 MiB video and four copies of a 2 MiB image exceed the mixed request budget.
        files['mixed.mp4'] = files['ok.mp4'] + (9*1024**2).to_bytes(4, 'big') + b'free' + bytes(9*1024**2-8)
        files['mixed.png'] = files['ok.png'].ljust(2*1024**2, b'\0')
        mixed = {
            '1': dict(class_type='LoadImage', inputs={'image':'mixed.png'}),
            '2': dict(class_type='LoadVideo', inputs={'file':'mixed.mp4'}),
            '3': dict(class_type='BatchImagesNode', inputs={f'images.image{i}':['1',0] for i in range(4)}),
            '4': dict(class_type='ComfyUI-LLM Gemini', inputs={'image':['3',0], 'video':['2',0]}),
            '5': dict(class_type='PreviewImage', inputs={'images':['3',0]}),
        }
        assert page.evaluate(call, mixed) == 200
        prepared = jobs[-1]['prompt']
        assert prepared['5'] == mixed['5'] and prepared['3'] == mixed['3']
        batch = prepared[prepared['4']['inputs']['image'][0]]
        paths = [prepared[link[0]]['inputs']['image'] for link in batch['inputs'].values()]
        assert len(paths) == 4 and len(set(paths)) == 1 and paths[0] != 'mixed.png'
        paths.append(prepared['2']['inputs']['file'])
        total = sum(4*((len(files[path])+2)//3) for path in paths)
        assert total <= 15 * 1024**2, total
        print('Gemini mixed request Base64 bytes', total)
        for mode in (200, 304, 416, "Tag"):
            name = f"retry{mode}.mp4"
            files[name] = files["large.mp4"]
            before = len(jobs)
            assert page.evaluate(call, {"2": dict(class_type="LoadVideo", inputs=dict(file=name))}) == 200
            assert fallback_reads.count(name) == 1 and len(jobs) == before + 1, fallback_reads
        # A 15 s picture can have an AAC tail beyond the model limit.
        for name, length, audio in [('tail',15,15.018), ('clip_raw',15.67,15.67), ('long',46,46), ('short',1,1), ('eight',8,8)]:
            target = Path(tmp) / f'{name}.mp4'
            subprocess.run(['ffmpeg','-loglevel','error','-f','lavfi','-i',f'color=s=160x96:r=24:d={length}',
                            '-f','lavfi','-i',f'sine=duration={audio}', '-c:v','libx264','-c:a','aac',str(target)],check=True)
            files[target.name] = target.read_bytes()

        def durations(name):
            path = Path(tmp) / name
            path.write_bytes(files[name])
            info = json.loads(subprocess.check_output(['ffprobe','-v','error','-show_entries',
                'format=duration:stream=duration','-of','json',str(path)]))
            return [float(t['duration']) for t in [info['format'], *info['streams']]]

        shared = {
            '1': dict(class_type='LoadVideo',inputs=dict(file='tail.mp4')),
            '2': dict(class_type='Wan 3.0 API Reference To Video',inputs=dict(reference_video_1=['1',0])),
            '3': dict(class_type='HappyWan Preview Reference To Video',inputs=dict(video_01=['1',0])),
            '4': dict(class_type='Other',inputs=dict(video=['1',0])),
        }
        assert durations('tail.mp4')[0] > 15
        for name in ['tail.mp4','long.mp4']:
            shared['1']['inputs']['file'] = name
            assert page.evaluate(call,shared)==200
            out = jobs[-1]['prompt']
            assert out['1']==shared['1'] and out['4']==shared['4']
            for node, field, limit in [('2','reference_video_1',15), ('3','video_01',45)]:
                result = out[out[node]['inputs'][field][0]]['inputs']['file']
                if name=='tail.mp4' and limit==45:
                    assert result==name
                    continue
                times = durations(result)
                print(name,limit,times)
                assert len(times)==3 and all(limit-.2 < t <= limit for t in times)
            count = len(uploads)
            assert page.evaluate(call,shared)==200 and len(uploads)==count
        # Validate runs before the downstream Wan node can inspect the masked clip.
        for name in ('clip_raw.mp4', 'tail.mp4'):
            chain = {
                '10': dict(class_type='LoadVideo',inputs=dict(file=name)),
                '11': dict(class_type='Video Preprocess Validate',inputs=dict(video=['10',0])),
                '13': dict(class_type='Video Preprocess Detect Captions',inputs=dict(video=['11',0])),
                '15': dict(class_type='Video Preprocess Process Captions',inputs=dict(video=['11',0],caption_boxes=['13',0])),
                '17': dict(class_type='Video Preprocess Mask Faces',inputs=dict(video=['15',0])),
                '30': dict(class_type='Wan 3.0 API Reference To Video',inputs=dict(reference_video_1=['17',0])),
            }
            assert page.evaluate(call,chain)==200
            out=jobs[-1]['prompt']
            assert all(out[k]==v for k,v in chain.items() if k!='10')
            times=durations(out['10']['inputs']['file'])
            assert durations(name)[0]>15 and len(times)==3 and all(14.8<t<=15 for t in times)
            print('Preprocess Validate', name, durations(name)[0], times)
        # The same source must be isolated across models, dynamic ports and orientation modes.
        graph = {'1':dict(class_type='LoadVideo',inputs=dict(file='long.mp4'))}
        cases = [
            ('ComfyUI-Seedance Multimodal-to-Video','video_1',{},15),
            ('ComfyUI-Seedance 2.5 Omni-to-Video','video_01',{'model':'doubao-seedance-2-5-260628'},30),
            ('ComfyUI-Seedance 2.5 Omni-to-Video','video_10',{'model':'doubao-seedance-2-6-flash-261215'},30),
            ('Comfyui-Kling-Wrapper Kling 4.0 OmniVideo','feature_video_5',{},30),
            ('Comfyui-Kling-Wrapper Multi Modal Video Edit','reference_video_input',{'model':'kling-v3-omni'},10),
            ('Comfyui-Kling-Wrapper Motion Control','reference_video_input',{'character_orientation':'image'},10),
            ('Comfyui-Kling-Wrapper Motion Control','reference_video_input',{'character_orientation':'video'},30),
            ('MiniMax H3 Content Builder','video_3',{},15),
            ('ByteDance2ReferenceNodeV2','model.reference_videos.video_1',{'model':'Seedance 2.5'},30),
            ('ByteDance2ReferenceNodeV2','model.reference_videos.video_1',{'model':'Seedance 2.0 Fast'},15),
            ('KlingMotionControl','reference_video',{'character_orientation':['90',0]},None),
            ('Other','video',{},None),
        ]
        for index,(node,field,options,limit) in enumerate(cases,2):
            graph[str(index)] = dict(class_type=node,inputs={field:['1',0], **options})
        assert page.evaluate(call,graph)==200
        out=jobs[-1]['prompt']
        for index,(node,field,options,limit) in enumerate(cases,2):
            file=out[out[str(index)]['inputs'][field][0]]['inputs']['file']
            if limit is None:
                assert file=='long.mp4'
            else:
                assert all(limit-.2 < t <= limit for t in durations(file)), (node,field,file)
        print('Model-specific duration cases passed:',len(cases))
        for name, message in [('short.mp4','不足 2 秒'),('eight.mp4','合计时长超过 15 秒')]:
            shared['1']['inputs']['file']=name
            shared['2']['inputs']['reference_video_2']=['1',0]
            before=len(jobs)
            error = page.evaluate("""async g=>{try {await window.api.fetchApi('/prompt',
                {method:'POST',body:JSON.stringify({prompt:g})})} catch(e){return e.message}}""",shared)
            assert message in error and len(jobs)==before, error
        browser.close()
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
