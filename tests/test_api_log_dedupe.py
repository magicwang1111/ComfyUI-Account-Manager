import importlib.util
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


Scheduler = load("scheduler_store_dedupe", ROOT / "utils" / "scheduler_store.py").SchedulerStore
dedupe = load("api_log_dedupe", ROOT / "utils" / "api_log_dedupe.py")
api_audit = load("api_audit_dedupe", ROOT / "utils" / "api_audit.py")
poller_module = load("cloud_poller_dedupe", ROOT / "utils" / "cloud_poller.py")


def poll(status="RUNNING", http=200, request_id="r1", method="GET", url="https://api.example/v1/tasks/t1",
         error=None, at=1.0, prompt="p1"):
    body = json.dumps({"task_id": "t1", "status": status, "request_id": request_id}).encode()
    return dict(prompt_id=prompt, recorded_at=at, client="requests", method=method, url=url,
                request_headers="{}", response_status=http, response_headers="{}",
                response_body=body, error=error)


class DedupeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Scheduler(os.path.join(self.temp.name, "scheduler.sqlite3"))
        self.recorder = dedupe.DedupingRecorder(self.store)

    def rows(self):
        with closing(self.store._connect()) as db:
            return [dict(row) for row in db.execute(
                "SELECT sequence, method, response_status, error, repeat_count, last_repeat_at, response_body "
                "FROM scheduler_api_logs ORDER BY sequence")]

    def test_identical_polls_become_one_row_with_a_repeat_count(self):
        for index in range(5):
            self.recorder(**poll(request_id=f"r{index}", at=float(index)))

        rows = self.rows()
        self.assertEqual(1, len(rows))
        self.assertEqual(4, rows[0]["repeat_count"])
        self.assertEqual(4.0, rows[0]["last_repeat_at"])
        self.assertIn(b'"request_id": "r0"', rows[0]["response_body"], "the first answer is kept verbatim")

    def test_a_status_change_is_always_its_own_row(self):
        self.recorder(**poll("RUNNING"))
        self.recorder(**poll("RUNNING"))
        self.recorder(**poll("SUCCEEDED"))
        self.recorder(**poll("SUCCEEDED"))
        self.assertEqual([1, 1], [row["repeat_count"] for row in self.rows()])

    def test_errors_and_submissions_are_never_folded(self):
        self.recorder(**poll())
        self.recorder(**poll(http=503))
        self.recorder(**poll(http=503))
        self.recorder(**poll(error="ReadTimeout"))
        self.recorder(**poll(method="POST", url="https://api.example/v1/videos"))
        self.recorder(**poll(method="POST", url="https://api.example/v1/videos"))
        self.recorder(**poll())  # after an error the next answer is stored again
        rows = self.rows()
        self.assertEqual(7, len(rows))
        self.assertTrue(all(row["repeat_count"] == 0 for row in rows))

    def test_different_prompts_and_urls_are_tracked_separately(self):
        self.recorder(**poll(prompt="p1"))
        self.recorder(**poll(prompt="p2"))
        self.recorder(**poll(url="https://api.example/v1/tasks/t2"))
        self.assertEqual(3, len(self.rows()))

    def test_the_cache_is_bounded(self):
        recorder = dedupe.DedupingRecorder(self.store, max_keys=2)
        for prompt in ("a", "b", "c"):
            recorder(**poll(prompt=prompt))
        recorder(**poll(prompt="a"))  # evicted, so stored again
        self.assertEqual(4, len(self.rows()))

    def test_a_vanished_row_falls_back_to_inserting(self):
        self.recorder(**poll())
        with closing(self.store._connect()) as db:
            db.execute("DELETE FROM scheduler_api_logs")
            db.commit()
        self.recorder(**poll())
        self.assertEqual(1, len(self.rows()))

    def test_volatile_fields_do_not_change_the_digest(self):
        first = dedupe.response_digest(200, b'{"status":"RUNNING","request_id":"a","output":{"updated_at":1}}')
        second = dedupe.response_digest(200, b'{"status":"RUNNING","request_id":"b","output":{"updated_at":2}}')
        changed = dedupe.response_digest(200, b'{"status":"SUCCEEDED","request_id":"b"}')
        self.assertEqual(first, second)
        self.assertNotEqual(first, changed)


class AttributionTests(unittest.TestCase):
    def tearDown(self):
        api_audit.clear_current_job()

    def test_a_background_thread_can_log_under_its_own_prompt(self):
        api_audit.set_current_job("worker-job")
        seen = {}

        def background():
            seen["before"] = api_audit.current_job()
            with api_audit.attribute_to("polled-prompt"):
                seen["inside"] = api_audit.current_job()
            seen["after"] = api_audit.current_job()

        thread = threading.Thread(target=background)
        thread.start()
        thread.join()
        self.assertEqual({"before": "worker-job", "inside": "polled-prompt", "after": "worker-job"}, seen)
        self.assertEqual("worker-job", api_audit.current_job(), "the worker's own job is untouched")

    def test_the_poller_attributes_each_poll_to_its_call_prompt(self):
        seen = []

        class Ledger:
            def pollable(self, now=None, limit=50):
                return [{"call_id": "c1", "prompt_id": "p-a"}, {"call_id": "c2", "prompt_id": "p-b"}]

        class Adapter:
            def poll(self, call_id):
                seen.append((call_id, api_audit.current_job()))
                return {"state": "polling"}

        poller_module.CloudPoller(Ledger(), Adapter(), attribute=api_audit.attribute_to).run_once()
        self.assertEqual([("c1", "p-a"), ("c2", "p-b")], seen)


if __name__ == "__main__":
    unittest.main()
