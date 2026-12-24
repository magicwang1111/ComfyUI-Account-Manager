"""Run the real browser extension against an isolated input store, without a provider."""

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
                    "1",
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
        for mode in (200, 304, 416, "Tag"):
            name = f"retry{mode}.mp4"
            files[name] = files["large.mp4"]
            before = len(jobs)
            assert page.evaluate(call, {"2": dict(class_type="LoadVideo", inputs=dict(file=name))}) == 200
            assert fallback_reads.count(name) == 1 and len(jobs) == before + 1, fallback_reads
        browser.close()
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
