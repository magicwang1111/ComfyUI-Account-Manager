from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from tools.worker_safety_review import protocol, review


class ReviewTests(unittest.TestCase):
    def test_missing_files_stay_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertTrue(all(row["missing"] for row in protocol(root).values()))
            self.assertTrue(all(count is None for count in review(*[root / "absent"] * 3).values()))
            self.assertEqual(list(root.iterdir()), [])

    def test_counts_are_private_and_query_only(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "test.db"
            with closing(sqlite3.connect(db)) as conn:
                conn.executescript("""
                    CREATE TABLE scheduler_cloud_calls(state TEXT, provider_task_id TEXT);
                    INSERT INTO scheduler_cloud_calls VALUES('submission_unknown','private');
                    CREATE TABLE pending_history(claim_id TEXT);
                    INSERT INTO pending_history VALUES('private');
                """)
            before = db.read_bytes()
            counts = review(db, db, db)
            self.assertEqual(counts["unknown_submissions"], 1)
            self.assertEqual(counts["pending_history"], 1)
            self.assertIsNone(counts["running"])
            self.assertNotIn("private", str(counts))
            self.assertEqual(db.read_bytes(), before)
