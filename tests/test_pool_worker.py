import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
import struct
import tempfile
import threading
import unittest
import uuid

from aiohttp import web
from deploy.pool_worker import Worker


class Execution:
    def __init__(self):
        self.queue, self.history = [], {}
        self.mutex = threading.RLock()
        self.put = self.queue.append
        self.get_current_queue_volatile = lambda: ([], self.queue)
        self.get_tasks_remaining = lambda: len(self.queue)
        self.get = self.task_done = lambda *a: None


def request(job):
    message = {'job': job, 'graph': {'1': dict(class_type='EmptyImage', inputs={})}, 'outputs': ['1'], 'created': 0}
    stream = asyncio.StreamReader()
    raw = json.dumps([message, []]).encode()
    stream.feed_data(struct.pack('!I', len(raw)) + raw)
    stream.feed_eof()
    return SimpleNamespace(method='POST', content=stream)


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_replay_after_process_loss(self):
        job = str(uuid.uuid4())
        claim = uuid.uuid4().hex
        with tempfile.TemporaryDirectory() as state:
            root = Path(state).resolve()
            q = Execution()
            worker = Worker(q, root, 8183)
            self.assertEqual(worker.status()['phase'], 'idle')
            await worker.handle(request(job), 'execute', job, claim)
            self.assertEqual(worker.status()['phase'], 'submitted')
            self.assertEqual(q.queue[0][1], job)
            self.assertEqual(q.queue[0][3]['client_id'], 'pool.'+job)
            with self.assertRaises(web.HTTPConflict):
                await worker.handle(request(job), 'execute', job, claim)
            self.assertEqual(len(q.queue), 1)
            replacement = Worker(Execution(), root, 8183)
            self.assertEqual(replacement.status()['phase'], 'lost')
            with self.assertRaises(web.HTTPConflict):
                await replacement.handle(request(job), 'execute', job, claim)
            with self.assertRaises(web.HTTPConflict):
                await replacement.handle(request(job), 'release', job, uuid.uuid4().hex)
            await replacement.handle(request(job), 'release', job, claim)
            self.assertEqual(replacement.status()['phase'], 'idle')
            with self.assertRaises(web.HTTPConflict):
                await replacement.handle(request(job), 'execute', job, claim)
            self.assertFalse(replacement.queue.queue)

    async def test_only_matching_progress_is_delivered(self):
        job = str(uuid.uuid4())
        with tempfile.TemporaryDirectory() as state:
            worker = Worker(Execution(), Path(state).resolve(), 8187)
            await worker.handle(request(job), 'execute', job, 'a'*32)
            worker.event('pool.foreign', 'executing', dict(prompt_id=job))
            worker.event('pool.'+job, 'executing', dict(prompt_id='foreign'))
            worker.event('pool.'+job, 'executed', dict(prompt_id=job))
            worker.event('pool.'+job, 'executing', dict(prompt_id=job, node=None))
            self.assertFalse(worker.events)
            worker.event('pool.'+job, 'executing', dict(prompt_id=job))
            self.assertEqual(len(worker.events), 1)
            for n in range(300):
                worker.event('pool.'+job, 'progress', dict(prompt_id=job, value=n))
            self.assertEqual(len(worker.events), 256)
            self.assertEqual(json.loads(worker.events[-1])[1]['value'], 299)
