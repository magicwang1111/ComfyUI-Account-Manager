from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
import uuid

from aiohttp import web
from deploy import pool_home, canvas_workspace as workspace


class Queue:
    def __init__(self):
        self.mutex = threading.RLock()
        self.queue = []
        self.currently_running = {}
        self.task_counter = 0
        self.history = {}
        self.put = self.queue.append
        self.get_current_queue = self.get_current_queue_volatile = lambda: (list(self.currently_running.values()), self.queue)
        self.get_tasks_remaining = lambda: len(self.queue) + len(self.currently_running)
        self.get_history = lambda *a, **kw: self.history
        self.ExecutionStatus = dict

    def task_done(self, key, result, status, process_item):
        item = process_item(self.currently_running.pop(key))
        self.history[item[1]] = dict(prompt=item, status=status, **result)


class HomeTests(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.TemporaryDirectory()
        self.addCleanup(self.state.cleanup)
        self.root = Path(self.state.name).resolve()
        self.events = []

    def load(self):
        q = Queue()
        workspace._install_queue(q, 100)
        server = SimpleNamespace(prompt_queue=q, queue_updated=lambda: None,
                                 send_sync=lambda *event: self.events.append(event))
        return pool_home.Home(server, self.root)

    def test_restored_prompts_preserve_owner_and_complete_out_of_order(self):
        home = self.load()
        a, b = str(uuid.uuid4()), str(uuid.uuid4())
        for job, token in [(a, 'a'*32), (b, 'b'*32)]:
            with workspace.context(token):
                home.queue.put((1, job, {'x': 'synthetic'}, dict(client_id=token+'_shared', create_time=42), ['1'], {}))
        home = self.load()
        self.assertEqual(home.queue.get_tasks_remaining(), 2)
        for i in range(2):
            self.assertEqual(home.start(b)[1][1], b)
        with workspace.context('a'*32):
            self.assertEqual(home.queue.get_current_queue()[0], [])
            self.assertEqual(home.queue.get_tasks_remaining(), 1)
        info = home.finish(b, {'outputs': {'1': {'images': [dict(filename='a.png', type='output')]}},
                               'status': dict(completed=True, status_str='success',
                                              messages=[['execution_success', dict(prompt_id=b)]])})
        self.assertEqual(info['status'], 'completed')
        self.assertEqual(self.events[0][1]['output']['images'][0]['subfolder'], b.replace('-', ''))
        self.assertTrue(all(event[2] == 'b'*32 + '_shared' for event in self.events))
        self.assertNotIn('_am_workspace', json.dumps(home.queue.history[b]))
        self.assertEqual(home.finish(a, pool_home.error(a, 'result'))['error_code'], 'result')
        self.assertEqual(self.load().queue.get_tasks_remaining(), 0)
        self.assertEqual(home.receipt(b), info)
        with closing(sqlite3.connect(home.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM pending WHERE item IS NOT NULL OR token IS NOT NULL').fetchone(), (0,))

    def test_kling_history_scoped_to_workspace_and_node(self):
        home = self.load()
        a, b = str(uuid.uuid4()), str(uuid.uuid4())
        for job, token in [(a, 'a'*32), (b, 'b'*32)]:
            with workspace.context(token):
                home.queue.put((1, job, {}, {}, [], {}))
        state = dict(calls=dict.fromkeys(('1','2'), 'Comfyui-Kling-Wrapper Kling 4.5 Reference2Video'),
                     pending=['1','2'], errors={})
        home.record_kling(a, state)
        self.assertEqual(home.kling_rows(b), [])
        self.assertEqual(home.kling_rows(a)[0]['status'], 'processing')
        home.record_kling(a, dict(state, pending=[], errors={'2':'result'}))
        rows = self.load().kling_rows(a)
        self.assertEqual(len(rows), 2)
        page = pool_home.history_page(rows, 'all', 30, 1, '', a)
        self.assertEqual(page['tasks'][0]['status'], 'succeeded')
        second = pool_home.history_page(rows, 'all', 30, 1, page['next_cursor'], '')
        self.assertEqual(second['tasks'][0]['status'], 'failed')
        self.assertEqual(pool_home.history_page(rows, 'failed', 30, 2, '', b)['tasks'], [])
        self.assertNotIn('a'*32, json.dumps(rows))

    def test_reject_untrusted_jobs_and_foreign_events(self):
        home = self.load()
        with workspace.context('a'*32):
            for bad in ('../job', 'x'*36, str(uuid.uuid1()), str(uuid.uuid4()).upper()):
                with self.assertRaises(web.HTTPException):
                    home.queue.put((1, bad, {}, {}, [], {}))
            job = str(uuid.uuid4())
            home.queue.put((1, job, {}, {}, [], {}))
        with self.assertRaises(web.HTTPConflict):
            home.finish(job, pool_home.error(str(uuid.uuid4()), 'unknown'))
        self.assertIsNone(home.receipt(job))
        self.assertFalse(self.events)
