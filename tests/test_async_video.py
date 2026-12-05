"""Startup wiring of the Wan and Seedance hooks under every switch combination.

Uses the real plugin checkouts next to this repository; nothing is submitted.
"""

import importlib
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
AM_ROOT = TESTS.parent
COMFY_ROOT = AM_ROOT.parents[1]
WAN_DIR = AM_ROOT.parent / "ComfyUI-Wan3.0-API"
SEEDANCE_DIR = AM_ROOT.parent / "ComfyUI-Seedance"
sys.path.insert(0, str(COMFY_ROOT))

from comfy.cli_args import args  # noqa: E402

args.cpu = True

package = types.ModuleType("av_am")
package.__path__ = [str(AM_ROOT / "utils")]
sys.modules["av_am"] = package
async_video = importlib.import_module("av_am.async_video")
Registry = importlib.import_module("av_am.checkpoint_registry").CheckpointRegistry


@unittest.skipUnless((WAN_DIR / "nodes.py").is_file() and (SEEDANCE_DIR / "py" / "nodes.py").is_file(),
                     "Wan and Seedance plugin checkouts not found")
class AsyncVideoWiringTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = os.path.join(self.temp.name, "scheduler.sqlite3")
        self.pollers = []
        self.routes = types.SimpleNamespace(scheduler=object(), sessions=object())

    def build(self, port=8180, **switches):
        config = {"wan_plugin_dir": str(WAN_DIR), "seedance_plugin_dir": str(SEEDANCE_DIR), **switches}

        def start(ledger, adapter, **kwargs):
            self.pollers.append((type(adapter).__name__, kwargs.get("providers")))

        return async_video.build(config, port, self.database, self.routes, self.temp.name,
                                 Registry(self.database), start_poller=start)

    def test_both_off_builds_nothing(self):
        self.assertEqual((None, None, None), self.build())
        self.assertEqual([], self.pollers)

    def test_wan_only(self):
        ledger, wan, seedance = self.build(wan_async_schedule=True)
        self.assertIsNotNone(ledger)
        self.assertIsNotNone(wan)
        self.assertIsNone(seedance)
        self.assertEqual([("WanAdapter", ("happywan", "opc", "bailian", "kuaizi", "vapeur"))], self.pollers)
        self.assertEqual(async_video.WAN_NODE_CLASSES, wan.managed_classes)

    def test_seedance_only(self):
        ledger, wan, seedance = self.build(seedance_async_schedule=True)
        self.assertIsNone(wan)
        self.assertTrue(seedance.enabled)
        self.assertEqual([("SeedanceAdapter", ("seedance_ark",))], self.pollers)

    def test_both_on_share_one_ledger_and_check_each_others_nodes(self):
        ledger, wan, seedance = self.build(wan_async_schedule=True, seedance_async_schedule=True)
        self.assertIs(ledger, wan.ledger)
        self.assertIs(ledger, seedance.ledger)
        both = async_video.WAN_NODE_CLASSES + async_video.SEEDANCE_NODE_CLASSES
        self.assertEqual(both, wan.managed_classes)
        self.assertEqual(both, seedance.managed_classes)
        self.assertEqual(2, len(self.pollers))

    def test_port_lists_limit_each_provider(self):
        _, wan, seedance = self.build(port=8187, wan_async_schedule=True, seedance_async_schedule=True,
                                      seedance_async_ports=[8180])
        self.assertIsNotNone(wan)
        self.assertIsNone(seedance)

    def test_a_missing_plugin_turns_only_that_provider_off(self):
        config_dir = os.path.join(self.temp.name, "missing")
        ledger, wan, seedance = async_video.build(
            {"wan_async_schedule": True, "wan_plugin_dir": str(WAN_DIR),
             "seedance_async_schedule": True, "seedance_plugin_dir": config_dir},
            8180, self.database, self.routes, self.temp.name, Registry(self.database),
            start_poller=lambda *a, **k: None)
        self.assertIsNotNone(wan)
        self.assertIsNone(seedance)


if __name__ == "__main__":
    unittest.main()
