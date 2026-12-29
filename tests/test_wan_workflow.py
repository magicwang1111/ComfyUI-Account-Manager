import importlib.util
import os
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock
from pathlib import Path

ROOT = Path(__file__).parents[1]


class FakeBlocker:
    def __init__(self, reason=None):
        self.reason = reason

    def __repr__(self):
        return "ExecutionBlocker"


class FakeCheckpoint:
    def __init__(self, prompt_id):
        self.storage = None
        self.prompt_id = prompt_id
        self.waiting = False
        self.blocked_nodes = set()

    def mark_blocked(self, node_id):
        self.blocked_nodes.add(node_id)


class FakeContext:
    def __init__(self, prompt_id, node_id, list_index=None):
        self.prompt_id = prompt_id
        self.node_id = node_id
        self.list_index = list_index


def install_comfy_stubs():
    graph = types.ModuleType("comfy_execution.graph")
    graph.ExecutionBlocker = FakeBlocker
    checkpoint = types.ModuleType("comfy_execution.checkpoint")
    checkpoint.current_checkpoint = lambda: _state["checkpoint"]
    utils = types.ModuleType("comfy_execution.utils")
    utils.get_executing_context = lambda: _state["context"]
    package = types.ModuleType("comfy_execution")
    package.graph = graph
    package.checkpoint = checkpoint
    package.utils = utils
    for name, module in (
        ("comfy_execution", package),
        ("comfy_execution.graph", graph),
        ("comfy_execution.checkpoint", checkpoint),
        ("comfy_execution.utils", utils),
    ):
        sys.modules[name] = module


_state = {"checkpoint": None, "context": None}
# Restored once wan_workflow has imported (it binds the stubbed names), so
# tests that run later in the same process see the real ComfyUI executor.
STUBBED = ("comfy_execution", "comfy_execution.graph", "comfy_execution.checkpoint", "comfy_execution.utils")
_saved = {name: sys.modules.get(name) for name in STUBBED}
install_comfy_stubs()

# workflow_checkpoint imports torch and the ComfyUI video API; stub the module so
# this test exercises the suspend logic, not the storage format.
workflow_checkpoint = types.ModuleType("workflow_checkpoint_stub")


class FakeWorkflowCheckpoint:
    discarded = []

    def __init__(self, root, prompt_id, resuming=False, registry=None, lost_reason=None):
        self.root = root
        self.prompt_id = prompt_id
        self.resuming = resuming
        self.registry = registry
        self.lost_reason = lost_reason
        self.waiting = False
        self.blocked_nodes = set()

    def mark_blocked(self, node_id):
        self.blocked_nodes.add(node_id)

    @staticmethod
    def discard(root, prompt_id):
        FakeWorkflowCheckpoint.discarded.append(prompt_id)


workflow_checkpoint.WorkflowCheckpoint = FakeWorkflowCheckpoint
sys.modules["workflow_checkpoint_stub"] = workflow_checkpoint


def load(name, path, package=None):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    if package:
        sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


cloud_calls = load("cloud_calls", ROOT / "utils" / "cloud_calls.py")

# wan_workflow does "from .workflow_checkpoint import WorkflowCheckpoint", so give
# it a package-like namespace.
pkg = types.ModuleType("wan_pkg")
pkg.__path__ = [str(ROOT / "utils")]
sys.modules["wan_pkg"] = pkg
sys.modules["wan_pkg.workflow_checkpoint"] = workflow_checkpoint
try:
    sys.modules["wan_pkg.checkpoint"] = sys.modules["comfy_execution.checkpoint"]
    wan_workflow = importlib.import_module("wan_pkg.wan_workflow")
finally:
    for _name, _module in _saved.items():
        if _module is None:
            sys.modules.pop(_name, None)
        else:
            sys.modules[_name] = _module


class FakeResult:
    def __init__(self, video_url, video_id, task_id, request_id="", status="SUCCEEDED"):
        self.video_url = video_url
        self.video_id = video_id
        self.task_id = task_id
        self.request_id = request_id
        self.status = status


