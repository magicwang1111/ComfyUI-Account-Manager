import importlib
import importlib.util
import os
import sys
import tempfile
import json
import time
from types import SimpleNamespace
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cloud_calls = load("cloud_calls", ROOT / "utils" / "cloud_calls.py")
wan_adapter = load("wan_adapter", ROOT / "utils" / "wan_adapter.py")


# Mirrors the real plugin: a package with config, models and one module per
# provider, where the client exposes create_video / describe_task / check_task.
PACKAGE_INIT = '''from . import config, models, opc


def load_opc_config(data):
    return config.FakeConfig()
'''

CONFIG_MODULE = '''
class FakeConfig:
    poll_interval = 5
    max_wait_seconds = 3600
    request_timeout = 120


class OssConfig:
    signed_url_expires = 86400
    prefix = "GouMEE-Comfyui-tmp"


def load_json_config():
    return {}


def load_provider(data):
    return "opc"


def load_opc_config(data):
    return FakeConfig()


def load_bailian_config(data):
    return FakeConfig()


def load_kuaizi_config(data):
    return FakeConfig()


def load_vapeur_config(data):
    return FakeConfig()


def load_oss_config(data):
    return OssConfig()
'''

MODELS_MODULE = '''
class Request:
    def __init__(self):
        self.model_version = "3.0"
        self.prompt = "a cat"
        self.resolution = "720P"
        self.aspect_ratio = "9:16"
        self.duration = 5
        self.negative_prompt = ""
        self.enhance_prompt = "Disabled"
        self.seed = None
        self.super_resolution = "Disabled"
        self.audio_generation = "Enabled"
        self.session_id = "wan3-test"
        self.file_infos = []


class TaskSubmission:
    def __init__(self, task_id, request_id):
        self.task_id = task_id
        self.request_id = request_id


class VideoResult:
    def __init__(self, detail, submission):
        self.video_url = "https://cdn.example/v.mp4"
        self.video_id = "vid-1"
        self.task_id = submission.task_id
        self.request_id = submission.request_id
        self.status = detail["status"]
'''

OPC_MODULE = '''
class OpcError(RuntimeError):
    pass


class OpcSubmissionUncertain(OpcError):
    pass


FakeUncertain = OpcSubmissionUncertain


class FakeTransient(RuntimeError):
    pass


class OpcClient:
    fail_with = None
    status_value = "RUNNING"
    submitted = []

    def __init__(self, config):
        self.config = config

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def create_video(self, request, prompt_required):
        if OpcClient.fail_with:
            error = OpcClient.fail_with
            OpcClient.fail_with = None
            raise error
        OpcClient.submitted.append(request.prompt)
        return _models.TaskSubmission("task-123", "req-1")

    def describe_task(self, task_id):
        if OpcClient.on_describe:
            OpcClient.on_describe()
        if OpcClient.describe_error:
            error = OpcClient.describe_error
            OpcClient.describe_error = None
            raise error
        return {"status": OpcClient.status_value}

    def check_task(self, detail, task_id):
        return detail["status"]


OpcClient.describe_error = None
OpcClient.on_describe = None


def video_result(detail, submission):
    return _models.VideoResult(detail, submission)


from . import models as _models
'''

OSS_MODULE = '''
class OssClient:
    deleted = []

    def __init__(self, config):
        self.config = config

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    fail_upload = None

    def upload(self, object_key, blob, timeout=120):
        if OssClient.fail_upload:
            raise OssClient.fail_upload
        class Uploaded:
            def __init__(self):
                self.object_key = "k1"
                self.url = "https://oss.example/signed"
        return Uploaded()

    def delete(self, object_key):
        OssClient.deleted.append(object_key)
'''

NODES_MODULE = '''
def _object_key(prefix, session_id, extension):
    return "obj-key"


def _file_info(url, category, usage):
    return {"Type": "Url", "Category": category, "Url": url, "Usage": usage}
'''


