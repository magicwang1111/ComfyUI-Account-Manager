import asyncio
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import types
import threading
import unittest
from contextlib import closing
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from .resource_test_support import connection, metrics, ops


class ConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.server = types.SimpleNamespace(sockets={}, prompt_queue=types.SimpleNamespace(
            get_current_queue_volatile=lambda: ([], []), mutex=threading.Lock(), currently_running={}, queue=[]))
        self.monitor = connection.ConnectionMonitor(self.server, 8180, Path(self.temp.name), lambda user: user == 'admin')
        @web.middleware
        async def auth(request, handler):
            owner = request.headers.get('X-Test-User')
            if not owner: raise web.HTTPUnauthorized()
            request['user_id'], request['user'] = owner, owner
            return await handler(request)
        app = web.Application(middlewares=[self.monitor.middleware(), auth])
        app.on_response_prepare.append(self.monitor.prepared)
        app.router.add_get('/ws', self.websocket)
        app.router.add_get('/api/ws', self.websocket)
        app.router.add_post('/am/monitor/page', self.monitor.heartbeat)
        app.router.add_get('/am/monitor/current', self.monitor.query)
        app.router.add_get('/view', self.file)
        app.router.add_get('/slow/view', self.slow)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.media = Path(self.temp.name) / 'private.mp4'
        self.media.write_bytes(b'0' * (2**20))

    async def test_local_counts_ignore_account_filtered_queue_and_never_block(self):
        queue = self.server.prompt_queue
        queue.currently_running[1] = object()
        queue.queue.append(object())
        self.assertEqual(self.monitor.state()['counts']['running'], 1)
        self.assertEqual(self.monitor.state()['counts']['queued'], 1)
        queue.mutex.acquire()
        try:
            self.assertIsNone(self.monitor.state()['counts']['running'])
        finally:
            queue.mutex.release()

    async def websocket(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        sid = request.query.get('clientId', 'default')
        self.server.sockets.pop(sid, None)
        self.server.sockets[sid] = ws
        try:
            async for _ in ws: pass
        finally: self.server.sockets.pop(sid, None)
        return ws

    async def file(self, request): return web.FileResponse(self.media)

    async def slow(self, request):
        response = web.StreamResponse()
        await response.prepare(request)
        for _ in range(100):
            await response.write(b'0' * 1024)
            await asyncio.sleep(.001)
        return response

    async def test_core_collision_counts_remain_independent(self):
        a = await self.client.ws_connect('/ws?clientId=same', headers={'X-Test-User': 'alice'})
        b = await self.client.ws_connect('/api/ws?clientId=same', headers={'X-Test-User': 'alice'})
        await asyncio.sleep(.02)
        self.assertEqual(self.monitor.state()['counts']['ws_tracked'], 2)
        self.assertEqual(len(self.server.sockets), 1)
        self.assertEqual(len({r['connection_id'] for r in self.monitor.active.values()}), 2)
        await a.close()
        await asyncio.sleep(.02)
        self.assertEqual(self.monitor.state()['counts']['ws_tracked'], 1)
        self.assertEqual(len(self.server.sockets), 0)
        self.assertFalse(b.closed)
        await b.close()
        await asyncio.sleep(.02)
        self.assertFalse(self.monitor.active)
        self.assertFalse(self.monitor.responses)

    async def test_authentication_bounds_and_no_client_username_trust(self):
        self.assertEqual((await self.client.get('/am/monitor/current')).status, 401)
        self.assertEqual((await self.client.get('/am/monitor/current', headers={'X-Test-User':'alice'})).status, 403)
        headers = {'X-Test-User': 'alice'}
        good = {'page_id': 'p1', 'username': 'admin', 'workflow_count': 30, 'prompt': 'DO_NOT_STORE'}
        self.assertEqual((await self.client.post('/am/monitor/page', json=good, headers=headers)).status, 200)
        page = list(self.monitor.pages.values())[0]
        self.assertEqual(page['authenticated_username'], 'alice')
        self.assertNotIn('DO_NOT_STORE', json.dumps(page))
        for invalid in ({'page_id':'<img>'}, {'page_id':'p2', 'workflow_count': True}, {'page_id':'p2', 'video_count':-1}):
            self.assertEqual((await self.client.post('/am/monitor/page', json=invalid, headers=headers)).status, 400)
        self.assertEqual((await self.client.post('/am/monitor/page', data=b'x'*8193, headers=headers)).status, 413)

    async def test_file_response_handler_return_is_not_completion(self):
        response = await self.client.get('/view?filename=private.mp4&token=DO_NOT_STORE', headers={'X-Test-User':'alice','Range':'bytes=0-65535'})
        self.assertEqual(response.status, 206)
        await response.read()
        await asyncio.sleep(.05)
        self.assertFalse(self.monitor.active)
        events = list(self.monitor.events)
        self.assertNotIn('DO_NOT_STORE', json.dumps(events))
        done = next(e for e in events if e['event'] == 'media_request_task_ended')
        self.assertGreaterEqual(done['request_task_ended_at'], done['handler_returned_at'])
        self.assertIsNotNone(done['stream_ended_at'])
        self.assertIsNone(done['file_descriptor_closed_at'])
        self.assertTrue(done['range'])

    async def test_bounded_churn_and_storage_failure_do_not_break_business(self):
        self.monitor.events = connection.collections.deque(maxlen=8)
        for _ in range(80):
            ws = await self.client.ws_connect('/ws', headers={'X-Test-User':'alice'})
            await ws.close()
        await asyncio.sleep(.02)
        self.assertFalse(self.monitor.active)
        self.assertLessEqual(len(self.monitor.events), 8)
        self.assertGreater(self.monitor.dropped, 0)
        with patch.object(self.monitor.storage, 'write', side_effect=OSError('disk full')):
            # Wait for the worker thread to finish the failed write before
            # removing the patch. Keep the next sample outside this test.
            self.monitor.interval = 60
            task = asyncio.create_task(self.monitor.loop())
            try:
                async def wait_for_failure():
                    while not self.monitor.failures:
                        await asyncio.sleep(.01)
                await asyncio.wait_for(wait_for_failure(), timeout=5)
                self.assertGreater(self.monitor.failures, 0)
                ws = await self.client.ws_connect('/ws', headers={'X-Test-User':'alice'})
                await ws.close()
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.monitor.enabled = False
        ws = await self.client.ws_connect('/ws', headers={'X-Test-User':'alice'})
        self.assertFalse(self.monitor.active)
        await ws.close()

    async def test_page_exit_and_ambiguous_client_id(self):
        headers = {'X-Test-User':'alice'}
        ws = await self.client.ws_connect('/ws?clientId=same', headers=headers)
        for page in ('first', 'second'):
            await self.client.post('/am/monitor/page', json={'page_id':page,'client_id':'same'}, headers=headers)
        self.assertIsNone(next(iter(self.monitor.active.values()))['page_id'])
        await self.client.post('/am/monitor/page', json={'page_id':'first','client_id':'same','left':True}, headers=headers)
        self.assertTrue(self.monitor.pages[('alice','first')]['left'])
        await ws.close()

    async def test_initial_server_assigned_sid_is_observed(self):
        ws = await self.client.ws_connect('/ws', headers={'X-Test-User':'alice'})
        await asyncio.sleep(.02)
        self.assertEqual(next(iter(self.monitor.active.values()))['client_id'], 'default')
        await ws.close()

    async def test_aborted_transport_without_ws_close_frame_is_reclaimed(self):
        ws = await self.client.ws_connect('/ws', headers={'X-Test-User':'alice'})
        ws._response.connection.transport.abort()  # isolated client RST, never a production connection
        await asyncio.sleep(.05)
        self.assertFalse(self.monitor.active)
        self.assertFalse(self.monitor.responses)
        self.assertTrue(any(e['event'] == 'websocket_abnormal_close' for e in self.monitor.events))
        await ws.close()

    async def test_chunked_heartbeat_is_bounded_and_parsed_completely(self):
        async def chunks():
            yield b'{"page_'
            await asyncio.sleep(.001)
            yield b'id":"chunked","workflow_count":2}'
        response = await self.client.post('/am/monitor/page', data=chunks(), headers={'X-Test-User':'alice'})
        self.assertEqual(response.status, 200)
        self.assertEqual(self.monitor.pages[('alice','chunked')]['workflow_count'], 2)


class ResourceTests(unittest.TestCase):
    def test_classification_and_redaction(self):
        self.assertEqual(metrics.fd_kind('/private/secret.mp4 (deleted)'), 'video')
        self.assertEqual(metrics.fd_kind('/private/scheduler.sqlite3-wal'), 'sqlite_wal')
        self.assertNotIn('secret', metrics.redacted_path('/private/secret.mp4'))
        self.assertEqual(metrics.endpoint('0100007F:1FF4'), ('127.0.0.1', 8180))

    def test_lifecycle_growth_and_unknown_connection_age(self):
        history = metrics.ResourceHistory()
        def row(at, fd, lifecycle='1:1'):
            return {'at':at, 'fd_total':fd, 'lifecycle':lifecycle, 'cpu_seconds':0, 'tcp':[]}
        self.assertIsNone(history.update(row(0,10))['fd_growth']['300'])
        self.assertEqual(history.update(row(300,15))['fd_growth']['300'], 5)
        reset = history.update(row(400,3,'1:2'))
        self.assertIsNone(reset['fd_growth']['300'])
        self.assertEqual(reset['fd_peak'],3)
        self.assertIsNone(history.update(row(10000,9,'1:2'))['fd_growth']['3600'])

    @unittest.skipUnless(os.name == 'posix', 'Linux /proc required')
    def test_live_proc_file_and_socket_ownership(self):
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/'private.mp4';path.write_bytes(b'x')
            with path.open('rb'):
                row = metrics.sample_process(os.getpid(), 8180)
                self.assertGreaterEqual(row['fd_categories']['video'],1)
                self.assertTrue(row['lifecycle'].startswith(str(os.getpid())+':'))
                self.assertFalse(any(c['state']=='TIME_WAIT' for c in row['tcp']))

    def test_storage_is_bounded_and_stale_snapshots_marked(self):
        with tempfile.TemporaryDirectory() as root:
            store=connection.MonitorStorage(root,8180,retention_days=1/1440,max_bytes=100)
            for at in range(3): store.write({'at':at*60+60,'lifecycle':'x','counts':{}},[{'at':at,'event':'test'}])
            self.assertTrue(store.current()[0]['stale'])
            with closing(sqlite3.connect(Path(root)/'history-8180.sqlite3')) as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM samples').fetchone()[0],1)
            self.assertLessEqual(sum(p.stat().st_size for p in Path(root).glob('events-*')),100)

    def test_watchdog_never_restarts_alive_and_backs_off(self):
        decision, state=ops.recovery_decision({'failures':10},healthy=False,pids=[123],listening=False,now=1000)
        self.assertEqual(decision,'alive_or_starting_do_not_restart')
        decision,state=ops.recovery_decision({'failures':3,'attempts':[900]},healthy=False,pids=[],listening=False,now=1000)
        self.assertEqual(decision,'backoff')
        decision,state=ops.recovery_decision({'failures':3,'attempts':[100,200,300]},healthy=False,pids=[],listening=False,now=1000)
        self.assertEqual(decision,'recovery_limit_alert')

    def test_unsettled_paid_calls_and_queued_work_prevent_maintenance(self):
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/'db'
            with closing(sqlite3.connect(path)) as db, db:
                db.executescript('CREATE TABLE scheduler_jobs(status); CREATE TABLE scheduler_cloud_calls(state);')
                db.execute("INSERT INTO scheduler_cloud_calls VALUES ('polling')")
            self.assertFalse(ops.safe_database(path,8180)[0])
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE scheduler_cloud_calls SET state='succeeded'")
                db.execute("INSERT INTO scheduler_jobs VALUES ('queued')")
            self.assertFalse(ops.safe_database(path,8180)[0])


if __name__ == '__main__': unittest.main()