class FakeAdapter:
    def __init__(self, ledger, submit_state="polling", media=0):
        self.ledger = ledger
        self.submit_state = submit_state
        self.media = media
        self.submitted = []
        self.cleaned = []

    def submit(self, prompt_id, owner_id, node_id, list_index, operation_index, request,
               media=(), prompt_required=False, provider=None):
        self.last_prompt_required = prompt_required
        call = self.ledger.stage(
            prompt_id=prompt_id, owner_id=owner_id, node_id=str(node_id),
            list_index=list_index, operation_index=operation_index,
            provider="opc", adapter_version="1", request_fingerprint=f"fp-{node_id}",
        )
        if call["state"] != "staged":
            return call
        self.ledger.begin_submission(call["call_id"], "adapter")
        self.submitted.append(node_id)
        if self.submit_state == "polling":
            return self.ledger.record_submitted(call["call_id"], f"task-{node_id}")
        if self.submit_state == "succeeded":
            self.ledger.record_submitted(call["call_id"], f"task-{node_id}")
            return self.ledger.finish(call["call_id"], True, {
                "video_url": "https://cdn/v.mp4", "video_id": "vid", "task_id": f"task-{node_id}"
            })
        if self.submit_state == "unknown":
            return self.ledger.record_submission_unknown(call["call_id"], "lost")
        raise AssertionError(self.submit_state)

    def result_pending(self):
        return FakeResult(FakeBlocker(), FakeBlocker(), FakeBlocker(), status="WAITING")

    def result_ok(self, refs):
        return FakeResult(refs["video_url"], refs.get("video_id", ""), refs.get("task_id", ""))

    def cleanup_media(self, keys):
        self.cleaned.append(list(keys))
        return len(keys)


class FakeScheduler:
    def __init__(self):
        self.disk_budget = None
        self.jobs = {}
        self.suspended = []
        self.resumed = []

    def get_job(self, prompt_id):
        return self.jobs.get(prompt_id)

    def suspend(self, prompt_id, port):
        self.suspended.append((prompt_id, port))
        previous = self.jobs.get(prompt_id) or {}
        self.jobs[prompt_id] = {"prompt_id": prompt_id, "status": "waiting",
                                "wait_round": previous.get("wait_round", 0) + 1}

    def waiting_jobs(self):
        return [
            {"prompt_id": job["prompt_id"], "wait_round": job.get("wait_round", 0),
             "disk_wait": job.get("disk_wait")}
            for job in list(self.jobs.values()) if job["status"] == "waiting"
        ]

    def resume(self, prompt_id, expected_round=None):
        job = self.jobs.get(prompt_id)
        if not job or job["status"] != "waiting":
            return False
        if expected_round is not None and job.get("wait_round", 0) != expected_round:
            return False
        self.resumed.append(prompt_id)
        job["status"] = "queued"
        return True


class FakeSessions:
    def _local_owner(self, prompt_id):
        return "user-a"


class FakeRoutes:
    def __init__(self, ledger):
        self.scheduler = FakeScheduler()
        self.sessions = FakeSessions()
        self.cloud_calls = ledger


class WanWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.ledger = cloud_calls.CloudCallStore(os.path.join(self.temp_dir.name, "s.sqlite3"))
        self.routes = FakeRoutes(self.ledger)
        self.adapter = FakeAdapter(self.ledger)
        self.workflow = wan_workflow.WanWorkflow(
            self.routes, self.temp_dir.name, adapter=self.adapter
        )
        _state["context"] = None
        _state["checkpoint"] = None

    def enter(self, prompt_id="p1", node_id="22", list_index=None):
        checkpoint = FakeCheckpoint(prompt_id)
        _state["context"] = FakeContext(prompt_id, node_id, list_index)
        _state["checkpoint"] = checkpoint
        self.routes.scheduler.jobs[prompt_id] = {"prompt_id": prompt_id, "status": "running"}
        return checkpoint

    def prompt(self, class_type="Wan 3.0 API Reference To Video"):
        return {"22": {"class_type": class_type}}

    def test_low_disk_never_submits_or_creates_a_paid_call(self):
        checkpoint = self.enter()
        checkpoint.storage = Mock()
        checkpoint.storage.before_submit.return_value = False
        self.workflow.submit(object())
        self.assertTrue(checkpoint.waiting)
        self.assertEqual(self.adapter.submitted, [])
        self.assertEqual(self.ledger.by_prompt('p1'), [])

    def test_a_prompt_without_a_wan_node_gets_no_checkpoint(self):
        other = {"10": {"class_type": "LoadImage"}}
        self.assertIsNone(self.workflow.checkpoint("p1", other))

    def test_a_wan_prompt_gets_a_checkpoint(self):
        self.routes.scheduler.jobs["p1"] = {"prompt_id": "p1", "status": "running"}
        self.assertIsNotNone(self.workflow.checkpoint("p1", self.prompt()))

    def test_a_wan_prompt_that_is_not_running_gets_no_checkpoint(self):
        self.routes.scheduler.jobs["p1"] = {"prompt_id": "p1", "status": "waiting"}
        self.assertIsNone(self.workflow.checkpoint("p1", self.prompt()))

    def test_disabled_workflow_never_interferes(self):
        workflow = wan_workflow.WanWorkflow(self.routes, self.temp_dir.name, adapter=None)
        self.assertIsNone(workflow.checkpoint("p1", self.prompt()))
        self.assertIsNone(workflow.replay())

    def test_submit_holds_the_prompt_and_marks_it_waiting(self):
        checkpoint = self.enter()

        result = self.workflow.submit(object())

        self.assertTrue(checkpoint.waiting)
        self.assertEqual(["22"], self.adapter.submitted)
        self.assertEqual("WAITING", result.status)
        self.assertEqual(cloud_calls.POLLING, self.ledger.by_prompt("p1")[0]["state"])

    def test_replay_answers_before_any_media_is_read(self):
        checkpoint = self.enter()
        self.workflow.submit(object())
        self.adapter.submitted.clear()
        call = self.ledger.by_prompt("p1")[0]
        self.ledger.record_poll(call["call_id"], 0, provider_state="RUNNING")
        self.adapter.ledger.finish(call["call_id"], True, {
            "video_url": "https://cdn/done.mp4", "video_id": "vid", "task_id": "task-22"
        })

        self.enter()  # the resumed execution gets a fresh checkpoint
        replayed = self.workflow.replay()

        self.assertEqual("https://cdn/done.mp4", replayed.video_url)
        self.assertEqual([], self.adapter.submitted, "a resume must not resubmit")

    def test_replay_returns_nothing_before_the_first_submit(self):
        self.enter()
        self.assertIsNone(self.workflow.replay())

    def test_other_tenant_cannot_replay_or_clean_up_cloud_call(self):
        self.enter()
        self.ledger.stage(prompt_id="p1", owner_id="other", node_id="22", list_index=0,
                          operation_index=0, provider="opc", adapter_version="1", request_fingerprint="fp")
        with self.assertRaises(PermissionError):
            self.workflow.replay()
        self.assertFalse(self.adapter.cleaned)
        self.assertFalse(self.adapter.submitted)

    def test_a_finished_media_call_cleans_up_its_uploads(self):
        checkpoint = self.enter()
        call = self.ledger.stage(
            prompt_id="p1", owner_id="user-a", node_id="22", list_index=0,
            operation_index=0, provider="opc", adapter_version="1", request_fingerprint="fp",
        )
        self.ledger.begin_submission(call["call_id"], "a")
        self.ledger.record_media(call["call_id"], ["k1", "k2"])
        self.ledger.record_submitted(call["call_id"], "task-22")
        self.ledger.finish(call["call_id"], True, {
            "video_url": "https://cdn/v.mp4", "video_id": "v", "task_id": "task-22"
        })

        self.workflow.replay()

        self.assertEqual([["k1", "k2"]], self.adapter.cleaned)

    def test_refresh_matches_owner_and_checkpoint_and_never_submits(self):
        checkpoint = self.enter(node_id="preview")
        call = self.ledger.stage(prompt_id="p1", owner_id="user-a", node_id="22", list_index=0,
                                 operation_index=0, provider="opc", adapter_version="1", request_fingerprint="fp")
        old, new = "https://cdn/expired", "https://cdn/fresh"
        self.ledger.finish(call["call_id"], True, {"video_url": old})
        self.adapter.refresh_video_url = Mock(return_value=new)
        self.assertIsNone(self.workflow.refresh_video_url("https://cdn/other"))
        self.assertEqual(new, self.workflow.refresh_video_url(old))
        self.assertEqual(new, self.workflow.refresh_video_url(old))
        self.adapter.refresh_video_url.assert_called_once()
        self.assertIsNotNone(self.workflow.defer_video_download(new))
        self.assertTrue(checkpoint.waiting)
        self.assertIsNone(self.workflow.defer_video_download(old))
        self.assertEqual([], self.adapter.submitted)
        self.routes.sessions._local_owner = lambda prompt_id: "user-b"
        with self.assertRaises(PermissionError):
            self.workflow.refresh_video_url(old)

    def test_a_failed_call_raises_instead_of_waiting(self):
        self.enter()
        call = self.ledger.stage(
            prompt_id="p1", owner_id="user-a", node_id="22", list_index=0,
            operation_index=0, provider="opc", adapter_version="1", request_fingerprint="fp",
        )
        self.ledger.begin_submission(call["call_id"], "a")
        self.ledger.record_submitted(call["call_id"], "t")
        self.ledger.finish(call["call_id"], False, error="provider said no")

        with self.assertRaises(ValueError) as raised:
            self.workflow.replay()
        self.assertIn("provider said no", str(raised.exception))

    def test_an_unknown_submission_tells_the_user_instead_of_retrying(self):
        self.enter()
        call = self.ledger.stage(
            prompt_id="p1", owner_id="user-a", node_id="22", list_index=0,
            operation_index=0, provider="opc", adapter_version="1", request_fingerprint="fp",
        )
        self.ledger.begin_submission(call["call_id"], "a")
        self.ledger.record_submission_unknown(call["call_id"], "crash")

        with self.assertRaises(ValueError) as raised:
            self.workflow.replay()
        self.assertIn("未知", str(raised.exception))

    def test_resume_only_when_every_call_settled(self):
        self.enter()
        first = self.ledger.stage(
            prompt_id="p1", owner_id="u", node_id="19", list_index=0, operation_index=0,
            provider="opc", adapter_version="1", request_fingerprint="a",
        )
        second = self.ledger.stage(
            prompt_id="p1", owner_id="u", node_id="22", list_index=0, operation_index=0,
            provider="opc", adapter_version="1", request_fingerprint="b",
        )
        for call in (first, second):
            self.ledger.begin_submission(call["call_id"], "x")
            self.ledger.record_submitted(call["call_id"], "t")
        self.routes.scheduler.jobs["p1"] = {"prompt_id": "p1", "status": "waiting"}

        self.ledger.finish(first["call_id"], True, {"video_url": "https://cdn/1.mp4"})
        self.assertEqual(0, self.workflow.resume_ready(), "one call is still running")

        self.ledger.finish(second["call_id"], True, {"video_url": "https://cdn/2.mp4"})
        self.assertEqual(1, self.workflow.resume_ready())
        self.assertEqual(["p1"], self.routes.scheduler.resumed)

    def test_a_request_that_cannot_be_split_keeps_the_original_path(self):
        self.enter()

        def refuse(**kwargs):
            raise wan_workflow.WanNotSplittable("signed url too short")

        self.adapter.submit = refuse

        self.assertIsNone(self.workflow.submit(object()))
        self.assertEqual([], self.ledger.by_prompt("p1"))

    def test_a_staged_submission_failure_propagates_instead_of_falling_back(self):
        self.enter()
        failure = wan_workflow.WanNotSplittable.__mro__[1]  # WanAdapterError

        def broken(**kwargs):
            raise failure("ledger busy")

        self.adapter.submit = broken

        with self.assertRaises(failure):
            self.workflow.submit(object())

    def test_an_unknown_submission_wakes_the_prompt_once_to_surface_it(self):
        self.enter()
        call = self.ledger.stage(
            prompt_id="p1", owner_id="u", node_id="22", list_index=0, operation_index=0,
            provider="opc", adapter_version="1", request_fingerprint="fp",
        )
        self.ledger.begin_submission(call["call_id"], "x")
        self.routes.scheduler.jobs["p1"] = {"prompt_id": "p1", "status": "waiting"}
        self.assertEqual(0, self.workflow.resume_ready(), "still submitting")

        self.ledger.record_submission_unknown(call["call_id"], "crash")

        self.assertEqual(1, self.workflow.resume_ready())
        self.assertEqual(cloud_calls.SUBMISSION_UNKNOWN, self.ledger.get(call["call_id"])["state"])

    def test_a_failed_prompt_never_marks_a_posted_submission_as_failed(self):
        self.enter()
        calls = {}
        for node, fp in (("19", "a"), ("22", "b"), ("25", "c")):
            calls[node] = self.ledger.stage(
                prompt_id="p1", owner_id="u", node_id=node, list_index=0, operation_index=0,
                provider="opc", adapter_version="1", request_fingerprint=fp,
            )
        self.ledger.begin_submission(calls["22"]["call_id"], "w")
        self.ledger.begin_submission(calls["25"]["call_id"], "w")
        self.ledger.mark_posting(calls["25"]["call_id"], "w")

        self.workflow.cancel_staged("p1")

        state = lambda node: self.ledger.get(calls[node]["call_id"])["state"]
        self.assertEqual(cloud_calls.FAILED, state("19"))
        self.assertEqual(cloud_calls.FAILED, state("22"))
        self.assertEqual(cloud_calls.SUBMISSION_UNKNOWN, state("25"))

    # -- P0-B: full call key ----------------------------------------------

    def run_node(self, list_index=None, operations=1, checkpoint=None):
        """One execution of a node item: replay then submit, per operation."""
        if checkpoint is None:
            checkpoint = self.enter(list_index=list_index)
        else:
            _state["context"] = FakeContext("p1", "22", list_index)
        results = []
        for _ in range(operations):
            answer = self.workflow.replay()
            if answer is None:
                answer = self.workflow.submit(object())
            results.append(answer)
        return checkpoint, results

    def test_each_list_item_of_one_node_is_its_own_call(self):
        checkpoint = self.enter(list_index=0)
        self.run_node(list_index=0, checkpoint=checkpoint)
        self.run_node(list_index=1, checkpoint=checkpoint)

        calls = self.ledger.by_prompt("p1")
        self.assertEqual([(0, 0), (1, 0)], [(c["list_index"], c["operation_index"]) for c in calls])
        self.assertEqual(2, len(self.adapter.submitted))

    def test_repeated_operations_in_one_execution_are_separate_calls(self):
        self.run_node(operations=2)

        calls = self.ledger.by_prompt("p1")
        self.assertEqual([0, 1], [c["operation_index"] for c in calls])

    def test_a_resume_reads_each_result_back_at_its_own_position(self):
        self.run_node(operations=2)
        for call in self.ledger.by_prompt("p1"):
            self.ledger.finish(call["call_id"], True, {
                "video_url": f"https://cdn/{call['operation_index']}.mp4", "task_id": "t",
            })
        self.adapter.submitted.clear()

        _, results = self.run_node(operations=2)

        self.assertEqual(["https://cdn/0.mp4", "https://cdn/1.mp4"], [r.video_url for r in results])
        self.assertEqual([], self.adapter.submitted, "a resume must not resubmit")

    def test_a_resume_does_not_confuse_list_items(self):
        checkpoint = self.enter(list_index=0)
        self.run_node(list_index=0, checkpoint=checkpoint)
        self.run_node(list_index=1, checkpoint=checkpoint)
        for call in self.ledger.by_prompt("p1"):
            self.ledger.finish(call["call_id"], True, {
                "video_url": f"https://cdn/item{call['list_index']}.mp4", "task_id": "t",
            })

        resumed = self.enter(list_index=1)
        _, results = self.run_node(list_index=1, checkpoint=resumed)

        self.assertEqual("https://cdn/item1.mp4", results[0].video_url)

    # -- P0-D: manifest loss ---------------------------------------------------

    def registry_workflow(self, patterns=None):
        registry_module = sys.modules["wan_pkg.checkpoint_registry"]
        registry = registry_module.CheckpointRegistry(os.path.join(self.temp_dir.name, "s.sqlite3"))
        kwargs = {} if patterns is None else {"side_effect_patterns": patterns}
        workflow = wan_workflow.WanWorkflow(
            self.routes, self.temp_dir.name, adapter=self.adapter, registry=registry, **kwargs
        )
        self.routes.scheduler.jobs["p1"] = {"prompt_id": "p1", "status": "running"}
        return workflow, registry

    def paid_call(self):
        call = self.ledger.stage(
            prompt_id="p1", owner_id="u", node_id="22", list_index=0, operation_index=0,
            provider="opc", adapter_version="1", request_fingerprint="fp",
        )
        self.ledger.begin_submission(call["call_id"], "w")
        self.ledger.record_submitted(call["call_id"], "task")

    def manifest_dir(self):
        import hashlib

        directory = Path(self.temp_dir.name) / hashlib.sha256(b"p1").hexdigest()
        directory.mkdir(exist_ok=True)
        return directory

    def test_a_first_run_does_not_resume(self):
        workflow, registry = self.registry_workflow()
        checkpoint = workflow.checkpoint("p1", self.prompt())
        self.assertFalse(checkpoint.resuming)
        self.assertIs(registry, checkpoint.registry)
        self.assertEqual(1, registry.get("p1")["run_round"])

    def test_a_manifest_that_was_never_written_reruns_safe_upstream(self):
        workflow, _ = self.registry_workflow()
        self.paid_call()
        checkpoint = workflow.checkpoint("p1", self.prompt())
        self.assertFalse(checkpoint.resuming)
        self.assertIsNone(checkpoint.lost_reason)

    def test_a_present_manifest_resumes(self):
        workflow, _ = self.registry_workflow()
        self.paid_call()
        (self.manifest_dir() / "manifest.json").write_text("[]", encoding="utf-8")
        self.assertTrue(workflow.checkpoint("p1", self.prompt()).resuming)

    def test_a_manifest_lost_after_publishing_stops_instead_of_replaying(self):
        workflow, registry = self.registry_workflow()
        self.paid_call()
        registry.published("p1", 2)

        checkpoint = workflow.checkpoint("p1", self.prompt())

        self.assertTrue(checkpoint.resuming, "a resuming checkpoint without manifest fails the prompt")
        self.assertIn("曾发布但已丢失", checkpoint.lost_reason)
        self.assertIsNotNone(registry.get("p1")["lost_at"])

    def test_never_written_with_side_effect_upstream_stops(self):
        workflow, _ = self.registry_workflow()
        self.paid_call()
        prompt = {
            "5": {"class_type": "ComfyUI-Seedance Upload Asset", "inputs": {}},
            "22": {"class_type": "Wan 3.0 API Reference To Video", "inputs": {"image": ["5", 0]}},
        }

        checkpoint = workflow.checkpoint("p1", prompt)

        self.assertTrue(checkpoint.resuming)
        self.assertIn("Upload Asset", checkpoint.lost_reason)

    def test_side_effect_blocking_can_be_configured_off(self):
        workflow, _ = self.registry_workflow(patterns=())
        self.paid_call()
        prompt = {
            "5": {"class_type": "ComfyUI-Seedance Upload Asset", "inputs": {}},
            "22": {"class_type": "Wan 3.0 API Reference To Video", "inputs": {"image": ["5", 0]}},
        }
        self.assertFalse(workflow.checkpoint("p1", prompt).resuming)

    # -- P0-E: one coordinator for every provider -------------------------------

    def waiting_prompt_with_call(self, state="polling"):
        call = self.ledger.stage(
            prompt_id="p1", owner_id="u", node_id="22", list_index=0, operation_index=0,
            provider="opc", adapter_version="1", request_fingerprint="fp",
        )
        self.ledger.begin_submission(call["call_id"], "w")
        self.ledger.record_submitted(call["call_id"], "task")
        if state == "succeeded":
            self.ledger.finish(call["call_id"], True, {"video_url": "https://cdn/v.mp4"})
        self.routes.scheduler.jobs["p1"] = {"prompt_id": "p1", "status": "running"}
        self.routes.scheduler.suspend("p1", 8180)
        return call

    def coordinator(self, *extra):
        return wan_workflow.WorkflowDispatcher([self.workflow, *extra], resume_interval=0)

    def test_wan_done_but_agent_running_keeps_waiting(self):
        self.waiting_prompt_with_call("succeeded")
        agent = Mock(wait_state=Mock(return_value="pending"), scheduler=self.routes.scheduler)

        self.assertEqual(0, self.coordinator(agent).resume_ready())
        self.assertEqual([], self.routes.scheduler.resumed)

    def test_agent_done_but_wan_running_keeps_waiting(self):
        self.waiting_prompt_with_call("polling")
        agent = Mock(wait_state=Mock(return_value="ready"), scheduler=self.routes.scheduler)

        self.assertEqual(0, self.coordinator(agent).resume_ready())

    def test_all_ready_resumes_exactly_once(self):
        self.waiting_prompt_with_call("succeeded")
        agent = Mock(wait_state=Mock(return_value="ready"), scheduler=self.routes.scheduler)
        coordinator = self.coordinator(agent)

        self.assertEqual(1, coordinator.resume_ready())
        self.assertEqual(0, coordinator.resume_ready())
        self.assertEqual(["p1"], self.routes.scheduler.resumed)

    def test_two_instances_checking_at_once_enqueue_once(self):
        self.waiting_prompt_with_call("succeeded")
        first, second = self.coordinator(), self.coordinator()
        self.assertEqual(1, first.resume_ready() + second.resume_ready())

    def test_a_late_check_from_an_old_round_cannot_wake_the_new_round(self):
        self.waiting_prompt_with_call("succeeded")
        scheduler = self.routes.scheduler
        stale = scheduler.waiting_jobs()[0]  # a checker reads round 1 ...
        self.assertTrue(scheduler.resume("p1", expected_round=stale["wait_round"]))
        scheduler.jobs["p1"]["status"] = "running"  # ... the prompt ran ...
        scheduler.suspend("p1", 8181)  # ... and waits again in round 2

        self.assertFalse(scheduler.resume("p1", expected_round=stale["wait_round"]))
        self.assertEqual("waiting", scheduler.jobs["p1"]["status"])

    def test_a_prompt_no_provider_owns_is_left_alone(self):
        self.routes.scheduler.jobs["p1"] = {"prompt_id": "p1", "status": "waiting"}
        self.assertEqual(0, self.coordinator().resume_ready())

    def test_a_cleared_disk_wait_resumes_when_no_call_is_pending(self):
        self.routes.scheduler.jobs["p1"] = {"prompt_id": "p1", "status": "waiting", "disk_wait": "disk"}
        self.routes.scheduler.disk_budget = Mock(before_submit=Mock(return_value=False))
        self.assertEqual(0, self.coordinator().resume_ready())
        self.routes.scheduler.disk_budget.before_submit.return_value = True
        self.assertEqual(1, self.coordinator().resume_ready())

    def test_a_failed_branch_waits_for_the_other_branch_of_the_round(self):
        first = self.waiting_prompt_with_call("polling")
        second = self.ledger.stage(
            prompt_id="p1", owner_id="u", node_id="19", list_index=0, operation_index=0,
            provider="opc", adapter_version="1", request_fingerprint="fp2",
        )
        self.ledger.begin_submission(second["call_id"], "w")
        self.ledger.record_submitted(second["call_id"], "task2")
        self.ledger.finish(second["call_id"], False, error="provider failed")

        self.assertEqual(0, self.coordinator().resume_ready(), "the other branch is still running")
        self.ledger.finish(first["call_id"], True, {"video_url": "https://cdn/v.mp4"})
        self.assertEqual(1, self.coordinator().resume_ready())
        self.assertEqual(cloud_calls.SUCCEEDED, self.ledger.get(first["call_id"])["state"])

    def test_the_coordinator_is_throttled_for_the_claim_loop(self):
        self.waiting_prompt_with_call("succeeded")
        coordinator = wan_workflow.WorkflowDispatcher([self.workflow], resume_interval=3600)
        self.assertEqual(1, coordinator.resume_ready())
        self.routes.scheduler.jobs["p1"]["status"] = "running"
        self.routes.scheduler.suspend("p1", 8180)
        self.assertEqual(0, coordinator.resume_ready(), "second call within the interval is skipped")

    def test_download_hooks_charge_the_executing_prompts_disk_budget(self):
        checkpoint = self.enter(list_index=1)
        checkpoint.storage = Mock()

        self.workflow.before_download(5)
        self.workflow.downloaded(5)
        self.workflow.downloaded(-5)

        checkpoint.storage.before_write.assert_called_once_with("p1", 5, delivery=True)
        self.assertEqual([(("p1", 5),), (("p1", -5),)],
                         [tuple(c[:1]) for c in checkpoint.storage.written.call_args_list])

    def test_download_hooks_are_harmless_outside_a_managed_execution(self):
        self.workflow.before_download(5)
        self.workflow.downloaded(5)

    def test_suspend_only_for_prompts_this_module_owns(self):
        self.enter()
        self.assertFalse(self.workflow.suspend("p1", 8180))
        self.workflow.submit(object())
        self.assertTrue(self.workflow.suspend("p1", 8180))
        self.assertEqual([("p1", 8180)], self.routes.scheduler.suspended)


if __name__ == "__main__":
    unittest.main()
