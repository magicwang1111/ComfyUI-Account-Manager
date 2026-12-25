import importlib.util
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('shared_scan', Path(__file__).parents[1]/'utils/shared_scan.py')
scan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scan)


class ScanTests(unittest.TestCase):
    def test_missing_directory_runs_original_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(scan.scan_due('db', 'work', 1, Path(tmp)/'absent'))

    @unittest.skipUnless(os.name == 'posix', 'production advisory lock')
    def test_one_scanner_per_scope_and_failover(self):
        with tempfile.TemporaryDirectory() as tmp:
            def due(scope):
                return scan.scan_due('db', scope, 2, Path(tmp))
            with patch.object(scan.time, 'monotonic', return_value=100):
                with ThreadPoolExecutor(8) as pool:
                    self.assertEqual(sum(pool.map(due, ['a']*8)), 1)
                self.assertTrue(due('b'))
            with patch.object(scan.time, 'monotonic', return_value=102):
                self.assertTrue(due('a'))
