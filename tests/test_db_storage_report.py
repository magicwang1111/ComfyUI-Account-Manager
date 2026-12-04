import hashlib
import importlib.util
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


Scheduler = load("scheduler_store_report", ROOT / "utils" / "scheduler_store.py").SchedulerStore
tool = load("db_storage_report", ROOT / "tools" / "db_storage_report.py")


class StorageReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = os.path.join(self.temp.name, "scheduler.sqlite3")
        self.store = Scheduler(self.database)
        now = time.time()
        rows = [
            (now - 40 * 86400, "GET", "https://api.example/v1/tasks/task_123456789", 200, None, b"x" * 100),
            (now - 2 * 86400, "GET", "https://api.example/v1/tasks/task_987654321", 200, None, b"y" * 50),
            (now - 3600, "POST", "https://api.example/v1/videos/generations", 500, "boom", b"z"),
        ]
        for recorded_at, method, url, status, error, body in rows:
            self.store.record_api_call(
                prompt_id="p1", recorded_at=recorded_at, client="requests", method=method, url=url,
                request_headers="{}", response_status=status, response_headers="{}",
                response_body=body, error=error,
            )
        self.now = now

    def test_report_is_read_only_and_summarises_api_logs(self):
        before = hashlib.sha256(Path(self.database).read_bytes()).hexdigest()

        data = tool.report(self.database, now=self.now)

        self.assertEqual(before, hashlib.sha256(Path(self.database).read_bytes()).hexdigest())
        logs = data["api_logs"]
        self.assertEqual(3, logs["rows"])
        kinds = {row["kind"]: row["rows"] for row in logs["by_kind"]}
        self.assertEqual({"get_ok": 2, "error": 1}, kinds)
        self.assertEqual(1, logs["older_than_30d"]["rows"])
        routes = {row["route"] for row in logs["top_routes_7d"]}
        self.assertIn("GET api.example/v1/tasks/{id}", routes)
        self.assertIn("scheduler_api_logs", data["row_counts"])

    def test_writing_through_the_report_connection_is_refused(self):
        with closing(tool._connect(self.database)) as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM scheduler_api_logs")


if __name__ == "__main__":
    unittest.main()
