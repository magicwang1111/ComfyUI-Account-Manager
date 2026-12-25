import gzip
import hashlib
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
from contextlib import closing
from dataclasses import replace
from pathlib import Path


ROOT = Path(__file__).parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


cloud = load_module("test_cloud_archive_module", ROOT / "utils" / "cloud_archive.py")
scheduler_module = load_module(
    "test_cloud_scheduler_store", ROOT / "utils" / "scheduler_store.py"
)
history_module = load_module(
    "test_cloud_history_store", ROOT / "utils" / "history_store.py"
)


class FakeBackend:
    def __init__(self, fail=False):
        self.fail = fail
        self.objects = {}
        self.calls = []

    def upload_file(
        self,
        key,
        path,
        content_type,
        content_encoding=None,
        cache_control=None,
        sha256=None,
        private=False,
    ):
        self.calls.append(
            (key, content_type, content_encoding, cache_control, sha256, private)
        )
        if self.fail:
            raise RuntimeError("simulated OSS outage")
        with open(path, "rb") as source:
            data = source.read()
        self.objects[key] = data
        return {"etag": "fake-etag", "oss_crc64": "123", "content_length": len(data)}


class CloudArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.output = self.root / "output"
        self.temp_output = self.root / "temp"
        self.output.mkdir()
        self.temp_output.mkdir()
        self.scheduler_db = self.root / "scheduler.sqlite3"
        self.history_db = self.root / "history.sqlite3"
        self.scheduler = scheduler_module.SchedulerStore(os.fspath(self.scheduler_db))
        self.history = history_module.HistoryStore(os.fspath(self.history_db))
        self.config = cloud.CloudArchiveConfig(
            enabled=True,
            server_id="seetacloud-5090x2",
            region="cn-hangzhou",
            endpoint="oss-cn-hangzhou.aliyuncs.com",
            bucket="goumee-coze",
            prefix="Goumee-ComfyUI-Server-Data",
            public_base_url="https://goumee-coze.oss-cn-hangzhou.aliyuncs.com",
            staging_dir=os.fspath(self.root / "staging"),
            checkpoint_dir=os.fspath(self.root / "checkpoints"),
        )

    def tearDown(self):
        self.temp.cleanup()

    def add_job(self, prompt_id="prompt-1", status="completed", worker_port=6009):
        item = (0.0, prompt_id, {"1": {"class_type": "Test"}}, {}, ["1"], {})
        self.scheduler.enqueue(item, "owner-1", 6006)
        with closing(sqlite3.connect(self.scheduler_db)) as connection:
            with connection:
                connection.execute(
                    """
                    UPDATE scheduler_jobs
                    SET status=?, worker_port=?, started_at=100, finished_at=200,
                        payload=?, error=?
                    WHERE prompt_id=?
                    """,
                    (
                        status,
                        worker_port,
                        '{"raw":"payload"}',
                        "failure detail" if status == "failed" else None,
                        prompt_id,
                    ),
                )

    def history_item(self, filename=None, asset_id=None):
        output = {}
        if filename:
            output.update({"filename": filename, "subfolder": "", "type": "output"})
        if asset_id:
            output["id"] = asset_id
        return {
            "outputs": {"1": {"images": [output] if output else []}},
            "status": {"status_str": "success", "completed": True},
            "user_id": "owner-1",
        }

    def manager(self, backend=None):
        return cloud.CloudArchiveManager(
            self.config,
            os.fspath(self.scheduler_db),
            os.fspath(self.history_db),
            os.fspath(self.output),
            os.fspath(self.temp_output),
            os.fspath(ROOT),
            backend=backend or FakeBackend(),
            start_worker=False,
        )

    def test_idle_scan_does_not_attempt_writer(self):
        manager = self.manager()
        with closing(sqlite3.connect(self.scheduler_db)) as db:
            db.execute('BEGIN IMMEDIATE')
            manager.store.busy_timeout_ms = 20
            self.assertFalse(manager._upload_next())

    def test_migration_is_idempotent_and_duplicate_enqueue_is_idempotent(self):
        self.add_job()
        store = cloud.CloudArchiveStore(os.fspath(self.scheduler_db))
        cloud.CloudArchiveStore(os.fspath(self.scheduler_db))
        artifact = {
            "source_kind": "local_output",
            "source_path": os.fspath(self.output / "a.png"),
            "source_url": None,
            "filename": "a.png",
            "mime_type": "image/png",
            "reference": {},
            "output_path": "outputs/1",
        }
        store.enqueue_task(self.config, "prompt-1", "owner-1", 6009, "completed", 200, [artifact])
        store.enqueue_task(self.config, "prompt-1", "owner-1", 6009, "completed", 200, [artifact])
        self.assertEqual(1, len(store.artifacts("prompt-1")))

    def test_discovery_only_walks_outputs_and_supports_fullpath_and_remote_url(self):
        local = self.output / "result.mp4"
        local.write_bytes(b"video")
        history = {
            "prompt": {"input": "https://example.com/input.mp4"},
            "outputs": {
                "1": {"videos": [{"fullpath": os.fspath(local)}]},
                "2": {"url": "https://cdn.example.com/final.mp4"},
            },
        }
        found = cloud.discover_artifacts(
            history, os.fspath(self.output), os.fspath(self.temp_output)
        )
        self.assertEqual(["local_output", "remote_url"], [row["source_kind"] for row in found])
        self.assertNotIn("input.mp4", json.dumps(found))

    def test_input_previews_are_not_outputs_even_with_matching_files(self):
        local = self.output / "same.mp4"
        local.write_bytes(b"output")
        preview = {"filename": local.name, "type": "input", "metadata": {
            "url": "https://example.org/private.mp4"}}
        refs = [preview, dict(preview, type=" INPUT ", fullpath=str(local))]
        item = {"outputs": {"1": {"images": refs}}}
        self.assertEqual([], cloud.discover_artifacts(item, self.output, self.temp_output))
        refs.append({"filename": local.name, "type": "output"})
        found = cloud.discover_artifacts(item, self.output, self.temp_output)
        self.assertEqual(["outputs/1/images/2"], [row["output_path"] for row in found])

    def test_legacy_input_cannot_be_uploaded(self):
        self.add_job()
        manager = self.manager(FakeBackend())
        (self.output / "same.mp4").write_bytes(b"private")
        manager.enqueue_completion("prompt-1", "owner-1", 6009, "completed", self.history_item("same.mp4"), 200)
        artifact = manager.store.claim_artifact("worker", 2)
        artifact["reference_data"] = json.dumps({"type": "input"})
        manager._upload_artifact(artifact)
        row = manager.store.artifacts("prompt-1")[0]
        self.assertEqual(cloud.SOURCE_MISSING, row["upload_status"])
        self.assertEqual("input_reference_excluded", row["last_error"])

    def test_public_and_private_object_keys_are_strictly_separated(self):
        media = self.config.media_key("abc", 1, "a b.mp4", 1787639123)
        manifest = self.config.manifest_key("abc")
        self.assertIn("/public/servers/seetacloud-5090x2/", media)
        self.assertEqual(
            "Goumee-ComfyUI-Server-Data/private/jobs/abc/manifest.json.gz", manifest
        )
        self.assertNotIn("private", self.config.public_url(media))

    def test_local_media_and_gzip_manifest_upload_complete_without_deleting_source(self):
        self.add_job()
        source = self.output / "result.png"
        source.write_bytes(b"png-data")
        item = self.history_item("result.png")
        self.history.save("prompt-1", item, 100)
        backend = FakeBackend()
        manager = self.manager(backend)
        self.assertEqual(1, manager.enqueue_completion("prompt-1", "owner-1", 6009, "completed", item, 200))

        artifact = manager.store.claim_artifact("worker", 2)
        manager._upload_artifact(artifact)
        task = manager.store.claim_manifest("worker", 3, 2)
        manager._upload_manifest(task)

        current = manager.store.task("prompt-1")
        self.assertEqual(cloud.CLOUD_COMPLETED, current["cloud_status"])
        self.assertEqual(cloud.UPLOADED, current["manifest_upload_status"])
        self.assertTrue(source.exists())
        manifest_bytes = backend.objects[self.config.manifest_key("prompt-1")]
        manifest = json.loads(gzip.decompress(manifest_bytes))
        self.assertEqual("prompt-1", manifest["export"]["prompt_id"])
        self.assertEqual("uploaded", manifest["artifacts"][0]["upload_status"])
        self.assertEqual("application/gzip", backend.calls[-1][1])
        self.assertIsNone(backend.calls[-1][2])
        self.assertEqual("no-store", backend.calls[-1][3])
        self.assertTrue(backend.calls[-1][5])
        decoded_text = gzip.decompress(manifest_bytes).decode("utf-8")
        self.assertIn('\n  "artifacts":', decoded_text)
        self.assertTrue(decoded_text.endswith("\n"))
        self.assertTrue(manifest_bytes[3] & 0x08)
        embedded_name = manifest_bytes[10:].split(b"\0", 1)[0]
        self.assertEqual(b"manifest.json", embedded_name)

    def test_recovered_video_appends_to_existing_archive_and_refreshes_manifest_once(self):
        self.add_job(status='cancelled')
        manager = self.manager()
        item = self.history_item('old.png')
        (self.output / 'old.png').write_bytes(b'image')
        self.history.save('prompt-1', item, 100)
        manager.enqueue_completion('prompt-1','owner-1',6009,'cancelled',item,200)
        manager._upload_artifact(manager.store.claim_artifact('worker',2))
        manager._upload_manifest(manager.store.claim_manifest('worker',3,2))
        original = manager.store.artifacts('prompt-1')[0]
        (self.output / 'new.mp4').write_bytes(b'video')
        item['outputs']['api_recovery_1'] = {'video':[{'type':'output','filename':'new.mp4'}]}
        self.history.save('prompt-1', item, 100)
        row = dict(prompt_id='prompt-1',owner_id='owner-1',worker_port=6009,job_status='cancelled',finished_at=200)
        manager.enqueue_recovery(row,item)
        manager.enqueue_recovery(row,item)
        self.assertEqual(original,manager.store.artifacts('prompt-1')[0])
        self.assertEqual(2,manager.store.task('prompt-1')['artifact_count'])
        manager._upload_artifact(manager.store.claim_artifact('worker',2))
        manager._upload_manifest(manager.store.claim_manifest('worker',3,2))
        self.assertEqual(2,manager.store.task('prompt-1')['uploaded_count'])
        self.assertEqual(cloud.CLOUD_COMPLETED,manager.store.task('prompt-1')['cloud_status'])

    def test_empty_failed_task_still_uploads_private_manifest(self):
        self.add_job(status="failed")
        item = self.history_item()
        self.history.save("prompt-1", item, 100)
        backend = FakeBackend()
        manager = self.manager(backend)
        manager.enqueue_completion("prompt-1", "owner-1", 6009, "failed", item, 200)
        task = manager.store.claim_manifest("worker", 3, 2)
        manager._upload_manifest(task)
        self.assertEqual(cloud.NO_ARTIFACTS, manager.store.task("prompt-1")["cloud_status"])
        self.assertIn(self.config.manifest_key("prompt-1"), backend.objects)

    def test_missing_historical_output_becomes_source_missing(self):
        self.add_job()
        manager = self.manager(FakeBackend())
        item = self.history_item("missing.png")
        manager.enqueue_completion("prompt-1", "owner-1", 6009, "completed", item, 200)
        artifact = manager.store.claim_artifact("worker", 2)
        manager._upload_artifact(artifact)
        row = manager.store.artifacts("prompt-1")[0]
        self.assertEqual(cloud.SOURCE_MISSING, row["upload_status"])

    def test_manifest_only_repair_is_idempotent_and_refuses_real_missing_output(self):
        backfill = load_module("backfill_test", ROOT / "admin" / "cloud_backfill.py")
        self.add_job()
        item = self.history_item("final.mp4")
        item["outputs"]["1"]["images"].append({"filename": "missing.mp4", "type": "output"})
        self.history.save("prompt-1", item, 100)
        (self.output / "final.mp4").write_bytes(b"verified")
        backend = FakeBackend()
        manager = self.manager(backend)
        manager.enqueue_completion("prompt-1", "owner-1", 6009, "completed", item, 200)
        for _ in range(2):
            manager._upload_artifact(manager.store.claim_artifact("worker", 2))
        manager._upload_manifest(manager.store.claim_manifest("worker", 3, 2))
        with closing(sqlite3.connect(self.scheduler_db)) as db:
            db.row_factory = sqlite3.Row

            def review(apply):
                with db:
                    db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
                    return backfill.review_inputs(cloud, db, "prompt-1", self.config.server_id, apply)

            self.assertEqual("unverified_output", review(True))
            with db:
                db.execute("UPDATE scheduler_cloud_artifacts SET reference_data=? WHERE upload_status=?",
                           (json.dumps({"type": "input", "filename": "missing.mp4"}), cloud.SOURCE_MISSING))
            changes = db.total_changes
            self.assertEqual("manifest_only", review(False))
            self.assertEqual(changes, db.total_changes)
            self.assertFalse(manager.store.reset_failed("prompt-1"))
            argv = ["cloud_backfill", "--review-inputs", "--prompt-id", "prompt-1"]
            with patch.object(backfill, "load_json", return_value={"scheduler_db": str(self.scheduler_db)}), \
                    patch.object(backfill, "build_config", return_value=self.config), \
                    patch.object(sys, "argv", argv), patch("builtins.print") as report:
                self.assertEqual(0, backfill.main())
                report.assert_called_with("prompt-1 action=manifest_only")
                argv.append("--apply-input-repair")
                self.assertEqual(0, backfill.main())
                report.assert_called_with("prompt-1 action=manifest_queued")
                self.assertEqual(0, backfill.main())
                report.assert_called_with("prompt-1 action=not_eligible")
            self.assertFalse(manager.store.reset_failed("prompt-1"))
        manager.enqueue_completion("prompt-1", "owner-1", 6009, "completed", self.history_item("changed.mp4"), 200)
        self.assertEqual("final.mp4", manager.store.artifacts("prompt-1")[0]["filename"])
        self.assertIsNone(manager.store.claim_artifact("worker", 2))
        manager._upload_manifest(manager.store.claim_manifest("worker", 3, 2))
        task = manager.store.task("prompt-1")
        self.assertEqual((cloud.CLOUD_COMPLETED, 1, 0),
                         (task["cloud_status"], task["artifact_count"], task["failed_count"]))
        self.assertEqual(2, len(manager.store.artifacts("prompt-1")))
        self.assertEqual(3, len(backend.calls))

    def test_retry_restored_output_once_without_resetting_running_or_successful_work(self):
        self.add_job()
        manager = self.manager(FakeBackend())
        item = self.history_item("final.mp4")
        self.history.save("prompt-1", item, 100)
        manager.enqueue_completion("prompt-1", "owner-1", 6009, "completed", item, 200)
        manager._upload_artifact(manager.store.claim_artifact("worker", 2))
        manager._upload_manifest(manager.store.claim_manifest("worker", 3, 2))
        (self.output / "final.mp4").write_bytes(b"restored")
        self.assertTrue(manager.store.reset_failed("prompt-1"))
        row = manager.store.claim_artifact("worker", 2)
        self.assertFalse(manager.store.reset_failed("prompt-1"))
        manager._upload_artifact(row)
        manager._upload_manifest(manager.store.claim_manifest("worker", 3, 2))
        self.assertFalse(manager.store.reset_failed("prompt-1"))
        self.assertEqual(cloud.CLOUD_COMPLETED, manager.store.task("prompt-1")["cloud_status"])

    def test_exactly_three_outer_failures_are_terminal(self):
        self.add_job()
        source = self.output / "result.png"
        source.write_bytes(b"png")
        manager = self.manager(FakeBackend(fail=True))
        manager.enqueue_completion(
            "prompt-1", "owner-1", 6009, "completed", self.history_item("result.png"), 200
        )
        for attempt in range(3):
            with closing(sqlite3.connect(self.scheduler_db)) as connection:
                with connection:
                    connection.execute(
                        "UPDATE scheduler_cloud_artifacts SET next_attempt_at=0 WHERE prompt_id='prompt-1'"
                    )
            artifact = manager.store.claim_artifact("worker", 2)
            self.assertIsNotNone(artifact)
            manager._upload_artifact(artifact)
        row = manager.store.artifacts("prompt-1")[0]
        self.assertEqual(3, row["attempt_count"])
        self.assertEqual(cloud.CLOUD_FAILED, row["upload_status"])

    def test_exactly_three_manifest_failures_make_task_cloud_failed(self):
        self.add_job(status="failed")
        manager = self.manager(FakeBackend(fail=True))
        manager.enqueue_completion("prompt-1", "owner-1", 6009, "failed", {}, 200)
        for _ in range(3):
            with closing(sqlite3.connect(self.scheduler_db)) as connection:
                with connection:
                    connection.execute(
                        "UPDATE scheduler_cloud_tasks SET manifest_next_attempt_at=0 WHERE prompt_id='prompt-1'"
                    )
            task = manager.store.claim_manifest("worker", 3, 2)
            self.assertIsNotNone(task)
            manager._upload_manifest(task)
        task = manager.store.task("prompt-1")
        self.assertEqual(3, task["manifest_attempt_count"])
        self.assertEqual("failed", task["manifest_upload_status"])
        self.assertEqual(cloud.CLOUD_FAILED, task["cloud_status"])

    def test_expired_artifact_lease_can_be_taken_over(self):
        self.add_job()
        source = self.output / "result.png"
        source.write_bytes(b"png")
        manager = self.manager(FakeBackend())
        manager.enqueue_completion(
            "prompt-1", "owner-1", 6009, "completed", self.history_item("result.png"), 200
        )
        first = manager.store.claim_artifact("worker-a", 2, lease_seconds=0)
        second = manager.store.claim_artifact("worker-b", 2)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(2, second["attempt_count"])

    def test_final_artifact_lease_expiry_requires_explicit_retry(self):
        self.add_job()
        (self.output / "result.png").write_bytes(b"png")
        manager = self.manager()
        store = manager.store
        manager.enqueue_completion(
            "prompt-1", "owner-1", 6009, "completed", self.history_item("result.png"), 200
        )
        for attempt in range(1, 4):
            artifact = store.claim_artifact("worker", 2, lease_seconds=0)
            self.assertEqual(attempt, artifact["attempt_count"])
        self.assertIsNone(store.claim_artifact("next", 2))
        failed = store.artifacts("prompt-1")[0]
        self.assertEqual(cloud.CLOUD_FAILED, failed["upload_status"])
        self.assertEqual(3, failed["attempt_count"])
        self.assertIsNone(failed["lease_owner"])
        self.assertEqual(1, store.task("prompt-1")["failed_count"])
        manager._upload_next()
        self.assertEqual(cloud.CLOUD_FAILED, store.task("prompt-1")["cloud_status"])
        self.assertTrue(store.reset_failed("prompt-1"))
        retry = store.claim_artifact("next", 2)
        self.assertEqual(1, retry["attempt_count"])
        manager._upload_artifact(retry)
        manager._upload_next()
        self.assertEqual(cloud.CLOUD_COMPLETED, store.task("prompt-1")["cloud_status"])

    def test_worker_honors_custom_artifact_attempt_limit_on_expiry(self):
        self.config = replace(self.config, max_attempts=1)
        self.add_job()
        (self.output / "result.png").write_bytes(b"png")
        manager = self.manager()
        manager.enqueue_completion(
            "prompt-1", "owner-1", 6009, "completed", self.history_item("result.png"), 200
        )
        manager.store.claim_artifact("worker", 2, lease_seconds=0)
        manager._upload_next()
        artifact = manager.store.artifacts("prompt-1")[0]
        self.assertEqual(1, artifact["attempt_count"])
        self.assertEqual(cloud.CLOUD_FAILED, artifact["upload_status"])
        self.assertEqual(cloud.UPLOADED, manager.store.task("prompt-1")["manifest_upload_status"])

    def test_stale_artifact_results_cannot_replace_success(self):
        self.add_job()
        manager = self.manager()
        store = manager.store
        (self.output / "result.png").write_bytes(b"png")
        manager.enqueue_completion("prompt-1", "owner-1", 6009, "completed", self.history_item("result.png"), 200)
        old = store.claim_artifact("same-worker", 2, lease_seconds=0)
        key, expired = old["id"], old["lease_owner"]
        self.assertFalse(store.renew_artifact_lease(key, expired))
        current = store.claim_artifact("same-worker", 2)
        self.assertNotEqual(expired, current["lease_owner"])
        with self.assertLogs(level="WARNING"):
            self.assertFalse(store.artifact_succeeded(key, {}, claim_id=expired))
            manager._upload_artifact(current)
            self.assertFalse(store.artifact_failed(key, "late", 3, claim_id=expired))
            self.assertFalse(store.artifact_source_missing(key, "late", claim_id=expired))
        self.assertEqual(cloud.UPLOADED, store.artifacts("prompt-1")[0]["upload_status"])
        self.assertEqual(1, store.task("prompt-1")["uploaded_count"])

    def test_stale_manifest_results_cannot_replace_success(self):
        self.add_job()
        manager = self.manager()
        store = manager.store
        manager.enqueue_completion("prompt-1", "owner-1", 6009, "completed", {}, 200)
        expired = store.claim_manifest("old", 3, 2, lease_seconds=0)["manifest_lease_owner"]
        self.assertFalse(store.renew_manifest_lease("prompt-1", expired))
        current = store.claim_manifest("new", 3, 2)
        with self.assertLogs(level="WARNING"):
            self.assertFalse(store.manifest_succeeded("prompt-1", {}, claim_id=expired))
            manager._upload_manifest(current)
            self.assertFalse(store.manifest_failed("prompt-1", "late", 3, claim_id=expired))
        self.assertEqual(cloud.UPLOADED, store.task("prompt-1")["manifest_upload_status"])

    def test_final_manifest_crash_can_be_retried_after_expiry(self):
        self.add_job()
        manager = self.manager()
        store = manager.store
        manager.enqueue_completion("prompt-1", "owner-1", 6009, "completed", {}, 200)
        for attempt in range(1, 4):
            task = store.claim_manifest("worker", 3, 2, lease_seconds=0)
            self.assertEqual(attempt, task["manifest_attempt_count"])
        self.assertIsNone(store.claim_manifest("next", 3, 2))
        task = store.task("prompt-1")
        self.assertEqual(cloud.CLOUD_FAILED, task["cloud_status"])
        self.assertEqual("failed", task["manifest_upload_status"])
        self.assertIsNone(task["manifest_lease_owner"])
        self.assertTrue(store.reset_failed("prompt-1"))
        retry = store.claim_manifest("next", 3, 2)
        self.assertEqual(1, retry["manifest_attempt_count"])
        manager._upload_manifest(retry)
        self.assertEqual(cloud.NO_ARTIFACTS, store.task("prompt-1")["cloud_status"])

    def test_ready_manifest_gets_a_turn_under_media_backlog(self):
        manager = self.manager()
        (self.output / "result.png").write_bytes(b"png")
        for number in range(6):
            prompt = f"media-{number}"
            self.add_job(prompt)
            manager.enqueue_completion(prompt, "owner-1", 6009, "completed", self.history_item("result.png"), 200)
        for _ in range(6):
            manager._upload_next()
        self.assertEqual([False, False, False, False, True, False], [call[-1] for call in manager.backend.calls])

    def test_media_still_runs_when_no_manifest_is_ready(self):
        self.add_job()
        manager = self.manager()
        (self.output / "result.png").write_bytes(b"png")
        manager.enqueue_completion("prompt-1", "owner-1", 6009, "completed", self.history_item("result.png"), 200)
        manager._media_streak = 4
        manager._upload_next()
        self.assertEqual(1, manager.store.task("prompt-1")["uploaded_count"])

    def test_archive_scan_shared_and_cursor_handoff(self):
        first, other = self.manager(), self.manager()
        with (patch.object(cloud.time, 'time', return_value=1000) as now,
              patch.object(first, '_reconcile_terminal_jobs') as scan,
              patch.object(other, '_reconcile_terminal_jobs') as second):
            scan.side_effect = lambda: setattr(first, '_empty_after', 'last-id')
            first._reconcile_shared()
            other._reconcile_shared()
            scan.assert_called_once()
            second.assert_not_called()
            now.return_value += 31
            other._reconcile_shared()
            second.assert_called_once()
            self.assertEqual(other._empty_after, 'last-id')

    def test_reconciliation_error_does_not_block_queued_uploads(self):
        self.add_job()
        manager = self.manager()
        (self.output / "result.png").write_bytes(b"png")
        item = self.history_item("result.png")
        self.history.save("prompt-1", item, 100)
        manager.enqueue_completion("prompt-1", "owner-1", 6009, "completed", item, 200)
        with (
            patch.dict(os.environ, OSS_ACCESS_KEY_ID="test", OSS_ACCESS_KEY_SECRET="test"),
            patch.object(cloud.time, "time", return_value=manager.store.task("prompt-1")["updated_at"] + 1) as now,
            patch.object(manager._stop, "wait", side_effect=[False, False, True]) as wait,
            patch.object(manager, "_reconcile_terminal_jobs", side_effect=sqlite3.OperationalError("locked")) as scan,
        ):
            manager._run()
            scan.assert_called_once()
            now.return_value += 30
            wait.side_effect = [False, True]
            manager._run()
            self.assertEqual(2, scan.call_count)
        self.assertEqual([False, True], [call[-1] for call in manager.backend.calls])

    def test_reconciliation_resumes_across_restarts_and_overlaps_delayed_commits(self):
        self.add_job("historical")
        with patch.object(cloud.time, "time", return_value=1000):
            self.manager()
        for prompt in ("first", "second"):
            self.add_job(prompt)
        with closing(sqlite3.connect(self.scheduler_db)) as db, db:
            db.execute("UPDATE scheduler_jobs SET finished_at=1100 WHERE prompt_id!='historical'")
        with patch.object(cloud.time, "time", return_value=5000):
            restarted = self.manager()
            self.assertEqual(1, restarted._reconcile_terminal_jobs(limit=1))
            self.assertEqual(1, restarted._reconcile_terminal_jobs(limit=1))
            self.assertEqual(0, restarted._reconcile_terminal_jobs())
            self.assertIsNone(restarted.store.task("historical"))
        self.add_job("late")
        with closing(sqlite3.connect(self.scheduler_db)) as db, db:
            db.execute("UPDATE scheduler_jobs SET finished_at=4910 WHERE prompt_id='late'")
        with patch.object(cloud.time, "time", return_value=7000):
            self.assertEqual(1, self.manager()._reconcile_terminal_jobs())
            self.assertEqual(0, restarted._reconcile_terminal_jobs())

    def test_late_history_replaces_uploaded_empty_manifest_after_restart(self):
        with patch.object(cloud.time, "time", return_value=100):
            manager = self.manager()
        self.add_job()
        self.assertEqual(1, manager._reconcile_terminal_jobs())
        manager._upload_next()
        self.assertEqual(cloud.UPLOADED, manager.store.task("prompt-1")["manifest_upload_status"])

        (self.output / "late.png").write_bytes(b"png")
        self.history.save("prompt-1", self.history_item("late.png"), 100)
        restarted = self.manager(manager.backend)
        self.assertEqual(1, restarted._reconcile_terminal_jobs())
        self.assertEqual(0, restarted._reconcile_terminal_jobs())
        restarted._upload_next()
        restarted._upload_next()
        self.assertEqual(0, restarted._reconcile_terminal_jobs())
        restarted._upload_next()
        self.assertEqual(3, len(manager.backend.calls))
        manifest = json.loads(gzip.decompress(manager.backend.objects[self.config.manifest_key("prompt-1")]))
        self.assertEqual("uploaded", manifest["artifacts"][0]["upload_status"])
        self.assertEqual(cloud.CLOUD_COMPLETED, restarted.store.task("prompt-1")["cloud_status"])

    def test_completion_after_empty_manifest_requeues_once(self):
        self.add_job()
        manager = self.manager()
        manager.enqueue_completion("prompt-1", "owner-1", 6009, "completed", {}, 200)
        manager._upload_next()
        item = self.history_item("late.png")
        manager.enqueue_completion("prompt-1", "owner-1", 6009, "completed", item, 200)
        task = manager.store.task("prompt-1")
        self.assertEqual(cloud.PENDING, task["manifest_upload_status"])
        self.assertIsNone(task["manifest_sha256"])
        self.assertIsNone(task["completed_at"])
        self.assertEqual(0, task["manifest_attempt_count"])
        claimed = manager.store.claim_artifact("worker", 2)
        manager.enqueue_completion("prompt-1", "owner-1", 6009, "completed", {}, 200)
        manager.enqueue_completion("prompt-1", "owner-1", 6009, "completed", item, 200)
        self.assertEqual(1, manager.store.task("prompt-1")["artifact_count"])
        self.assertEqual(claimed["lease_owner"], manager.store.artifacts("prompt-1")[0]["lease_owner"])

    def test_recheck_pages_past_empty_history_without_blocking_new_jobs(self):
        with patch.object(cloud.time, "time", return_value=100):
            manager = self.manager()
        for prompt in ("a", "b"):
            self.add_job(prompt)
        self.assertEqual(2, manager._reconcile_terminal_jobs())
        self.history.save("a", self.history_item(), 100)
        self.history.save("b", self.history_item("late.png"), 100)
        self.add_job("c")
        with closing(sqlite3.connect(self.scheduler_db)) as db, db:
            db.execute("UPDATE scheduler_jobs SET finished_at=? WHERE prompt_id='c'", (cloud.time.time(),))
        self.assertEqual(1, manager._reconcile_terminal_jobs(limit=1))
        self.assertIsNotNone(manager.store.task("c"))
        self.assertEqual(1, manager._reconcile_terminal_jobs(limit=1))
        self.assertEqual(1, manager.store.task("b")["artifact_count"])
        self.assertEqual(0, manager.store.task("a")["artifact_count"])

    def test_recheck_waits_for_active_empty_manifest(self):
        self.add_job()
        manager = self.manager()
        manager.enqueue_completion("prompt-1", "owner-1", 6009, "completed", {}, 200)
        active = manager.store.claim_manifest("worker", 3, 2)
        item = self.history_item("late.png")
        self.history.save("prompt-1", item, 100)
        manager.enqueue_completion("prompt-1", "owner-1", 6009, "completed", item, 200)
        self.assertEqual(0, manager._reconcile_terminal_jobs())
        self.assertEqual(active["manifest_lease_owner"], manager.store.task("prompt-1")["manifest_lease_owner"])
        manager._upload_manifest(active)
        self.assertEqual(1, manager._reconcile_terminal_jobs())
        self.assertEqual(cloud.PENDING, manager.store.task("prompt-1")["manifest_upload_status"])

    def test_failed_reconciliation_keeps_previous_position(self):
        with patch.object(cloud.time, "time", return_value=100):
            manager = self.manager()
        self.add_job()
        with patch.object(manager.store, "enqueue_task", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                manager._reconcile_terminal_jobs()
        self.assertEqual(1, self.manager()._reconcile_terminal_jobs())

    def test_same_artifact_reference_can_be_archived_for_two_prompts(self):
        self.add_job("prompt-1")
        self.add_job("prompt-2")
        source = self.output / "shared.png"
        source.write_bytes(b"shared")
        item = self.history_item("shared.png", asset_id="asset-shared")
        manager = self.manager(FakeBackend())
        manager.enqueue_completion("prompt-1", "owner-1", 6009, "completed", item, 200)
        manager.enqueue_completion("prompt-2", "owner-1", 6009, "completed", item, 200)
        first = manager.store.artifacts("prompt-1")[0]
        second = manager.store.artifacts("prompt-2")[0]
        self.assertNotEqual(first["oss_object_key"], second["oss_object_key"])
        self.assertIn("/prompt-1/", first["oss_object_key"])
        self.assertIn("/prompt-2/", second["oss_object_key"])

    def test_manifest_preserves_blob_raw_history_and_overwritten_asset_relation(self):
        self.add_job()
        item = self.history_item(asset_id="asset-shared")
        self.history.save("prompt-1", item, 100)
        raw_blob = b"\x00\xffapi-body"
        with closing(sqlite3.connect(self.scheduler_db)) as connection:
            with connection:
                connection.execute(
                    """
                    INSERT INTO scheduler_api_logs(
                        prompt_id, recorded_at, client, method, url, request_headers,
                        request_body, response_status, response_headers, response_body, error
                    ) VALUES (?, 1, 'test', 'POST', 'https://api.example', '{}', ?, 200, '{}', ?, NULL)
                    """,
                    ("prompt-1", raw_blob, sqlite3.Binary(b"response")),
                )
                connection.execute(
                    """
                    INSERT INTO scheduler_assets(
                        asset_id, owner_id, prompt_id, worker_port, file_path, data, updated_at
                    ) VALUES ('asset-shared', 'owner-1', 'different-prompt', 6009, '', '{}', 1)
                    """
                )
        manager = self.manager(FakeBackend())
        manager.enqueue_completion("prompt-1", "owner-1", 6009, "completed", item, 200)
        manifest = manager.exporter.build("prompt-1", self.config.server_id, cloud.NO_ARTIFACTS)
        body = manifest["records"]["scheduler_api_logs"][0]["request_body"]
        self.assertEqual("blob", body["$sqlite_type"])
        self.assertEqual(hashlib.sha256(raw_blob).hexdigest(), body["sha256"])
        self.assertEqual(
            ["history.outputs.asset_id"],
            manifest["records"]["scheduler_assets"][0]["relation_basis"],
        )
        history_record = manifest["records"]["history"]
        self.assertIsInstance(history_record["row"]["data"], str)
        self.assertEqual("asset-shared", history_record["parsed_data"]["outputs"]["1"]["images"][0]["id"])
        self.assertNotIn("sqlite_sequence", manifest["database_schema"])

    def test_manifest_canonical_content_hash_is_reproducible(self):
        self.add_job()
        manager = self.manager(FakeBackend())
        manager.enqueue_completion("prompt-1", "owner-1", 6009, "completed", {}, 200)
        manifest = manager.exporter.build("prompt-1", self.config.server_id, cloud.NO_ARTIFACTS)
        expected = manifest["integrity"]["manifest_content_sha256"]
        manifest["integrity"]["manifest_content_sha256"] = None
        canonical = json.dumps(
            manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        self.assertEqual(expected, hashlib.sha256(canonical).hexdigest())

    def test_manifest_does_not_export_oss_environment_credentials(self):
        self.add_job()
        os.environ["OSS_ACCESS_KEY_ID"] = "SHOULD_NOT_APPEAR"
        os.environ["OSS_ACCESS_KEY_SECRET"] = "SHOULD_NOT_APPEAR_EITHER"
        try:
            manager = self.manager(FakeBackend())
            manager.enqueue_completion("prompt-1", "owner-1", 6009, "completed", {}, 200)
            encoded = json.dumps(
                manager.exporter.build(
                    "prompt-1", self.config.server_id, cloud.NO_ARTIFACTS
                )
            )
        finally:
            os.environ.pop("OSS_ACCESS_KEY_ID", None)
            os.environ.pop("OSS_ACCESS_KEY_SECRET", None)
        self.assertNotIn("SHOULD_NOT_APPEAR", encoded)


if __name__ == "__main__":
    unittest.main()
