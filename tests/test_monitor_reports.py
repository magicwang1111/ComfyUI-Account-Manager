import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from monitor.reports import Reports
from monitor.source import Source
from monitor.store import Store, SyncEngine
from test_monitor_sync import insert_job, make_source


def shanghai(text):
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()


class MonitorReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "scheduler.sqlite3"
        make_source(self.source)
        self.store = Store(self.root / "monitor.sqlite3")
        self.reports = Reports(self.store)
        self.engine = SyncEngine(Source(self.source), self.store, batch_size=200)
        self.accounts = {uid: {"username": name} for uid, name in (("A", "甲"), ("B", "乙"), ("C", "无任务"))}
        self.start = shanghai("2026-12-07T00:00:00")
        self.end = shanghai("2026-12-08T00:00:00")
        self.params = {"from": str(self.start), "to": str(self.end)}

    def test_request_source_survives_sync_filter_and_reopen(self):
        with closing(sqlite3.connect(self.source)) as db:
            for key in ('request_source','retry_source'):
                db.execute(f'ALTER TABLE scheduler_jobs ADD COLUMN {key} TEXT')
        for channel in ('web','api','internal',None):
            insert_job(self.source,str(channel),request_source=channel,retry_source='api' if channel=='web' else None)
        self.engine.tick()
        reports=Reports(Store(self.store.path))
        for channel in ('web','api','internal','unknown'):
            result=reports.jobs({'request_source':channel},self.accounts)
            self.assertEqual(result['total'],1)
            self.assertEqual(result['items'][0]['request_source'],channel)
        self.assertEqual(reports.job('web', self.accounts)['retry_source'],'api')
        with self.assertRaises(ValueError):
            reports.jobs({'request_source':'unrecognised'},self.accounts)

    @unittest.skipUnless(hasattr(__import__('os'),'geteuid'),'Linux shared sampler')
    def test_port_source_rejects_old_process_or_sample(self):
        import os, hashlib
        from monitor.collector import ingress_snapshot
        key=hashlib.sha256(os.fsencode((self.root/'port_leases.sqlite3').resolve())).hexdigest()[:24]
        folder=self.root/f'am-pressure-{os.geteuid()}-{key}'
        folder.mkdir()
        instance=dict(port=8180,pid=12,connection='online')
        sample=dict(instance,at=100,sources=dict(counts=dict(api=2),recent=[[99,'u','api','poll']]))
        (folder/'health-8180.json').write_text(json.dumps(sample))
        self.assertEqual(ingress_snapshot(self.source,instance,101,self.root)['counts']['api'],2)
        self.assertIsNone(ingress_snapshot(self.source,instance,112,self.root))
        self.assertIsNone(ingress_snapshot(self.source,dict(instance,pid=13),101,self.root))

    def fixed(self):
        for pid, uid, submit, begin, finish, status in [
            ("J1", "A", "2026-12-06T23:59:50", "2026-12-07T00:00:00", "2026-12-07T00:00:20", "completed"),
            ("J2", "A", "2026-12-07T09:00:00", "2026-12-07T09:00:10", "2026-12-07T09:02:00", "completed"),
            ("J3", "A", "2026-12-07T09:00:00", "2026-12-07T09:00:30", "2026-12-07T09:01:00", "failed"),
            ("J4", "B", "2026-12-07T10:00:00", None, "2026-12-07T10:00:05", "cancelled"),
            ("J5", "B", "2026-12-07T11:00:00", "2026-12-07T11:00:20", "2026-12-07T11:01:00", "worker_lost"),
            ("J6", "B", "2026-12-07T23:59:50", "2026-12-07T23:59:55", None, "waiting"),
            ("J7", "B", "2026-12-08T00:00:00", None, None, "queued"),
        ]:
            insert_job(self.source, pid, uid, status, shanghai(submit), shanghai(begin) if begin else None,
                       shanghai(finish) if finish else None, wait_round=1 if pid == "J2" else 0)
        self.engine.tick()

    def test_plan_6_6_fixed_counts_and_raw_sample_percentiles(self):
        self.fixed()
        series = self.reports.series(self.params)
        summary = series["summary"]
        self.assertEqual(5, summary["submitted"])
        self.assertEqual(2, summary["active_users"])
        self.assertEqual((2, 1, 1, 1), tuple(summary[k] for k in ("completed", "failed", "cancelled", "worker_lost")))
        self.assertAlmostEqual(1 / 3, summary["success_rate"])
        self.assertEqual(16.25, summary["queue_avg"])
        self.assertEqual(30, summary["queue_p95"])
        self.assertEqual(61.25, summary["duration_avg"])
        self.assertEqual(120, summary["duration_p95"])
        self.assertEqual(1, summary["cohort_completed"])
        users = {row["owner_id"]: row for row in self.reports.users(self.params, self.accounts)["items"]}
        self.assertEqual(0.5, users["A"]["success_rate"])
        self.assertEqual(0, users["B"]["success_rate"])
        self.assertIsNone(users["C"]["success_rate"])
        self.assertEqual(0, users["C"]["submitted"])
        self.assertEqual(1, users["B"]["queued"], "current counts are independent of date cohort")
        self.assertEqual(1, users["B"]["waiting"])
        day = self.reports.series({**self.params, "grain": "day"})
        self.assertEqual(1, len(day["buckets"]))
        self.assertEqual(2, day["buckets"][0]["completed"])

    def test_account_rename_deleted_account_and_empty_users(self):
        self.fixed()
        renamed = {**self.accounts, "A": {"username": "改名后"}}
        renamed.pop("B")
        users = self.reports.users({**self.params, "sort": "username", "direction": "asc"}, renamed)
        self.assertEqual(3, users["total"])
        lookup = {r["owner_id"]: r for r in users["items"]}
        self.assertEqual("改名后", lookup["A"]["username"])
        self.assertTrue(lookup["B"]["deleted_user"])
        self.assertEqual(3, lookup["B"]["submitted"])
        self.assertFalse(lookup["C"]["deleted_user"])
        self.assertEqual(1, self.reports.users({"search": "改名"}, renamed)["total"])

    def test_editor_label_preserves_exact_owner_filters(self):
        owner = 'editor:A'
        accounts = {**self.accounts, 'A': {'username': 'admin1', 'admin': True}}
        for uid in (owner, 'A', 'editor:B', 'editor:missing', 'missing'):
            insert_job(self.source, 'job-' + uid, uid, 'failed', self.start, self.start, self.start + 1)
        self.engine.tick()
        query = dict(self.params, owner_id=owner)
        jobs = self.reports.jobs(query, accounts)
        self.assertEqual(jobs['total'], 1)
        users = self.reports.users(dict(self.params, search='ADMIN1（画布）'), accounts)
        self.assertEqual(users['total'], 1)
        user = users['items'][0]
        for row in (user, user['last_abnormal'], jobs['items'][0], self.reports.job('job-' + owner, accounts)):
            self.assertEqual((row['owner_id'], row['username'], row['deleted_user']), (owner, 'admin1（画布）', False))
        self.assertEqual(self.reports.users(query, accounts)['items'][0]['submitted'], 1)
        self.assertEqual(self.reports.series(query)['summary']['submitted'], 1)
        self.assertEqual(self.reports.job('job-A', accounts)['username'], 'admin1')
        for uid in ('editor:B', 'editor:missing', 'missing'):
            self.assertTrue(self.reports.job('job-' + uid, accounts)['deleted_user'])
        self.assertTrue(self.reports.job('job-' + owner, self.accounts)['deleted_user'])

    def test_keyset_pagination_is_stable_with_same_timestamps_and_null_finish(self):
        for pid in ("a", "b", "c", "d", "e"):
            insert_job(self.source, pid)
        insert_job(self.source, "no-end", status="failed", finished_at=None)
        self.engine.tick()
        ids, cursor = [], None
        while True:
            params = {"time_basis": "finished", "limit": "2"}
            if cursor:
                params["cursor"] = cursor
            result = self.reports.jobs(params, self.accounts)
            ids.extend(row["prompt_id"] for row in result["items"])
            cursor = result["next_cursor"]
            if cursor is None:
                break
        self.assertEqual(["e", "d", "c", "b", "a", "no-end"], ids)
        self.assertEqual(6, len(set(ids)))

    def test_filters_are_combined_and_invalid_sql_input_never_changes_query(self):
        self.fixed()
        result = self.reports.jobs({**self.params, "owner_id": "A", "status": "abnormal", "ingress_port": "8180", "worker_port": "8181"}, self.accounts)
        self.assertEqual(["J3"], [row["prompt_id"] for row in result["items"]])
        self.assertEqual(0, self.reports.jobs({"owner_id": "A' OR 1=1 --"}, self.accounts)["total"])
        self.assertEqual(0, self.reports.jobs({"prompt_id": "' OR 1=1 --"}, self.accounts)["total"])
        for params in ({"status": "unknown-status"}, {"worker_port": "8180 OR 1=1"}, {"limit": "201"},
                       {"time_basis": "finished_at;DROP TABLE jobs"}, {"cursor": "garbage"},
                       {"reason_code": "secret"}, {"from": "nan"}, {"from": "5", "to": "4"}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.reports.jobs(params, self.accounts)
        with self.assertRaises(ValueError):
            self.reports.users({"sort": "submitted; DROP TABLE jobs"}, self.accounts)

    def test_missing_and_negative_times_are_excluded_not_zero(self):
        insert_job(self.source, "invalid", submitted_at=100, started_at=90, finished_at=99)
        insert_job(self.source, "missing", status="failed", submitted_at=100, started_at=None, finished_at=None)
        self.engine.tick()
        series = self.reports.series({"from": "1", "to": "200"})
        self.assertIsNone(series["summary"]["queue_avg"])
        self.assertIsNone(series["summary"]["duration_p95"])
        self.assertEqual(1, series["summary"]["invalid_queue_samples"])
        self.assertEqual(2, series["summary"]["invalid_duration_samples"])
        self.assertIsNone(self.reports.job("invalid", self.accounts)["total_seconds"])

    def test_nonfinite_business_times_never_reach_json_or_percentiles(self):
        insert_job(self.source, "infinite", submitted_at=100, started_at=float("inf"), finished_at=float("inf"))
        insert_job(self.source, "bad-submission", submitted_at=float("inf"), started_at=120, finished_at=130)
        self.engine.tick()
        row = self.reports.job("infinite", self.accounts)
        self.assertIsNone(row["started_at"])
        self.assertIsNone(row["finished_at"])
        self.assertTrue(row["invalid_queue_time"])
        series = self.reports.series({"from": "1", "to": "200"})
        self.assertIsNone(series["summary"]["queue_avg"])
        self.assertIsNone(series["summary"]["duration_avg"])
        self.assertEqual(1, series["summary"]["invalid_queue_samples"])
        self.assertEqual(1, series["summary"]["invalid_duration_samples"])
        for data in (series, self.reports.jobs({}, self.accounts), self.reports.users({}, self.accounts)):
            json.dumps(data, allow_nan=False)

    def test_empty_statistics_and_occupancy_sort_before_pagination(self):
        self.engine.tick()
        summary = self.reports.series(self.params)["summary"]
        self.assertEqual(0, summary["submitted"])
        self.assertIsNone(summary["success_rate"])
        self.assertIsNone(summary["queue_avg"])
        users = self.reports.users({"sort": "occupancy_seconds", "limit": "1"}, self.accounts, {"B": 20})
        self.assertEqual("B", users["items"][0]["owner_id"])
        self.assertEqual(20, users["items"][0]["occupancy_seconds"])
        self.assertEqual(3, users["total"])

    def test_user_series_filters_tasks_and_recomputes_distinct_users(self):
        self.fixed()
        series = self.reports.series({**self.params, "owner_id": "A"})
        self.assertEqual(2, series["summary"]["submitted"])
        self.assertEqual(1, series["summary"]["active_users"])
        self.assertEqual(2, series["summary"]["completed"])
        self.assertEqual(0.5, series["summary"]["success_rate"])
        self.assertEqual(1, sum(bucket["active_users"] for bucket in series["buckets"]))


if __name__ == "__main__":
    unittest.main()
