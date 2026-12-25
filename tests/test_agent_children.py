from contextlib import closing
import hashlib
import importlib
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

pkg = ModuleType('child_test_utils')
pkg.__path__ = [str(Path(__file__).resolve().parents[1] / 'utils')]
sys.modules[pkg.__name__] = pkg
reader = importlib.import_module('child_test_utils.agent_children')
Store = importlib.import_module('child_test_utils.agent_tasks').AgentTaskStore


class ChildReads(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.store = Store(self.root / 'tasks')
        self.store.create('a', '1', {})
        self.task = self.store.claim()
        self.sessions = Mock()
        self.sessions.users_db.load_users.return_value = {'a': {'username': 'alice'}, 'b': {'username': 'bob'}}
        self.scheduler = reader.SchedulerStore(self.root / 'queue')
        self.history = reader.HistoryStore(self.root / 'history')
        self.api = reader.AgentChildren(SimpleNamespace(store=self.store, sessions=self.sessions),
                                         self.root / 'queue', self.root / 'history', self.root)
        self.payload = {'client_id': 'stable', 'prompt': {}}
        self.pid = self.store.reserve_child(self.task['id'], 'stable', hashlib.sha256(b'{}').hexdigest())[0]['prompt_id']

    def test_exclude_unhealthy_and_unlisted(self):
        with closing(sqlite3.connect(self.root / 'queue')) as db, db:
            for port in range(8180, 8185):
                db.execute('INSERT INTO scheduler_workers(port,pid,last_heartbeat,quarantine_reason) VALUES(?,?,?,?)',
                           (port, 1, 0 if port == 8181 else time.time(), 'bad' if port == 8182 else None))
            db.execute('INSERT INTO scheduler_draining_workers VALUES(8183)')
        self.assertEqual(self.api.scheduler.candidates(range(8180, 8184), 60), [8180])

    def test_lease_revocation(self):
        self.sessions.jwt_auth.decode_access_token.return_value = dict(am_agent=self.task['id'], id='a', am_lease=self.task['lease'])
        self.assertEqual(self.api.authorize('t')['id'], self.task['id'])
        self.store.cancel(self.task['id'], 'a')
        with self.assertRaises(PermissionError):
            self.api.authorize('t')

    def test_uncertain_then_accepted(self):
        self.assertEqual(self.api.receipt(self.task, self.payload)['status'], 409)
        with self.assertRaises(ValueError):
            self.api.receipt(self.task, dict(self.payload, prompt={'x': 1}))
        with closing(sqlite3.connect(self.root / 'queue')) as db, db:
            db.execute('INSERT INTO scheduler_jobs(prompt_id,owner_id,priority,payload,status,concurrency_limit,submitted_at) '
                       "VALUES(?, 'a', 1, '{}', 'queued', 1, 0)", (self.pid,))
        self.assertEqual(self.api.receipt(self.task, self.payload)['body']['prompt_id'], self.pid)
        self.assertEqual(self.api.result(self.task, self.pid), {})
        with self.assertRaises(PermissionError):
            self.api.result(self.task, 'other')

    def test_history_and_output_ownership(self):
        folder = '2026-12-25/alice'
        path = self.root / folder / 'ok.mp4'
        path.parent.mkdir(parents=True)
        path.write_bytes(b'video')
        item = dict(user_id='b', outputs={'1': {'images': [dict(filename=path.name, subfolder=folder)]}})
        self.history.save(self.pid, item, 5)
        self.assertFalse(self.api.result(self.task, self.pid))
        with self.assertRaises(PermissionError):
            self.api.output_file(self.task, folder, path.name)
        self.history.save(self.pid, dict(item, user_id='a'), 5)
        self.assertEqual(self.api.output_file(self.task, folder, path.name), path)
        for bad in ['2026-12-25/bob', folder + '/../bob', '../alice']:
            with self.assertRaises(PermissionError):
                self.api.output_file(self.task, bad, path.name)
