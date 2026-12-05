"""A controllable fake Ark video provider for Seedance tests.

It speaks the three HTTP calls the real Seedance plugin makes:

- ``POST /contents/generations/tasks``: one paid submission, counted;
- ``GET /contents/generations/tasks/{id}``: the task's status;
- ``GET /media/{id}.mp4``: the finished video.

Every submission, query and download is counted. A test can hold a task in
``running`` until released, finish tasks in any order, and inject 429/5xx
answers, dropped connections or expired download links. Nothing here touches a
real provider.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TASKS_PATH = "/contents/generations/tasks"
MEDIA_PATH = "/media/"


class FakeArk:
    def __init__(self):
        self.mode = "ok"            # ok | drop | refuse | server_error | hang
        self.posts = 0
        self.payloads = []
        self.accepted = []
        self.queries = {}
        self.downloads = {}
        # Status per task id; unknown ids answer ``default_status``.
        self.status = {}
        self.default_status = "running"
        # Bytes served per task id; ``video`` is the default.
        self.videos = {}
        self.video = b""
        # Prompt marker -> bytes: a task whose request contains the marker is
        # served that video, so segments stay distinguishable in any order.
        self.markers = {}
        # Queued answers for the next queries/downloads: list of HTTP codes.
        self.query_errors = []
        self.download_errors = []
        self.usage_tokens = 1000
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
                if self.path != TASKS_PATH:
                    return self._reply(404, {"error": {"code": "NotFound", "message": self.path}})
                with provider._lock:
                    provider.posts += 1
                    task_id = f"cgt-{provider.posts}"
                    mode = provider.mode
                    try:
                        provider.payloads.append(json.loads(body or b"{}"))
                    except ValueError:
                        provider.payloads.append(None)
                provider.post_received.set()
                if mode == "drop":
                    # Read the paid request, then vanish without answering.
                    self.close_connection = True
                    self.connection.shutdown(2)
                    return
                if mode == "refuse":
                    return self._reply(400, {"error": {"code": "InvalidParameter", "message": "bad"}})
                if mode == "server_error":
                    return self._reply(502, {"error": {"code": "BadGateway", "message": "upstream"}})
                if mode == "hang":
                    provider.release.wait(60)
                text = body.decode("utf-8", "replace")
                with provider._lock:
                    provider.accepted.append(task_id)
                    for marker, data in provider.markers.items():
                        if marker in text:
                            provider.videos[task_id] = data
                try:
                    self._reply(200, {"id": task_id})
                except OSError:
                    pass

            def do_GET(self):
                if self.path.startswith(MEDIA_PATH):
                    task_id = self.path[len(MEDIA_PATH):].split(".")[0]
                    with provider._lock:
                        provider.downloads[task_id] = provider.downloads.get(task_id, 0) + 1
                        code = provider.download_errors.pop(0) if provider.download_errors else 200
                        data = provider.videos.get(task_id, provider.video)
                    if code != 200:
                        return self._reply(code, {"error": {"code": "Download", "message": str(code)}})
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if not self.path.startswith(TASKS_PATH + "/"):
                    return self._reply(404, {"error": {"code": "NotFound", "message": self.path}})
                task_id = self.path[len(TASKS_PATH) + 1:]
                with provider._lock:
                    provider.queries[task_id] = provider.queries.get(task_id, 0) + 1
                    code = provider.query_errors.pop(0) if provider.query_errors else 200
                    known = task_id in provider.accepted
                    status = provider.status.get(task_id, provider.default_status)
                if code != 200:
                    return self._reply(code, {"error": {"code": "Throttled", "message": str(code)}})
                if not known:
                    return self._reply(404, {"error": {"code": "NotFound", "message": task_id}})
                body = {"id": task_id, "status": status, "resolution": "720p"}
                if status == "succeeded":
                    body["content"] = {"video_url": f"{provider.base_url}{MEDIA_PATH}{task_id}.mp4"}
                    body["usage"] = {"total_tokens": provider.usage_tokens}
                if status == "failed":
                    body["error"] = {"code": "OutputVideoSensitive", "message": "rejected by review"}
                self._reply(200, body)

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):
                pass

        self.server = Server(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self):
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def finish(self, task_id, status="succeeded"):
        with self._lock:
            self.status[task_id] = status

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        return False
