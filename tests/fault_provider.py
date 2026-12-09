"""A controllable fake video provider for submission fault injection.

It speaks the OPC HTTP contract the real Wan plugin client uses, counts every
paid POST it receives, and can misbehave on purpose: hang until released, drop
the connection after reading the request, answer slowly, or refuse.

``fault_child.py`` drives the real plugin client against it from a separate
process, so a test can kill that process mid-submission instead of only raising
an exception inside a Python function.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

GENERATION_PATH = "/v1/videos/generations"
TASK_PATH = "/v1/tasks/"
VIDEO_PATH = "/media/"


class FakeProvider:
    def __init__(self):
        self.mode = "ok"
        self.delay = 0.0
        self.posts = 0
        self.queries = 0
        self.downloads = 0
        self.payloads = []
        # How many video downloads answer HTTP 500 before one succeeds.
        self.video_failures = 0
        # Status the task query reports, and the bytes served at the video URL.
        self.task_status = "SUCCEEDED"
        self.video = b""
        self.accepted = []
        self.post_received = threading.Event()
        self.release = threading.Event()
        self._lock = threading.Lock()
        provider = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _reply(self, status, body):
                data = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                try:
                    provider.payloads.append(json.loads(body or b"{}"))
                except ValueError:
                    provider.payloads.append(None)
                if self.path not in (GENERATION_PATH, "/v1/services/aigc/video-generation/video-synthesis"):
                    return self._reply(404, {"error": "not found"})
                with provider._lock:
                    provider.posts += 1
                    task_id = f"task-{provider.posts}"
                    mode = provider.mode
                provider.post_received.set()
                if mode == "drop":
                    # Read the paid request, then vanish without answering.
                    self.close_connection = True
                    self.connection.shutdown(2)
                    return
                if mode == "refuse":
                    return self._reply(400, {"error": "InvalidParameter", "code": "InvalidParameter"})
                if mode == "hang":
                    provider.release.wait(60)
                elif provider.delay:
                    provider.release.wait(provider.delay)
                with provider._lock:
                    provider.accepted.append(task_id)
                try:
                    if self.path == GENERATION_PATH:
                        self._reply(200, {"task_id": task_id, "request_id": f"req-{task_id}"})
                    else:
                        self._reply(200, {"output": {"task_id": task_id}, "request_id": f"req-{task_id}"})
                except OSError:
                    pass

            def do_GET(self):
                if self.path.startswith(VIDEO_PATH):
                    with provider._lock:
                        provider.downloads += 1
                        failing = provider.video_failures > 0
                        provider.video_failures -= failing
                    if failing:
                        return self._reply(500, {"error": "storage unavailable"})
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Length", str(len(provider.video)))
                    self.end_headers()
                    self.wfile.write(provider.video)
                    return
                if not self.path.startswith(TASK_PATH):
                    return self._reply(404, {"error": "not found"})
                with provider._lock:
                    provider.queries += 1
                    status = provider.task_status
                task_id = self.path[len(TASK_PATH):]
                video_url = (f"{provider.base_url}{VIDEO_PATH}{task_id}.mp4" if provider.video
                             else f"https://cdn.example/{task_id}.mp4")
                output = {"video_url": video_url}
                if provider.payloads and (provider.payloads[0] or {}).get("model") in {"happywan-preview", "happywan", "happywan-prime"}:
                    output.update(task_status=status, last_frame_url=f"{provider.base_url}/last.jpg")
                    return self._reply(200, {"output": output})
                self._reply(200, {"task_id": task_id, "status": status, "output": output})

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):
                # Killed clients reset their connection; that is the point.
                pass

        self.server = Server(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self):
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        return False
