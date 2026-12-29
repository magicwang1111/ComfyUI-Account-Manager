"""Checks against a prompt the server actually executed.

The fixture is a real Wan 3.0 Reference To Video prompt taken from
scheduler.sqlite3, so these assertions fail if the wiring drifts away from the
shape production traffic really has — node ids, class names, media ports.
"""

import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "real_wan_reference_prompt.json"


class FakeBlocker:
    def __init__(self, reason=None):
        self.reason = reason


def install_stubs():
    graph = types.ModuleType("comfy_execution.graph")
    graph.ExecutionBlocker = FakeBlocker
    checkpoint = types.ModuleType("comfy_execution.checkpoint")
    checkpoint.current_checkpoint = lambda: None
    utils = types.ModuleType("comfy_execution.utils")
    utils.get_executing_context = lambda: None
    package = types.ModuleType("comfy_execution")
    for name, module in (
        ("comfy_execution", package),
        ("comfy_execution.graph", graph),
        ("comfy_execution.checkpoint", checkpoint),
        ("comfy_execution.utils", utils),
    ):
        sys.modules[name] = module

    workflow_checkpoint = types.ModuleType("real_pkg.workflow_checkpoint")

    class Stub:
        def __init__(self, root, prompt_id, resuming=False, **kwargs):
            self.root = root
            self.prompt_id = prompt_id
            self.resuming = resuming
            self.waiting = False
            self.blocked_nodes = set()

        def mark_blocked(self, node_id):
            self.blocked_nodes.add(node_id)

        @staticmethod
        def discard(root, prompt_id):
            return None

    workflow_checkpoint.WorkflowCheckpoint = Stub
    sys.modules["real_pkg.workflow_checkpoint"] = workflow_checkpoint


# The stubs replace real ComfyUI modules; keep them only while this file's
# modules import, so tests that run later in the same process see the real
# executor (they failed under discovery before this was restored).
STUBBED = ("comfy_execution", "comfy_execution.graph", "comfy_execution.checkpoint", "comfy_execution.utils")
_saved = {name: sys.modules.get(name) for name in STUBBED}
install_stubs()

real_pkg = types.ModuleType("real_pkg")
real_pkg.__path__ = [str(ROOT / "utils")]
sys.modules["real_pkg"] = real_pkg

try:
    sys.modules["real_pkg.checkpoint"] = sys.modules["comfy_execution.checkpoint"]
    wan_workflow = importlib.import_module("real_pkg.wan_workflow")
finally:
    for _name, _module in _saved.items():
        if _module is None:
            sys.modules.pop(_name, None)
        else:
            sys.modules[_name] = _module

spec = importlib.util.spec_from_file_location("cloud_calls_real", ROOT / "utils" / "cloud_calls.py")
cloud_calls = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cloud_calls)


class RealPromptTests(unittest.TestCase):
    def setUp(self):
        self.data = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.prompt = self.data["prompt"]

    def test_the_fixture_really_is_a_wan_reference_prompt(self):
        classes = {node.get("class_type") for node in self.prompt.values()}
        self.assertIn("Wan 3.0 API Reference To Video", classes)
        self.assertIn("Wan 3.0 API Preview Video", classes)

    def test_every_production_wan_class_is_covered(self):
        classes = {
            node.get("class_type")
            for node in self.prompt.values()
            if node.get("class_type", "").startswith("Wan 3.0 API ")
        }
        splittable = set(wan_workflow.WAN_NODE_CLASSES)
        self.assertTrue(
            classes <= splittable | {"Wan 3.0 API Preview Video"},
            f"uncovered Wan classes: {classes - splittable}",
        )

    def test_the_real_prompt_is_recognised_as_managed(self):
        workflow = wan_workflow.WanWorkflow.__new__(wan_workflow.WanWorkflow)
        workflow.enabled = True
        workflow.scheduler = _RunningJobs()
        workflow.ledger = _EmptyLedger()
        workflow.root = Path(tempfile.mkdtemp())
        workflow.registry = None
        workflow.side_effect_patterns = ()

        checkpoint = workflow.checkpoint(self.data["prompt_id"], self.prompt)

        self.assertIsNotNone(checkpoint)
        self.assertEqual(self.data["prompt_id"], checkpoint.prompt_id)

    def test_the_reference_image_port_exists_on_the_real_node(self):
        node = next(
            v for v in self.prompt.values()
            if v.get("class_type") == "Wan 3.0 API Reference To Video"
        )
        inputs = node["inputs"]
        self.assertIn("reference_images", inputs)
        # A link, not a literal: the node receives a batch of images.
        self.assertIsInstance(inputs["reference_images"], list)
        self.assertEqual(2, len(inputs["reference_images"]))


class _RunningJobs:
    disk_budget = None

    def get_job(self, prompt_id):
        return {"prompt_id": prompt_id, "status": "running"}


class _EmptyLedger:
    def by_prompt(self, prompt_id):
        return []


if __name__ == "__main__":
    unittest.main()
