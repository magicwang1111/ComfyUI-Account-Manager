import gzip
import hashlib
import importlib.util
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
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


Scheduler = load("scheduler_store_retention", ROOT / "utils" / "scheduler_store.py").SchedulerStore
cloud_calls = load("cloud_calls_retention", ROOT / "utils" / "cloud_calls.py")
tool = load("api_log_retention", ROOT / "tools" / "api_log_retention.py")

DAY = 86400


class FakeStore:
    def __init__(self, root, corrupt=False):
        self.root = Path(root)
        self.corrupt = corrupt
        self.keys = []

    def put(self, key, path):
        target = self.root / key
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
        self.keys.append(key)
        digest = hashlib.md5(Path(path).read_bytes()).hexdigest()
        return "0" * 32 if self.corrupt else digest

    def get(self, key, path):
        shutil.copyfile(self.root / key, path)


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.database = str(self.root / "scheduler.sqlite3")
        self.store = Scheduler(self.database)
        self.ledger = cloud_calls.CloudCallStore(self.database)
        self.now = time.time()
        self.add("done", 40, "GET", 200)            # normal, old        -> delete
        self.add("done", 10, "GET", 200)            # normal, recent     -> keep
        self.add("done", 40, "GET", 500)            # error, 40 days     -> keep (90 d)
        self.add("done", 100, "GET", 500)           # error, 100 days    -> delete
        self.add("done", 100, "POST", 200)          # submission, 100 d  -> delete
        self.add("done", 60, "POST", 200)           # submission, 60 d   -> delete (30 d)
        self.add("done", 20, "POST", 200)           # submission, 20 d   -> keep
        self.add("active", 40, "GET", 200)          # active prompt      -> keep
        self.add("unknown", 100, "POST", 200)       # unknown submission -> keep
        self.store.enqueue((0, "active", {}, {}, [], {}), "alice", 8180)
        call = self.ledger.stage("unknown", "alice", "1", 0, 0, "opc", "1", "fp")
        self.ledger.begin_submission(call["call_id"], "w")
        self.ledger.record_submission_unknown(call["call_id"], "lost")
        self.out = self.root / "archive"

    def test_windowed_plan_preserves_protection_and_cursor(self):
        full = tool.plan(self.database, self.now)
        after = 0
        selected = []
        for _ in range(4):
            page = tool.plan(self.database, self.now, after_sequence=after, scan_rows=3)
            selected.extend(page['sequences'])
            after = page['last_sequence']
        self.assertEqual(after, full['last_sequence'])
        self.assertEqual(selected, full['sequences'])
        with self.assertRaises(ValueError):
            tool.plan(self.database, scan_rows=0)

    def add(self, prompt, days, method, status):
        self.store.record_api_call(
            prompt_id=prompt, recorded_at=self.now - days * DAY, client="requests", method=method,
            url=f"https://api.example/{prompt}/{days}", request_headers="{}", request_body=b"\x00req",
            response_status=status, response_headers="{}", response_body=b'{"status":"RUNNING"}',
            error=None,
        )

    def rows(self, database=None):
        with closing(sqlite3.connect(database or self.database)) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute("SELECT * FROM scheduler_api_logs ORDER BY sequence")]

    def planned(self):
        data = tool.plan(self.database, now=self.now)
        self.out.mkdir(exist_ok=True)
        (self.out / "plan.json").write_text(json.dumps(data), encoding="utf-8")
        return data

    def test_plan_follows_the_30_and_90_day_policy_and_protects_active_prompts(self):
        data = self.planned()
        self.assertEqual([1, 4, 5, 6], data["sequences"])
        stats = data["stats"]
        self.assertEqual(3, stats["normal_delete"]["rows"])
        self.assertEqual(1, stats["diagnostic_delete"]["rows"])
        self.assertEqual(2, stats["protected_keep"]["rows"])
        self.assertEqual(3, stats["recent_keep"]["rows"])
        self.assertEqual(9, len(self.rows()), "planning deletes nothing")

    def test_archive_is_verified_and_tampering_is_detected(self):
        manifest = tool.archive(self.database, self.planned(), self.out, chunk_rows=2)
        self.assertEqual(4, manifest["archived_rows"])
        self.assertEqual(2, len(manifest["chunks"]))
        chunk = self.out / manifest["chunks"][0]["file"]
        records = list(tool.read_chunk(chunk))
        records[0]["url"] = "tampered"
        with gzip.open(chunk, "wt", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(record) + "\n")
        with self.assertRaises(ValueError):
            tool.verify_chunk(chunk, manifest["chunks"][0])

    def test_upload_checks_md5_and_restores_samples(self):
        tool.archive(self.database, self.planned(), self.out, chunk_rows=2)
        remote = FakeStore(self.root / "oss")
        manifest = tool.upload(self.database, self.out, remote, "backup/api-logs/test")
        self.assertTrue(manifest["verified_remote"])
        self.assertIn("backup/api-logs/test/manifest.json", remote.keys)
        self.assertTrue(all(chunk.get("restore_checked") for chunk in manifest["chunks"]))

    def test_an_interrupted_upload_resumes_without_reuploading(self):
        tool.archive(self.database, self.planned(), self.out, chunk_rows=1)
        remote = FakeStore(self.root / "oss")
        original = remote.put
        calls = []

        def flaky(key, path):
            calls.append(key)
            if len(calls) == 3:
                raise ConnectionError("network dropped")
            return original(key, path)

        remote.put = flaky
        with self.assertRaises(ConnectionError):
            tool.upload(self.database, self.out, remote, "p")
        uploaded = sum(1 for c in tool.load_manifest(self.out)["chunks"] if c.get("oss_key"))
        self.assertEqual(2, uploaded, "progress is saved after every chunk")

        remote.put = original
        calls.clear()
        remote.keys.clear()
        manifest = tool.upload(self.database, self.out, remote, "p")
        self.assertTrue(manifest["verified_remote"])
        self.assertEqual(["p/chunk-000003.jsonl.gz", "p/chunk-000004.jsonl.gz", "p/manifest.json"], remote.keys)

    def test_the_throttle_caps_bytes_per_second(self):
        import io

        clock = [0.0]
        slept = []
        reader = tool._Throttled(io.BytesIO(b"x" * 3_000_000), 1_000_000,
                                 clock=lambda: clock[0],
                                 sleep=lambda s: (slept.append(s), clock.__setitem__(0, clock[0] + s)))
        while reader.read(1 << 20):
            pass
        self.assertAlmostEqual(3.0, clock[0], places=1)

    def test_a_wrong_remote_checksum_blocks_upload_and_delete(self):
        tool.archive(self.database, self.planned(), self.out)
        with self.assertRaises(SystemExit):
            tool.upload(self.database, self.out, FakeStore(self.root / "oss", corrupt=True), "p")
        with self.assertRaises(SystemExit):
            tool.delete(self.database, self.out)
        self.assertEqual(9, len(self.rows()), "nothing deleted without a verified archive")

    def test_delete_removes_only_archived_rows_and_rechecks_protection(self):
        tool.archive(self.database, self.planned(), self.out, chunk_rows=2)
        tool.upload(self.database, self.out, FakeStore(self.root / "oss"), "p")
        # Prompt "done" gets a delivery retry after planning: its rows must stay.
        self.store.record_api_call(prompt_id="late", recorded_at=self.now - 200 * DAY, client="requests",
                                   method="GET", url="u", request_headers="{}", response_status=200,
                                   response_headers="{}")
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("CREATE TABLE scheduler_delivery_retries (prompt_id TEXT, state TEXT)")
            db.execute("INSERT INTO scheduler_delivery_retries VALUES ('done', 'retryable')")
            db.commit()

        result = tool.delete(self.database, self.out, batch=1, pause=0)

        self.assertEqual(0, result["deleted"])
        self.assertEqual(4, result["kept_on_recheck"])
        self.assertEqual(10, len(self.rows()), "the unarchived old row is not touched either")

    def test_delete_then_restore_round_trips_exactly(self):
        before = self.rows()
        tool.archive(self.database, self.planned(), self.out, chunk_rows=2)
        tool.upload(self.database, self.out, FakeStore(self.root / "oss"), "p")

        result = tool.delete(self.database, self.out, batch=2, pause=0)
        self.assertEqual(4, result["deleted"])
        self.assertEqual([2, 3, 7, 8, 9], [row["sequence"] for row in self.rows()])
        self.assertEqual(0, tool.delete(self.database, self.out)["deleted"], "resumable and idempotent")

        self.assertEqual(4, tool.restore(self.database, self.out))
        self.assertEqual(before, self.rows())

    def test_protected_tables_are_never_written(self):
        tool.archive(self.database, self.planned(), self.out)
        tool.upload(self.database, self.out, FakeStore(self.root / "oss"), "p")
        with closing(sqlite3.connect(self.database)) as db:
            snapshot = {t: db.execute(f"SELECT * FROM {t}").fetchall()
                        for t in ("scheduler_jobs", "scheduler_cloud_calls")}
        tool.delete(self.database, self.out, pause=0)
        with closing(sqlite3.connect(self.database)) as db:
            for table, rows in snapshot.items():
                self.assertEqual(rows, db.execute(f"SELECT * FROM {table}").fetchall(), table)


if __name__ == "__main__":
    unittest.main()
