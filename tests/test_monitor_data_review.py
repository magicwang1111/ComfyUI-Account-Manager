"""Independent data review regressions: real SQLite snapshots and safe projections."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from monitor.diagnostics import diagnose
from monitor.reports import Reports
from monitor.source import Source
from monitor.store import Store, SyncEngine
from test_monitor_sync import insert_job, make_source


class BeforeQueryConnection:
    """Commit a concurrent writer exactly between two statements in one report."""

    def __init__(self, connection, before):
        self.connection = connection
        self.before = before

    def execute(self, sql, parameters=()):
        self.before(sql)
        return self.connection.execute(sql, parameters)

    def close(self):
        self.connection.close()

    def __getattr__(self, name):
        return getattr(self.connection, name)


class IndependentDataReviewTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.path = self.root / "scheduler with spaces.sqlite3"
        make_source(self.path)
        self.source = Source(self.path)
        self.store = Store(self.root / "monitor.sqlite3")
        self.engine = SyncEngine(self.source, self.store)
        self.reports = Reports(self.store)
        self.accounts = {"A": {"username": "review-account"}}

    def correction_during(self, match):
        insert_job(self.path, "changing", status="failed")
        self.engine.tick()
        connect = self.reports.connect
        observed = []

        def before(sql):
            if not observed and match(sql):
                with closing(self.store.connect()) as writer:
                    writer.execute("UPDATE jobs SET status='completed' WHERE prompt_id='changing'")
                    writer.commit()
                observed.append(True)

        return patch.object(self.reports, "connect", lambda: BeforeQueryConnection(connect(), before)), observed

    def test_jobs_total_and_rows_use_same_snapshot_during_result_correction(self):
        modification, observed = self.correction_during(lambda sql: sql.startswith("SELECT * FROM jobs"))
        with modification:
            result = self.reports.jobs({"status": "failed"}, self.accounts)
        self.assertTrue(observed)
        self.assertEqual(1, result["total"])
        self.assertEqual(["failed"], [job["status"] for job in result["items"]])
        self.assertEqual(0, self.reports.jobs({"status": "failed"}, self.accounts)["total"])

    def test_user_cohort_and_latest_result_use_same_snapshot(self):
        modification, observed = self.correction_during(lambda sql: sql.startswith("SELECT DISTINCT owner_id"))
        with modification:
            result = self.reports.users({}, self.accounts)["items"][0]
        self.assertTrue(observed)
        self.assertEqual(1, result["failed"])
        self.assertEqual("failed", result["last_job"]["status"])
        self.assertEqual("completed", self.reports.users({}, self.accounts)["items"][0]["last_job"]["status"])

    def test_series_cohort_and_finished_throughput_use_same_snapshot(self):
        modification, observed = self.correction_during(lambda sql: " AS bucket," in sql and "submitted_at" in sql)
        with modification:
            result = self.reports.series({"from": "0", "to": "3600"})
        self.assertTrue(observed)
        self.assertEqual(1, result["summary"]["cohort_failed"])
        self.assertEqual(1, result["summary"]["failed"])
        self.assertEqual(0, result["summary"]["completed"])
        self.assertEqual(1, self.reports.series({"from": "0", "to": "3600"})["summary"]["completed"])

    def test_source_mode_ro_is_enforced_even_if_query_only_is_disabled(self):
        insert_job(self.path, "readonly")
        with closing(self.source.connect()) as connection:
            connection.execute("PRAGMA query_only=OFF")
            with self.assertRaises(sqlite3.OperationalError):
                connection.execute("UPDATE scheduler_jobs SET status='failed'")
            with self.assertRaises(sqlite3.OperationalError):
                connection.execute("CREATE TABLE not_allowed(value)")
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual("completed", connection.execute("SELECT status FROM scheduler_jobs").fetchone()[0])

    def test_source_projection_never_authorizes_workflow_or_cloud_request_reads(self):
        insert_job(self.path, "active", status="running", finished_at=None, payload="private-workflow-marker" * 8192)
        with closing(sqlite3.connect(self.path)) as writer:
            writer.execute("INSERT INTO scheduler_cloud_calls VALUES(?,?,?,?,?,?,?,?)",
                           ("active", "A", "4", "wan", "polling", "processing", "private-request-marker", "private-error-marker"))
            writer.commit()
        original = self.source.connect
        prohibited_reads = []

        def guarded_connection():
            connection = original()

            def authorize(action, table, column, *_):
                if action == sqlite3.SQLITE_READ and ((table == "scheduler_jobs" and column == "payload") or
                        (table == "scheduler_cloud_calls" and column in ("request_body", "error"))):
                    prohibited_reads.append((table, column))
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            connection.set_authorizer(authorize)
            return connection

        with patch.object(self.source, "connect", guarded_connection):
            snapshot = self.source.snapshot()
            self.assertEqual(1, snapshot["counts"]["running"])
            self.assertTrue(self.engine.tick()["ok"])
            self.assertEqual("polling", self.source.cloud_calls("active", "A")[0]["state"])
        self.assertEqual([], prohibited_reads)
        with closing(self.store.connect()) as connection:
            contents = "\n".join(connection.iterdump())
        for marker in ("private-workflow-marker", "private-request-marker", "private-error-marker"):
            self.assertNotIn(marker, contents)

    def test_diagnostic_literal_parser_cannot_execute_python(self):
        marker = self.root / "must-not-exist"
        hostile = f"__import__('pathlib').Path({str(marker)!r}).write_text('executed')"
        result = diagnose("failed", hostile)
        self.assertEqual("unknown", result["reason_code"])
        self.assertFalse(marker.exists())

    def test_arbitrary_safe_looking_provider_node_and_error_code_are_not_echoed(self):
        event = ["execution_error", {"exception_type": "TimeoutError", "exception_message": "request timed out secret-credential",
                 "node_id": "secret_numeric_123", "node_type": "secret_node_type", "provider": "secret_provider",
                 "error_code": "secret_error_code", "traceback": ["secret_trace"]}]
        result = diagnose("failed", json.dumps(event))
        self.assertEqual("network_timeout", result["reason_code"])
        self.assertNotIn("secret", json.dumps(result))
        self.assertIn("避免重复", result["suggestion"])

    def test_http_service_failure_does_not_claim_cloud_generation_failed(self):
        response = diagnose("failed", json.dumps(["execution_error", {
            "exception_type": "HTTPError", "status_code": 503,
            "exception_message": "HTTP 503 while receiving a response",
        }]))
        self.assertEqual("service_error", response["reason_code"])
        self.assertEqual("503", response["error_code"])
        self.assertIn("待核实", response["summary"])
        self.assertIn("避免重复", response["suggestion"])
        confirmed = diagnose("failed", json.dumps(["execution_error", {
            "exception_message": "cloud generation failed",
        }]))
        self.assertEqual("cloud_failed", confirmed["reason_code"])


if __name__ == "__main__":
    unittest.main()