class FakeBlob:
    extension = "png"
    content_type = "image/png"
    data = b""


class WanAdapterTests(unittest.TestCase):
    def test_happywan_fingerprint_distinguishes_models_and_preserves_legacy(self):
        request = SimpleNamespace(prompt="demo", resolution="480P", duration=2, ratio="16:9",
                                  audio=False, reference_task_type="auto", return_last_frame=False, file_infos=[])
        legacy = wan_adapter.WanAdapter._fingerprint(request, [], "happywan")
        request.model = "happywan-preview"
        self.assertEqual(legacy, wan_adapter.WanAdapter._fingerprint(request, [], "happywan"))
        request.model = "happywan"
        standard = wan_adapter.WanAdapter._fingerprint(request, [], "happywan")
        request.model = "happywan-prime"
        prime = wan_adapter.WanAdapter._fingerprint(request, [], "happywan")
        self.assertEqual(3, len({legacy, standard, prime}))

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        plugin_dir = os.path.join(self.temp_dir.name, "FakeWanPlugin")
        os.makedirs(plugin_dir)
        for name, body in (
            ("__init__.py", PACKAGE_INIT),
            ("config.py", CONFIG_MODULE),
            ("models.py", MODELS_MODULE),
            ("opc.py", OPC_MODULE),
            ("oss_client.py", OSS_MODULE),
            ("nodes.py", NODES_MODULE),
        ):
            Path(plugin_dir, name).write_text(body, encoding="utf-8")
        # The adapter mounts every plugin under one package name; a real
        # plugin loaded by an earlier test (the end-to-end suite) would
        # otherwise answer for this fake one.
        for name in [n for n in sys.modules if n == "account_manager_wan_plugin"
                     or n.startswith("account_manager_wan_plugin.")]:
            sys.modules.pop(name)
        self.addCleanup(lambda: sys.modules.pop("account_manager_wan_plugin", None))
        for submodule in ("config", "models", "opc", "oss_client", "nodes"):
            self.addCleanup(
                lambda name=f"account_manager_wan_plugin.{submodule}": sys.modules.pop(name, None)
            )

        self.plugin_dir = plugin_dir
        self.database = os.path.join(self.temp_dir.name, "scheduler.sqlite3")
        self.ledger = cloud_calls.CloudCallStore(self.database)
        self.adapter = wan_adapter.WanAdapter(self.ledger, plugin_dir=plugin_dir)
        self.package = self.adapter._package
        self.client = self.package.module("opc").OpcClient
        self.client.submitted = []
        self.client.status_value = "RUNNING"
        self.client.fail_with = None
        self.client.describe_error = None
        self.oss = self.package.module("oss_client").OssClient
        self.oss.deleted = []
        self.oss.fail_upload = None
        self.request = self.package.models.Request()

    def submit(self, **kwargs):
        fields = dict(
            prompt_id="p1",
            owner_id="user-a",
            node_id="19",
            list_index=0,
            operation_index=0,
            request=self.request,
        )
        fields.update(kwargs)
        return self.adapter.submit(**fields)

    def test_submit_returns_a_polling_call_with_the_provider_task_id(self):
        call = self.submit()

        self.assertEqual(cloud_calls.POLLING, call["state"])
        self.assertEqual("task-123", call["provider_task_id"])
        self.assertEqual("opc", call["provider"])
        self.assertIsNone(call["lease_owner"])

    def test_submit_twice_does_not_pay_twice(self):
        self.submit()
        second = self.submit()

        self.assertEqual("task-123", second["provider_task_id"])
        self.assertEqual(1, len(self.client.submitted))

    def test_an_uncertain_submission_becomes_unknown_and_is_never_resent(self):
        self.client.fail_with = self.package.module("opc").FakeUncertain("network died mid-POST")

        with self.assertRaises(wan_adapter.WanSubmissionUnknown):
            self.submit()

        rows = self.ledger.by_prompt("p1")
        self.assertEqual(cloud_calls.SUBMISSION_UNKNOWN, rows[0]["state"])
        again = self.submit()
        self.assertEqual(cloud_calls.SUBMISSION_UNKNOWN, again["state"])
        self.assertEqual(0, len(self.client.submitted))

    def test_a_definite_failure_is_recorded_as_failed(self):
        self.client.fail_with = ValueError("bad prompt")

        with self.assertRaises(wan_adapter.WanSubmissionNotSent):
            self.submit()

        rows = self.ledger.by_prompt("p1")
        self.assertEqual(cloud_calls.FAILED, rows[0]["state"])

    def test_media_is_uploaded_and_remembered_for_cleanup(self):
        call = self.submit(media=[(FakeBlob(), "Image", "Reference")])

        self.assertEqual(cloud_calls.POLLING, call["state"])
        self.assertIn("k1", call["input_refs"])

    def test_a_refused_submission_cleans_up_its_uploads(self):
        self.client.fail_with = self.package.module("opc").OpcError("HTTP 400 invalid parameter")

        with self.assertRaises(wan_adapter.WanSubmissionRejected):
            self.submit(media=[(FakeBlob(), "Image", "Reference")])

        self.assertEqual(["k1"], self.package.module("oss_client").OssClient.deleted)

    def test_poll_keeps_waiting_while_the_provider_is_running(self):
        call = self.submit()

        row = self.adapter.poll(call["call_id"])

        self.assertEqual(cloud_calls.POLLING, row["state"])
        self.assertEqual("RUNNING", row["provider_state"])
        self.assertEqual(1, row["poll_attempts"])

    def test_poll_finishes_with_the_video_url(self):
        call = self.submit()
        self.client.status_value = "SUCCEEDED"

        row = self.adapter.poll(call["call_id"])

        self.assertEqual(cloud_calls.SUCCEEDED, row["state"])
        self.assertIn("v.mp4", row["result_refs"])

    def test_refresh_only_queries_original_task_and_account(self):
        call = self.submit()
        self.client.status_value = "SUCCEEDED"
        row = self.adapter.poll(call["call_id"])
        self.assertEqual("https://cdn.example/v.mp4", self.adapter.refresh_video_url(row))
        self.adapter._account_ref = lambda provider: "different"
        self.assertIsNone(self.adapter.refresh_video_url(row))
        self.assertEqual(1, len(self.client.submitted))

    def test_poll_does_not_repeat_a_finished_call(self):
        call = self.submit()
        self.client.status_value = "SUCCEEDED"
        self.adapter.poll(call["call_id"])

        again = self.adapter.poll(call["call_id"])

        self.assertEqual(cloud_calls.SUCCEEDED, again["state"])
        self.assertEqual(0, again["poll_attempts"])

    def test_poll_backs_off_on_a_transient_query_error(self):
        call = self.submit()
        self.client.describe_error = self.package.module("opc").FakeTransient("timeout")

        row = self.adapter.poll(call["call_id"])

        self.assertEqual(cloud_calls.POLLING, row["state"])
        self.assertIsNotNone(row["error"])

    def test_two_branches_are_two_calls(self):
        first = self.submit(node_id="19")
        second = self.submit(node_id="22")

        self.assertNotEqual(first["call_id"], second["call_id"])

    def test_a_changed_prompt_at_the_same_position_stops_instead_of_resubmitting(self):
        self.submit()
        self.request.prompt = "a dog"

        with self.assertRaises(cloud_calls.CloudCallConflict):
            self.submit()

    # -- P0-A: explicit submission outcomes --------------------------------

    def test_an_unexpected_error_during_create_video_is_unknown_and_keeps_media(self):
        # e.g. an AttributeError while parsing a response that already
        # carried a task id: the provider may have billed it.
        self.client.fail_with = AttributeError("'list' object has no attribute 'get'")

        with self.assertRaises(wan_adapter.WanSubmissionUnknown):
            self.submit(media=[(FakeBlob(), "Image", "Reference")])

        row = self.ledger.by_prompt("p1")[0]
        self.assertEqual(cloud_calls.SUBMISSION_UNKNOWN, row["state"])
        self.assertEqual(cloud_calls.PHASE_POSTING, row["submit_phase"])
        self.assertEqual([], self.oss.deleted)
        # A resume builds a fresh request; the old one carries uploaded URLs.
        again = self.submit(request=self.package.models.Request(),
                            media=[(FakeBlob(), "Image", "Reference")])
        self.assertEqual(cloud_calls.SUBMISSION_UNKNOWN, again["state"])
        self.assertEqual(0, len(self.client.submitted))

    def test_a_definite_provider_refusal_is_rejected_not_unknown(self):
        self.client.fail_with = self.package.module("opc").OpcError("HTTP 400")

        with self.assertRaises(wan_adapter.WanSubmissionRejected) as caught:
            self.submit()

        self.assertEqual("posting", caught.exception.phase)
        self.assertEqual(cloud_calls.FAILED, self.ledger.by_prompt("p1")[0]["state"])

    def test_an_upload_failure_never_reaches_the_provider(self):
        self.oss.fail_upload = OSError("oss down")

        with self.assertRaises(wan_adapter.WanSubmissionNotSent) as caught:
            self.submit(media=[(FakeBlob(), "Image", "Reference")])

        self.assertEqual("preparing", caught.exception.phase)
        self.assertEqual(0, len(self.client.submitted))
        self.assertEqual(cloud_calls.FAILED, self.ledger.by_prompt("p1")[0]["state"])

    def test_a_submission_without_task_id_is_unknown(self):
        original = self.client.create_video

        def no_id(client, request, prompt_required):
            return self.package.models.TaskSubmission("", "req")

        self.client.create_video = no_id
        self.addCleanup(setattr, self.client, "create_video", original)

        with self.assertRaises(wan_adapter.WanSubmissionUnknown):
            self.submit()
        self.assertEqual(cloud_calls.SUBMISSION_UNKNOWN, self.ledger.by_prompt("p1")[0]["state"])

    def test_a_task_id_that_cannot_be_recorded_is_kept_as_evidence(self):
        original = self.ledger.record_submitted

        def broken(call_id, task_id):
            raise OSError("disk I/O error")

        self.ledger.record_submitted = broken
        self.addCleanup(setattr, self.ledger, "record_submitted", original)

        with self.assertRaises(wan_adapter.WanSubmissionUnknown) as caught:
            self.submit()

        self.assertEqual("posted", caught.exception.phase)
        row = self.ledger.by_prompt("p1")[0]
        self.assertEqual(cloud_calls.SUBMISSION_UNKNOWN, row["state"])
        self.assertIn("task-123", row["reconcile_reason"])

    # -- P0-B -----------------------------------------------------------------

    def test_same_media_count_with_different_images_conflicts(self):
        first = FakeBlob()
        first.data = b"image-a"
        second = FakeBlob()
        second.data = b"image-b"
        self.submit(media=[(first, "Image", "Reference")])

        with self.assertRaises(cloud_calls.CloudCallConflict):
            self.submit(request=self.package.models.Request(), media=[(second, "Image", "Reference")])
        self.assertEqual(1, len(self.client.submitted))

    def test_the_billed_account_is_recorded_without_its_secret(self):
        call = self.submit()

        refs = json.loads(call["input_refs"])
        self.assertEqual(16, len(refs["account_ref"]))
        self.assertNotIn("api_key", call["input_refs"])

    def test_a_task_is_not_queried_with_another_accounts_credentials(self):
        call = self.submit()
        config = self.package.config.FakeConfig
        config.api_key = "other-account"  # module is reloaded for every test
        self.client.status_value = "FAILED"

        row = self.adapter.poll(call["call_id"])

        self.assertEqual(cloud_calls.POLLING, row["state"])
        self.assertIn("账号配置已变更", row["error"])
        self.assertGreater(row["next_poll_at"], time.time() + 60)

        del config.api_key
        self.client.status_value = "SUCCEEDED"
        with closing(self.ledger._connect()) as db:
            db.execute("UPDATE scheduler_cloud_calls SET next_poll_at = 0")
        self.assertEqual(cloud_calls.SUCCEEDED, self.adapter.poll(call["call_id"])["state"])

    # -- P0-C -----------------------------------------------------------------

    def test_a_poller_whose_lease_was_taken_over_drops_its_late_answer(self):
        call = self.submit()
        other = wan_adapter.WanAdapter(self.ledger, plugin_dir=self.plugin_dir, lease_owner="poller-b")

        def takeover():
            # While A waits on the provider, its lease expires and B takes over.
            with closing(self.ledger._connect()) as db:
                db.execute("UPDATE scheduler_cloud_calls SET lease_expires_at = 1")
            self.assertIsNotNone(self.ledger.take_lease(call["call_id"], "poller-b", "polling"))

        self.client.on_describe = takeover
        self.client.status_value = "FAILED"
        self.client.check_task = lambda client, detail, task_id: (_ for _ in ()).throw(
            RuntimeError("provider says FAILED"))

        row = self.adapter.poll(call["call_id"])

        self.assertEqual(cloud_calls.POLLING, row["state"], "A's late failure must not win")
        self.assertEqual("poller-b", row["lease_owner"])
        self.assertIsNotNone(other)

    def test_all_submission_failures_are_submission_errors(self):
        for kind in (wan_adapter.WanSubmissionNotSent, wan_adapter.WanSubmissionRejected,
                     wan_adapter.WanSubmissionUnknown):
            self.assertTrue(issubclass(kind, wan_adapter.WanSubmissionError))
            self.assertFalse(issubclass(kind, wan_adapter.WanNotSplittable))

    def test_reconcile_fails_a_call_interrupted_before_the_post_and_cleans_its_uploads(self):
        call = self.ledger.stage("p2", "user-a", "19", 0, 0, "opc", "1", "fp")
        self.ledger.begin_submission(call["call_id"], "dead-worker")
        self.ledger.record_media(call["call_id"], ["k-orphan"])

        self.assertEqual([], self.ledger.reconcile_interrupted())  # lease still held
        settled = self.ledger.reconcile_interrupted(now=10**12)

        self.assertEqual([call["call_id"]], [row["call_id"] for row in settled])
        row = self.ledger.get(call["call_id"])
        self.assertEqual(cloud_calls.FAILED, row["state"])
        self.assertIn("未向供应商提交", row["error"])

    def test_adapter_reconcile_cleans_uploads_of_unsent_calls_only(self):
        unsent = self.ledger.stage("p3", "user-a", "19", 0, 0, "opc", "1", "fp")
        self.ledger.begin_submission(unsent["call_id"], "dead")
        self.ledger.record_media(unsent["call_id"], ["k-unsent"])
        posted = self.ledger.stage("p3", "user-a", "22", 0, 0, "opc", "1", "fp")
        self.ledger.begin_submission(posted["call_id"], "dead")
        self.ledger.record_media(posted["call_id"], ["k-posted"])
        self.ledger.mark_posting(posted["call_id"], "dead")
        with closing(self.ledger._connect()) as db:
            db.execute("UPDATE scheduler_cloud_calls SET lease_expires_at = 1")

        self.adapter.reconcile_interrupted()

        self.assertEqual(["k-unsent"], self.oss.deleted)
        self.assertEqual(cloud_calls.SUBMISSION_UNKNOWN, self.ledger.get(posted["call_id"])["state"])


if __name__ == "__main__":
    unittest.main()
