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


class FakeProvider:
    def __init__(self):
        self.mode = "ok"
        self.delay = 0.0
        self.posts = 0
        self.queries = 0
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
                self.rfile.read(length)
                if self.path != GENERATION_PATH:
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
                    self._reply(200, {"task_id": task_id, "request_id": f"req-{task_id}"})
                except OSError:
                    pass

            def do_GET(self):
                if not self.path.startswith(TASK_PATH):
                    return self._reply(404, {"error": "not found"})
                with provider._lock:
                    provider.queries += 1
                task_id = self.path[len(TASK_PATH):]
                self._reply(200, {
                    "task_id": task_id,
                    "status": "SUCCEEDED",
                    "output": {"video_url": f"https://cdn.example/{task_id}.mp4"},
                })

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
