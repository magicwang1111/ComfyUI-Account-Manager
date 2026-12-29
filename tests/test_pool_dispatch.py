import asyncio
from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock
import uuid

from deploy import pool_dispatch as pool

spec = importlib.util.spec_from_file_location('scheduler_store', Path(__file__).parents[1]/'utils'/'scheduler_store.py')
scheduler = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scheduler)


class PoolDispatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = scheduler.SchedulerStore(Path(folder.name)/'scheduler.sqlite3',
                resource_concurrency_limits={'api': 2}, admin_concurrency_limit=0)
        self.ready = {port: dict(pid=os.getpid(), epoch=uuid.uuid4().hex, started=time.time()) for port in pool.PORTS}
        for port, state in self.ready.items():
            pool.enroll(self.store, port, state)

    def submit(self, uid, slot, admin=False):
        job = str(uuid.uuid4())
        pool.admit(self.store, job, uid, slot, admin)
        return job

    def test_fairness_concurrency_real_owner_and_rotation(self):
        admin = 'editor:' + str(uuid.uuid4())
        alice = [self.submit('alice', 1) for _ in range(3)]
        bob = [self.submit('bob', 1) for _ in range(2)]
        privileged = [self.submit(admin, 5, True) for _ in range(4)]
        jobs = [pool.next_job(self.store, self.ready, i+3) for i in range(8)]
        self.assertEqual([r[0] for r in jobs], list(pool.PORTS[3:]+pool.PORTS[:3]))
        self.assertEqual([r[1] for r in jobs], [alice[0], bob[0], privileged[0], alice[1], bob[1], *privileged[1:]])
        self.assertEqual([r[3] for r in jobs], [8180,8180,8184,8180,8180,8184,8184,8184])
        self.assertEqual(self.store.get_job(privileged[-1])['concurrency_limit'], 0)
        self.assertEqual(self.store.get_job(alice[2])['status'], 'queued')
        self.assertEqual(len(pool.snapshot(self.store)[0]), 8)
        for port, job, claim, home in jobs[::-1]:
            self.assertTrue(self.store.complete(job, port, True, claim_id=claim))
            if job == privileged[3]:
                self.assertIsNone(pool.next_job(self.store, self.ready, 0))
        self.assertEqual(pool.next_job(self.store, self.ready, 0)[1], alice[-1])
        self.assertFalse(pool.snapshot(self.store)[1])

    def test_waiting_frees_workers_without_bypassing_owner_limits(self):
        a, b, c = [self.submit('alice', 1) for _ in range(3)]
        for job in (a, b):
            port, actual, claim, _ = pool.next_job(self.store, self.ready, 0)
            self.assertEqual((port, actual), (8180, job))
            self.store.suspend(job, port, claim_id=claim, keep_last_port=True)
            self.assertEqual(self.store.get_job(job)['worker_port'], 8180)
            self.assertEqual(pool.snapshot(self.store)[0], {})
        self.assertIsNone(pool.next_job(self.store, self.ready, 0))
        other = self.submit('bob', 1)
        self.assertEqual(pool.next_job(self.store, self.ready, 0)[1], other)
        self.assertTrue(self.store.resume(b, expected_round=1))
        self.assertFalse(self.store.resume(b, expected_round=1))
        port, actual, claim, _ = pool.next_job(self.store, self.ready, 1)
        self.assertEqual((port, actual), (8181, b))
        self.assertIsNone(pool.next_job(self.store, self.ready, 2))
        self.assertTrue(self.store.complete(b, port, True, claim_id=claim))
        self.assertEqual(pool.next_job(self.store, self.ready, 2)[1], c)

    def test_duplicate_admission_and_draining(self):
        job = self.submit('alice', 2)
        pool.admit(self.store, job, 'alice', 2, False)
        for uid, slot, exempt in (('alice', 3, False), ('bob', 2, False), ('alice', 2, True), ('editor:x', 2, True)):
            with self.assertRaises(ValueError):
                pool.admit(self.store, job, uid, slot, exempt)
        with closing(self.store._connect()) as db:
            db.execute('INSERT INTO scheduler_draining_workers VALUES(8180)')
        a = pool.next_job(self.store, self.ready, 0)
        self.assertEqual(a[0], 8181)
        self.assertEqual(json.loads(self.store.get_job(job)['payload']), [0, job, {}, {'home': 2}, [], {}])
        self.assertTrue(self.store.complete(job, a[0], True, claim_id=a[2]))
        pool.admit(self.store, job, 'alice', 2, False)
        self.assertEqual(pool.snapshot(self.store), ({}, False))
        self.assertEqual(self.store.get_job(job)['ingress_port'], 443)

    async def test_no_resubmit_after_ambiguous_handoff_or_delivery(self):
        job = self.submit('alice', 1)
        args = port, _, claim, home = pool.next_job(self.store, self.ready, 4)
        dispatch = pool.Dispatch(self.store, {})
        dispatch.relay = AsyncMock(side_effect=asyncio.TimeoutError)
        with self.assertRaises(asyncio.TimeoutError):
            await dispatch.settle(*args, fresh=True)
        dispatch.state = AsyncMock(return_value=dict(current=dict(job=job, claim=claim), phase='finished'))
        dispatch.progress = AsyncMock()
        dispatch.call = AsyncMock(side_effect=[{'receipt':None}, {'receipt':{'status':'completed'}}, {}])
        with self.assertRaises(asyncio.TimeoutError):
            await dispatch.settle(*args, fresh=False)
        await dispatch.settle(*args, fresh=False)
        self.assertEqual([a.args[3] for a in dispatch.relay.await_args_list], ['worker/execute/'+job,'home/deliver/'+job])
        self.assertEqual(self.store.get_job(job)['status'], 'completed')
        self.assertEqual(self.store.get_job(job)['worker_port'], 8184)
        self.assertEqual(dispatch.call.await_args.args, (port, 'worker/release/'+job))

    async def test_park_release_resume_after_dispatch_restart(self):
        job = self.submit('alice', 3)
        port, _, claim, home = args = pool.next_job(self.store, self.ready, 1)
        dispatch = pool.Dispatch(self.store, {})
        dispatch.progress = AsyncMock()
        dispatch.state = AsyncMock(return_value=dict(phase='parked', current=dict(job=job,claim=claim)))
        dispatch.relay = AsyncMock(return_value={'round':1})
        dispatch.call = AsyncMock(side_effect=asyncio.TimeoutError())
        with self.assertRaises(asyncio.TimeoutError):
            await dispatch.settle(*args, fresh=False)
        self.assertEqual(self.store.get_job(job)['status'], 'waiting')
        dispatch.relay.assert_awaited_once_with(port,home,'worker/stage/'+job,'home/stage/'+job,claim)
        dispatch.call = AsyncMock(return_value={})
        await dispatch.inspect(port,{})
        dispatch.call.assert_awaited_once_with(port,'worker/release/'+job,post=True,claim=claim)
        row, = pool.suspended(self.store)
        new = pool.Dispatch(self.store, {})
        new.call = AsyncMock(side_effect=[dict(round=1,ready=False),dict(round=1,ready=True)])
        await new.advance(row)
        self.assertIsNone(pool.next_job(self.store,self.ready,0))
        await new.advance(row)
        self.assertEqual(pool.next_job(self.store,self.ready,7)[:2], (8187,job))
        self.assertEqual(pool.suspended(self.store), [])

    async def test_restart_before_delivery_fails_closed(self):
        job = self.submit('alice', 2)
        args = pool.next_job(self.store, self.ready, 3)
        dispatch = pool.Dispatch(self.store, {})
        dispatch.relay = AsyncMock()
        dispatch.progress = AsyncMock()
        dispatch.state = AsyncMock(return_value=dict(current=None, phase='idle'))
        dispatch.call = AsyncMock(side_effect=[{'receipt':None}, {'status':'failed','node_id':'16','node_type':'Qwen Agent',
                                    'error_code':'upload','traceback':'sensitive'}])
        await dispatch.settle(*args, fresh=False)
        dispatch.relay.assert_not_awaited()
        result = self.store.get_job(job)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(json.loads(result['error'].removeprefix('pool.v1 ')),
                         {'job':job,'node_id':'16','node_type':'Qwen Agent','error_code':'upload'})
