"""Checkpoint manifest publication record and loss classification (P0-D)."""

import importlib
import importlib.util
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

UTILS = Path(__file__).resolve().parents[1] / "utils"
COMFY_ROOT = Path(__file__).resolve().parents[3]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


registry_module = load("checkpoint_registry_tests", UTILS / "checkpoint_registry.py")
CheckpointRegistry = registry_module.CheckpointRegistry


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.registry = CheckpointRegistry(os.path.join(self.temp_dir.name, "scheduler.sqlite3"))

    def test_a_prompt_that_never_published_is_distinguished_from_a_lost_one(self):
        self.assertEqual(registry_module.NEVER_PUBLISHED, self.registry.classify("p1", False))

        self.registry.published("p1", 3)

        self.assertEqual(registry_module.PUBLISHED, self.registry.classify("p1", True))
        self.assertEqual(registry_module.LOST, self.registry.classify("p1", False))
        row = self.registry.get("p1")
        self.assertEqual(1, row["publish_count"])
        self.assertEqual(3, row["node_count"])

    def test_rounds_count_each_execution(self):
        self.assertEqual(1, self.registry.begin_run("p1"))
        self.assertEqual(2, self.registry.begin_run("p1"))
        self.assertEqual(registry_module.NEVER_PUBLISHED, self.registry.classify("p1", False))

    def test_loss_is_recorded_with_its_reason(self):
        self.registry.published("p1", 1)
        self.registry.mark_lost("p1", "gone")
        row = self.registry.get("p1")
        self.assertEqual("gone", row["lost_reason"])
        self.assertIsNotNone(row["lost_at"])

    def test_two_instances_share_the_record(self):
        other = CheckpointRegistry(self.registry.database)
        self.registry.published("p1", 1)
        self.assertEqual(registry_module.LOST, other.classify("p1", False))


class SideEffectTests(unittest.TestCase):
    PROMPT = {
        "3": {"class_type": "LoadImage", "inputs": {}},
        "5": {"class_type": "ComfyUI-Seedance Upload Asset", "inputs": {"image": ["3", 0]}},
        "7": {"class_type": "ComfyUI-Seedance Create Asset Group", "inputs": {}},
        "9": {"class_type": "Text Multiline", "inputs": {"text": "hi"}},
        "19": {"class_type": "Wan 3.0 API Reference To Video", "inputs": {"prompt": ["9", 0], "image": ["5", 0]}},
        "22": {"class_type": "Wan 3.0 API Text To Video", "inputs": {"prompt": ["9", 0]}},
    }

    def test_finds_side_effect_nodes_upstream_of_the_target(self):
        found = registry_module.upstream_side_effects(self.PROMPT, ["19"])
        self.assertEqual([("5", "ComfyUI-Seedance Upload Asset")], found)

    def test_ignores_side_effect_nodes_that_are_not_upstream(self):
        self.assertEqual([], registry_module.upstream_side_effects(self.PROMPT, ["22"]))

    def test_no_patterns_means_no_blocking(self):
        self.assertEqual([], registry_module.upstream_side_effects(self.PROMPT, ["19"], patterns=()))


try:
    sys.path.insert(0, str(COMFY_ROOT))
    from comfy.cli_args import args as _args

    _args.cpu = True
    import execution  # noqa: F401
    import torch

    _package = types.ModuleType("registry_am_tests")
    _package.__path__ = [str(UTILS)]
    sys.modules.setdefault("registry_am_tests", _package)
    WorkflowCheckpoint = importlib.import_module("registry_am_tests.workflow_checkpoint").WorkflowCheckpoint
    CacheEntry = execution.CacheEntry
except Exception:  # pragma: no cover - needs the ComfyUI environment
    WorkflowCheckpoint = None


@unittest.skipIf(WorkflowCheckpoint is None, "ComfyUI environment not available")
class RealCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name) / "checkpoints"
        self.registry = CheckpointRegistry(os.path.join(self.temp_dir.name, "scheduler.sqlite3"))

    def test_publishing_a_manifest_is_recorded_outside_the_directory(self):
        checkpoint = WorkflowCheckpoint(self.root, "p1", registry=self.registry)
        checkpoint.save("3", CacheEntry(ui=None, outputs=[["text"]]))

        WorkflowCheckpoint.discard(self.root, "p1")

        self.assertEqual(registry_module.LOST, self.registry.classify("p1", False))

    def test_a_lost_checkpoint_fails_with_the_given_reason(self):
        checkpoint = WorkflowCheckpoint(self.root, "p1", resuming=True, lost_reason="清单丢失")
        with self.assertRaisesRegex(FileNotFoundError, "清单丢失"):
            checkpoint.load("3")

    def test_a_missing_referenced_file_is_reported_as_such(self):
        checkpoint = WorkflowCheckpoint(self.root, "p1", registry=self.registry)
        checkpoint.save("3", CacheEntry(ui=None, outputs=[[torch.ones(2)]]))
        tensor = next(checkpoint.directory.glob("*.pt"))
        tensor.unlink()

        resumed = WorkflowCheckpoint(self.root, "p1", resuming=True)
        with self.assertRaisesRegex(FileNotFoundError, "张量文件缺失"):
            resumed.load("3")


if __name__ == "__main__":
    unittest.main()
