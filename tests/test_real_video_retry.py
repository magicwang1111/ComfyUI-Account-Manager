"""Delivery retry acceptance with a real, already-paid video (P1-E).

Isolated: a temporary scheduler, ledger, checkpoint store and output folder;
no production database, instance or provider is touched. The paid call is
copied from the real acceptance run (its real task id), and the real MP4 is
served by a local server that stays unavailable through both automatic
download rounds and recovers for the manual retry.

Set ACCOUNT_MANAGER_REAL_VIDEO to the real MP4 and
ACCOUNT_MANAGER_REAL_CALL to a JSON file with the copied ledger row; without
them the test uses a generated MP4 and a synthetic row.
"""

import asyncio
import copy
import hashlib
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_wan_end_to_end as e2e  # noqa: E402  (sets up ComfyUI and the plugin)
from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

delivery = e2e.delivery
REAL_VIDEO = os.environ.get("ACCOUNT_MANAGER_REAL_VIDEO")
REAL_CALL = os.environ.get("ACCOUNT_MANAGER_REAL_CALL")


class FlakyMedia:
    """Serves one MP4; the first ``failures`` requests answer HTTP 503."""

    def __init__(self, data, failures=1):
        self.data, self.failures, self.requests = data, failures, 0
        media = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                media.requests += 1
                if media.requests <= media.failures:
                    self.send_response(503)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(media.data)))
                self.end_headers()
                self.wfile.write(media.data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}/real.mp4"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@unittest.skipUnless((e2e.WAN_DIR / "nodes.py").is_file(), "Wan plugin checkout not found")
class RealVideoRetryTests(e2e.WanEndToEndTests):
    # Only this scenario; the inherited ones run in their own module.
    test_wan_video_is_submitted_once_waited_off_worker_and_delivered = None
    test_a_second_list_item_downloads_through_the_same_hook = None
    test_agent_then_wan_resumes_round_by_round_without_repeating_work = None
    test_parallel_agent_and_wan_wait_for_each_other_in_one_round = None

    def test_the_retry_button_route_redelivers_the_paid_video_without_generating(self):
        video = Path(REAL_VIDEO).read_bytes() if REAL_VIDEO else e2e.VIDEO
        real_call = json.loads(Path(REAL_CALL).read_text(encoding="utf-8")) if REAL_CALL else None
        attempts = 1 + len(e2e.wan_nodes.DOWNLOAD_DELAYS)
        media = FlakyMedia(video, failures=2 * attempts)
        self.addCleanup(media.close)
        retry = delivery.DeliveryRetry(self.scheduler, self.ledger, self.root / "checkpoints")

        # Round 1 really runs against the simulated provider so a checkpoint and
        # a ledger row exist exactly as production writes them.
        self.enqueue(self.wan_nodes_for("acceptance"), ["preview"])
        self.assertTrue(self.run_round(8180)[1])
        call = self.ledger.by_prompt("parent")[0]
        refs = {"video_url": media.url, "video_id": "", "task_id": "", "request_id": ""}
        if real_call:
            # Same provider task id and result refs as the paid run; only the
            # URL is redirected to the local copy of the same bytes.
            refs.update({k: v for k, v in json.loads(real_call["result_refs"]).items() if k not in {"video_url", "download_retry_at"}})
            with e2e.closing(self.ledger._connect()) as db:
                db.execute("UPDATE scheduler_cloud_calls SET provider_task_id=? WHERE call_id=?",
                           (real_call["provider_task_id"], call["call_id"]))
                db.commit()
        self.ledger.finish(call["call_id"], True, refs)
        posts = self.provider.posts
        self.assertEqual(1, self.dispatcher.resume_ready())

        # Exhaust both automatic rounds before exercising the manual retry route.
        with patch.object(e2e.wan_nodes, "DOWNLOAD_DELAYS", (0,) * (attempts - 1)), \
                patch.object(e2e.wan_workflow, "DOWNLOAD_WAIT_SECONDS", 0):
            self.assertTrue(self.run_round(8181)[1])
            self.assertEqual(attempts, media.requests)
            self.assertEqual(1, self.dispatcher.resume_ready())
            broken, _ = self.run_round(8181)
        self.assertFalse(broken.success)
        self.assertEqual(media.failures, media.requests)
        self.assertEqual([], list(self.output.rglob("*.mp4")), "no partial file is published")
        recorded = retry.record_failure("parent", broken.status_messages)
        self.assertEqual(delivery.RETRYABLE, recorded["state"])
        self.assertIn("parent", retry.retryable(["parent"]), "the jobs list will show the button")

        # The button: the real route handler behind the real auth contract.
        async def click(user):
            @web.middleware
            async def auth(request, handler):
                request["user_id"] = user
                return await handler(request)

            app = web.Application(middlewares=[auth])
            app.router.add_post("/account_manager/delivery-retry/{prompt_id}",
                                delivery.make_retry_handler(retry, lambda uid: False))
            async with TestClient(TestServer(app)) as client:
                response = await client.post("/account_manager/delivery-retry/parent")
                return response.status, await response.json() if response.status != 404 else None

        self.assertEqual(404, asyncio.run(click("someone-else"))[0], "other users cannot retry")
        status, body = asyncio.run(click("alice"))
        self.assertEqual((200, "requeued"), (status, body["state"]))
        self.assertEqual(409, asyncio.run(click("alice"))[0], "a second click does nothing")

        # Round 4: same prompt id, only the download runs again.
        fixed, _ = self.run_round(8182)
        self.assertTrue(fixed.success, fixed.status_messages)
        retry.record_success("parent")
        delivered = self.delivered_file(fixed)
        self.assertEqual(hashlib.sha256(video).hexdigest(), hashlib.sha256(delivered.read_bytes()).hexdigest())
        self.assertEqual(media.failures + 1, media.requests)
        self.assertEqual(posts, self.provider.posts, "no generation request was sent again")
        rows = self.ledger.by_prompt("parent")
        self.assertEqual(1, len(rows))
        if real_call:
            self.assertEqual(real_call["provider_task_id"], rows[0]["provider_task_id"])
        self.assertEqual("completed", self.scheduler.get_job("parent")["status"])
        self.assertEqual(delivery.DELIVERED, retry.get("parent")["state"])
        images = fixed.history_result["outputs"]["preview"]["images"]
        self.assertEqual(delivered.name, images[0]["filename"], "history points at the delivered file")


if __name__ == "__main__":
    unittest.main()
