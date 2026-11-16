import datetime as dt
import importlib.util
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path


MODULE_PATH = Path(__file__).parents[1] / "admin" / "export_weekly_prompt_stats.py"
SPEC = importlib.util.spec_from_file_location("export_weekly_prompt_stats", MODULE_PATH)
report = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(report)


class WeeklyPromptStatsTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.database = self.root / "scheduler.sqlite3"
        with closing(sqlite3.connect(self.database)) as connection:
            with connection:
                connection.execute(
                    """
                    CREATE TABLE scheduler_jobs (
                        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                        prompt_id TEXT NOT NULL UNIQUE,
                        owner_id TEXT NOT NULL,
                        status TEXT NOT NULL,
                        submitted_at REAL NOT NULL,
                        payload TEXT NOT NULL
                    )
                    """
                )

    def tearDown(self):
        self.temporary_directory.cleanup()

    def add_job(self, prompt_id, owner_id, status, submitted_at):
        with closing(sqlite3.connect(self.database)) as connection:
            with connection:
                connection.execute(
                    """
                    INSERT INTO scheduler_jobs(
                        prompt_id, owner_id, status, submitted_at, payload
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        prompt_id,
                        owner_id,
                        status,
                        submitted_at.timestamp(),
                        "x" * 10000,
                    ),
                )

    def test_previous_week_uses_shanghai_calendar_week(self):
        now = dt.datetime(2026, 8, 27, 12, tzinfo=report.TIMEZONE)
        start, end = report.previous_week(now)
        self.assertEqual(dt.datetime(2026, 8, 17, tzinfo=report.TIMEZONE), start)
        self.assertEqual(dt.datetime(2026, 8, 24, tzinfo=report.TIMEZONE), end)

    def test_database_is_discovered_beside_admin_directory(self):
        admin_directory = self.root / "Comfyui-admin"
        admin_directory.mkdir()
        expected = (
            self.root
            / "ComfyUI"
            / "custom_nodes"
            / "ComfyUI-Account-Manager"
            / "scheduler.sqlite3"
        )
        expected.parent.mkdir(parents=True)
        expected.touch()
        original_file = report.__file__
        try:
            report.__file__ = str(admin_directory / "export_weekly_prompt_stats.py")
            self.assertEqual(expected.resolve(), report.find_database(None))
        finally:
            report.__file__ = original_file

    def test_worker_lost_and_unfinished_jobs_are_completely_excluded(self):
        start = dt.datetime(2026, 8, 17, tzinfo=report.TIMEZONE)
        end = dt.datetime(2026, 8, 24, tzinfo=report.TIMEZONE)
        inside = start + dt.timedelta(days=2)
        for number, status in enumerate(
            ("completed", "completed", "failed", "cancelled", "worker_lost", "running")
        ):
            self.add_job(f"job-{number}", "user-1", status, inside)
        self.add_job("outside", "user-1", "completed", end)

        rows = report.collect_stats(self.database, start, end)

        self.assertEqual(
            [
                {
                    "owner_id": "user-1",
                    "total_count": 4,
                    "completed_count": 2,
                    "failed_count": 1,
                    "cancelled_count": 1,
                }
            ],
            rows,
        )

    def test_csv_uses_username_and_has_no_worker_lost_column(self):
        users_file = self.root / "users_db.json"
        users_file.write_text(
            json.dumps({"user-1": {"username": "wangxi", "password": "secret"}}),
            encoding="utf-8",
        )
        destination = self.root / "report.csv"
        report.write_csv(
            destination,
            [
                {
                    "owner_id": "user-1",
                    "total_count": 4,
                    "completed_count": 2,
                    "failed_count": 1,
                    "cancelled_count": 1,
                }
            ],
            report.load_usernames(users_file),
        )

        contents = destination.read_text(encoding="utf-8-sig")
        self.assertEqual(
            "用户,发起总数,成功 completed,失败 failed,cancelled\nwangxi,4,2,1,1\n",
            contents.replace("\r\n", "\n"),
        )
        self.assertNotIn("worker_lost", contents)


if __name__ == "__main__":
    unittest.main()
