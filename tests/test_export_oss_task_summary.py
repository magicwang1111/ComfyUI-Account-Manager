import datetime as dt
import importlib.util
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path


MODULE_PATH = Path(__file__).parents[1] / "admin" / "export_oss_task_summary.py"
SPEC = importlib.util.spec_from_file_location("export_oss_task_summary", MODULE_PATH)
report = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(report)


class OssTaskSummaryTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.scheduler = self.root / "scheduler.sqlite3"
        self.history = self.root / "history.sqlite3"
        self.users = self.root / "users_db.json"
        self.users.write_text(
            json.dumps({"owner-1": {"username": "wangxi", "password": "secret"}}),
            encoding="utf-8",
        )
        with closing(sqlite3.connect(self.scheduler)) as connection:
            connection.executescript(
                """
                CREATE TABLE scheduler_jobs (
                    prompt_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    submitted_at REAL NOT NULL,
                    error TEXT
                );
                CREATE TABLE scheduler_cloud_artifacts (
                    id INTEGER PRIMARY KEY,
                    prompt_id TEXT NOT NULL,
                    ordinal INTEGER NOT NULL,
                    public_url TEXT,
                    upload_status TEXT NOT NULL
                );
                """
            )
        with closing(sqlite3.connect(self.history)) as connection:
            connection.execute(
                """
                CREATE TABLE history (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    prompt_id TEXT NOT NULL UNIQUE,
                    owner_id TEXT NOT NULL,
                    data TEXT NOT NULL
                )
                """
            )

    def tearDown(self):
        self.temporary_directory.cleanup()

    def add_history(self, prompt_id, timestamp_ms, status="success", error=None):
        messages = [["execution_start", {"timestamp": timestamp_ms}]]
        if error:
            messages.append(
                ["execution_error", {"timestamp": timestamp_ms + 1, "exception_message": error}]
            )
        data = json.dumps({"status": {"status_str": status, "messages": messages}})
        with closing(sqlite3.connect(self.history)) as connection:
            with connection:
                connection.execute(
                    "INSERT INTO history(prompt_id, owner_id, data) VALUES (?, ?, ?)",
                    (prompt_id, "owner-1", data),
                )

    def test_only_uploaded_public_urls_are_exported(self):
        self.add_history("job-1", 1_700_000_000_000)
        with closing(sqlite3.connect(self.scheduler)) as connection:
            with connection:
                connection.executemany(
                    """
                    INSERT INTO scheduler_cloud_artifacts(
                        prompt_id, ordinal, public_url, upload_status
                    ) VALUES (?, ?, ?, ?)
                    """,
                    [
                        ("job-1", 2, "https://oss.example/second.mp4", "uploaded"),
                        ("job-1", 1, "https://oss.example/first.png", "uploaded"),
                        ("job-1", 3, "https://oss.example/pending.png", "pending"),
                        ("job-1", 4, None, "uploaded"),
                    ],
                )

        start = dt.datetime(2023, 11, 13, tzinfo=report.TIMEZONE)
        end = start + dt.timedelta(days=7)
        rows = report.collect_rows(
            self.scheduler, self.history, self.users, start, end
        )

        self.assertEqual("wangxi", rows[0]["username"])
        self.assertEqual(
            "生成状态：成功\n"
            "OSS链接：https://oss.example/first.png\n"
            "https://oss.example/second.mp4",
            rows[0]["task_result"],
        )

    def test_missing_oss_and_generation_failure_are_independent(self):
        raw_reason = "  private failure reason\nsecond line  "
        self.add_history(
            "failed-job", 1_700_000_000_000, status="error", error=raw_reason
        )
        self.add_history("success-job", 1_700_000_001_000, status="success")
        start = dt.datetime(2023, 11, 13, tzinfo=report.TIMEZONE)
        end = start + dt.timedelta(days=7)

        rows = report.collect_rows(
            self.scheduler, self.history, self.users, start, end
        )
        by_id = {row["task_id"]: row for row in rows}

        self.assertEqual(
            "生成状态：成功\nOSS链接：缺失",
            by_id["success-job"]["task_result"],
        )
        self.assertEqual(
            "生成状态：失败\nOSS链接：缺失\n失败原因原文：\n" + raw_reason,
            by_id["failed-job"]["task_result"],
        )

    def test_scheduler_submitted_time_overrides_history_time(self):
        self.add_history("job-1", 1_700_000_000_000)
        submitted = dt.datetime(2026, 8, 27, 12, tzinfo=report.TIMEZONE)
        with closing(sqlite3.connect(self.scheduler)) as connection:
            with connection:
                connection.execute(
                    "INSERT INTO scheduler_jobs(prompt_id, owner_id, status, submitted_at) VALUES (?, ?, ?, ?)",
                    ("job-1", "owner-1", "completed", submitted.timestamp()),
                )

        start = dt.datetime(2026, 8, 24, tzinfo=report.TIMEZONE)
        end = start + dt.timedelta(days=7)
        rows = report.collect_rows(
            self.scheduler, self.history, self.users, start, end
        )

        self.assertEqual(submitted.isoformat(), rows[0]["task_time"])

    def test_csv_has_exactly_the_requested_nine_columns(self):
        destination = self.root / "report.csv"
        report.write_csv(
            destination,
            [
                {
                    "username": "wangxi",
                    "task_id": "job-1",
                    "task_time": "2026-08-27T12:00:00+08:00",
                    "task_result": "生成状态：成功\nOSS链接：缺失",
                }
            ],
        )

        contents = destination.read_text(encoding="utf-8-sig").replace("\r\n", "\n")
        self.assertEqual(
            "用户名,任务id,任务时间,输入参考资产,具体模型,模型模式,视频时长（秒）,分辨率,任务结果（视频/图片）\n"
            'wangxi,job-1,2026-08-27T12:00:00+08:00,,,,,,"生成状态：成功\n'
            'OSS链接：缺失"\n',
            contents,
        )

    def test_scheduler_tasks_without_history_are_not_omitted(self):
        start = dt.datetime(2026, 10, 12, tzinfo=report.TIMEZONE)
        end = start + dt.timedelta(days=7)
        reason = "Reference video duration must be between 2 and 15 seconds.\n"
        serialized = "\n".join([
            repr(("execution_start", {"timestamp": 1})),
            repr(("execution_error", {"exception_message": reason,
                                      "current_inputs": {"prompt": "do not export inputs"}})),
        ])
        with closing(sqlite3.connect(self.scheduler)) as connection:
            with connection:
                connection.executemany(
                    "INSERT INTO scheduler_jobs VALUES (?, ?, ?, ?, ?)",
                    [(status, "owner-1", status, start.timestamp(), error) for status, error in [
                        ("completed", None), ("failed", serialized),
                        ("cancelled", None), ("worker_lost", "Worker process restarted"),
                    ]] + [("next-week", "owner-1", "completed", end.timestamp(), None)],
                )
                connection.execute(
                    "INSERT INTO scheduler_cloud_artifacts VALUES (1, 'completed', 1, ?, 'uploaded')",
                    ("https://oss.example/recovered.mp4",),
                )
        rows = report.collect_rows(self.scheduler, self.history, self.users, start, end)
        by_id = {row["task_id"]: row for row in rows}
        self.assertEqual(set(by_id), {"completed", "failed", "cancelled", "worker_lost"})
        self.assertEqual(by_id["completed"]["task_result"],
                         "生成状态：成功\nOSS链接：https://oss.example/recovered.mp4")
        self.assertEqual(by_id["failed"]["task_result"],
                         "生成状态：失败\nOSS链接：缺失\n失败原因原文：\n" + reason)
        self.assertIn("生成状态：已取消", by_id["cancelled"]["task_result"])
        self.assertIn("生成状态：执行中断", by_id["worker_lost"]["task_result"])
        self.assertIn("Worker process restarted", by_id["worker_lost"]["task_result"])
        self.assertTrue(all(row["username"] == "wangxi" for row in rows))

    def test_merge_preserves_history_only_jobs_and_scheduler_authority(self):
        start = dt.datetime(2026, 10, 12, tzinfo=report.TIMEZONE)
        end = start + dt.timedelta(days=7)
        self.add_history("legacy", start.timestamp() * 1000)
        self.add_history("both", start.timestamp() * 1000)
        self.add_history("outside", start.timestamp() * 1000)
        with closing(sqlite3.connect(self.scheduler)) as connection:
            with connection:
                connection.executemany("INSERT INTO scheduler_jobs VALUES (?, ?, ?, ?, ?)", [
                    ("both", "deleted-user", "failed", start.timestamp() + 60, "plain failure"),
                    ("outside", "owner-1", "completed", end.timestamp(), None),
                ])
        rows = report.collect_rows(self.scheduler, self.history, self.users, start, end)
        self.assertEqual([row["task_id"] for row in rows], ["both", "legacy"])
        self.assertEqual(rows[0]["username"], "deleted-user")
        self.assertIn("生成状态：失败", rows[0]["task_result"])
        self.assertIn("plain failure", rows[0]["task_result"])

    def test_previous_week_is_monday_to_monday_in_shanghai(self):
        now = dt.datetime(2026, 8, 27, 12, tzinfo=report.TIMEZONE)
        start, end = report.previous_week(now)
        self.assertEqual(dt.datetime(2026, 8, 17, tzinfo=report.TIMEZONE), start)
        self.assertEqual(dt.datetime(2026, 8, 24, tzinfo=report.TIMEZONE), end)

    def test_default_base_uses_first_directory_with_all_databases(self):
        incomplete = self.root / "incomplete"
        complete = self.root / "complete"
        incomplete.mkdir()
        complete.mkdir()
        (incomplete / "scheduler.sqlite3").touch()
        for filename in report.DATABASE_FILENAMES:
            (complete / filename).touch()

        self.assertEqual(
            complete,
            report.find_default_base((incomplete, complete)),
        )

    def test_server_id_is_safe_for_a_filename(self):
        self.assertEqual(
            "autodl-container-895c488ec1-be4f7433",
            report.server_id("  autodl-container-895c488ec1-be4f7433  "),
        )
        self.assertEqual("cpu-server-1", report.server_id("cpu server/1"))
        self.assertEqual("unknown-server", report.server_id("..."))


if __name__ == "__main__":
    unittest.main()
