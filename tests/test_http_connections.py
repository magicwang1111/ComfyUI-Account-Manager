import asyncio
import gc
import json
import os
from pathlib import Path
import tempfile
import time
import types
import unittest
import weakref
from unittest.mock import patch

from aiohttp import ClientSession, TCPConnector, web
from aiohttp.test_utils import TestServer

from .resource_test_support import connection, module

http_module = module('utils.http_connection_monitor', 'utils/http_connection_monitor.py')
peaks_module = module('utils.http_peaks', 'utils/http_peaks.py')


class HTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.monitor = connection.ConnectionMonitor(types.SimpleNamespace(sockets={}, prompt_queue=None),
            8180, Path(self.temp.name), lambda user:user == 'admin')
        self.http = self.monitor.http
        self.stream_ready, self.stream_finish = asyncio.Event(), asyncio.Event()
        self.captured = []
        @web.middleware
        async def identity(request, handler):
            if request.headers.get('X-Test-User'):
                request['user_id'] = request['user'] = request.headers['X-Test-User']
            return await handler(request)
        self.app = web.Application(middlewares=[self.monitor.middleware(), identity, self.monitor.identity_middleware()])
        self.app.on_response_prepare.append(self.monitor.prepared)
        self.app.router.add_get('/assets/{name}', self.asset)
        self.app.router.add_get('/stream', self.stream)
        self.app.router.add_get('/ws', self.ws)
        self.app.router.add_get('/view', self.file)
        self.app.router.add_post('/upload', self.upload)
        self.file_path = Path(self.temp.name)/'test.mp4'
        self.file_path.write_bytes(b'0'*(1024*1024))
        self.server = TestServer(self.app)
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        self.client = ClientSession(connector=TCPConnector(limit=1))
        self.addAsyncCleanup(self.client.close)

    async def asset(self, request):
        self.captured.append(weakref.ref(request.transport))
        return web.Response(body=b'test')

    async def file(self, request): return web.FileResponse(self.file_path)

    async def upload(self, request):
        length = 0
        async for chunk in request.content.iter_chunked(65536): length += len(chunk)
        return web.json_response({'length':length})

    async def stream(self, request):
        response = web.StreamResponse()
        await response.prepare(request)
        await response.write(b'a')
        self.stream_ready.set()
        await self.stream_finish.wait()
        await response.write(b'b')
        return response

    async def ws(self, request):
        response = web.WebSocketResponse()
        await response.prepare(request)
        async for msg in response: await response.send_str(msg.data)
        return response

    async def get(self, path='/assets/one.js', user=None):
        async with self.client.get(self.server.make_url(path), headers={'X-Test-User':user} if user else {}) as response:
            await response.read()
        await asyncio.sleep(.01)
        return self.http.snapshot()

    async def test_one_transport_multiple_requests_and_users_no_ip_attribution(self):
        first = await self.get(user='alice')
        key = first['connections'][0]['connection_id']
        await self.get('/assets/two.css?secret=must-not-appear', 'bob')
        state = await self.get('/assets/three.js')
        self.assertEqual(len(state['connections']), 1)
        row = state['connections'][0]
        self.assertEqual(row['connection_id'], key)
        self.assertEqual(row['request_count'], 3)
        self.assertEqual(row['identity_confidence'], 'observed_multiple')
        self.assertEqual(row['authenticated_user_ids'], ['alice','bob'])
        self.assertEqual(row['unauthenticated_requests'], 1)
        self.assertEqual(row['connection_state'], 'idle_http')
        self.assertEqual(row['effective_keepalive_timeout'], 3630)
        self.assertEqual(state['summary']['reused_connection_ratio'], 1)
        self.assertAlmostEqual(state['summary']['reused_request_ratio'], 2/3)
        self.assertNotIn('must-not-appear', json.dumps(state))
        self.assertEqual(state['user_routes']['alice']['routes']['javascript']['requests'], 1)
        self.assertEqual(state['user_routes']['bob']['routes']['css']['requests'], 1)

    async def test_idle_reclaim(self):
        await self.get(user='alice')
        self.assertEqual(self.http.reclaim(60,64),0)
        self.assertEqual(self.http.reclaim(0,64),1)

    async def test_stream_is_never_idle_before_write_eof(self):
        response = await self.client.get(self.server.make_url('/stream'))
        await self.stream_ready.wait()
        state = self.http.snapshot()
        self.assertEqual(state['summary']['idle_http'], 0)
        self.assertEqual(self.http.reclaim(0,0),0)
        self.assertEqual(state['connections'][0]['connection_state'], 'sending_stream')
        self.assertIsNone(state['connections'][0]['last_response_completed_at'])
        self.stream_finish.set()
        self.assertEqual(await response.read(), b'ab')
        await asyncio.sleep(.01)
        self.assertEqual(self.http.snapshot()['summary']['idle_http'], 1)

    async def test_pipeline_is_one_connection_and_two_completed_requests(self):
        reader,writer = await asyncio.open_connection(self.server.host,self.server.port)
        try:
            writer.write(b'GET /assets/a.js HTTP/1.1\r\nHost: localhost\r\n\r\n'*2)
            await writer.drain()
            for _ in range(2):
                await reader.readuntil(b'\r\n\r\n'); self.assertEqual(await reader.readexactly(4),b'test')
            await asyncio.sleep(.02)
            state = self.http.snapshot()
            self.assertEqual(state['summary']['idle_http'],1)
            self.assertEqual(state['connections'][0]['request_count'],2)
        finally:
            writer.close(); await writer.wait_closed()

    async def test_response_sent_but_unread_upload_body_is_not_idle(self):
        reader,writer = await asyncio.open_connection(self.server.host,self.server.port)
        try:
            # The GET-only route returns 405 before this request body has arrived.
            writer.write(b'POST /assets/a.js HTTP/1.1\r\nHost: localhost\r\nContent-Length: 1000000\r\n\r\na')
            await writer.drain()
            header=await reader.readuntil(b'\r\n\r\n')
            self.assertIn(b'405',header)
            length=int(next(line.split(b':')[1] for line in header.split(b'\r\n') if line.lower().startswith(b'content-length:')))
            await reader.readexactly(length)
            await asyncio.sleep(.02)
            self.assertEqual(self.http.snapshot()['summary']['idle_http'],0)
        finally:
            writer.close(); await writer.wait_closed()

    async def test_aborted_stream_never_appears_as_idle(self):
        response = await self.client.get(self.server.make_url('/stream'))
        await self.stream_ready.wait()
        response.close()
        await asyncio.sleep(.02)
        self.stream_finish.set()
        await asyncio.sleep(.03)
        state=self.http.snapshot()
        self.assertEqual(state['summary']['idle_http'],0)
        self.assertEqual(state['summary']['observed_connections'],0)
        self.assertEqual(state['summary']['closed_idle_distribution'].get('unknown'),1)

    async def test_http_disable_preserves_existing_monitor(self):
        with patch.dict(os.environ, {'AM_HTTP_MONITOR_ENABLED':'0'}):
            disabled=connection.ConnectionMonitor(types.SimpleNamespace(sockets={},prompt_queue=None),8180,Path(self.temp.name),lambda _:True)
        self.assertIsNone(disabled.http)
        self.assertIsNone(disabled.state()['http'])

    async def test_range_file_and_upload_completion(self):
        async with self.client.get(self.server.make_url('/view?filename=private.mp4&token=secret'), headers={'Range':'bytes=10-19'}) as response:
            self.assertEqual(response.status, 206)
            self.assertEqual(len(await response.read()), 10)
        await asyncio.sleep(.01)
        state = self.http.snapshot()
        self.assertEqual(state['connections'][0]['connection_state'], 'idle_http')
        self.assertEqual(state['routes']['video']['status_codes'], {'206':1})
        self.assertNotIn('private.mp4', json.dumps(state))
        async with self.client.post(self.server.make_url('/upload'), data=b'x'*(2**20)) as response:
            self.assertEqual((await response.json())['length'], 2**20)

    async def test_ws_not_idle_and_close_does_not_retain_transport(self):
        ws = await self.client.ws_connect(self.server.make_url('/ws'))
        await asyncio.sleep(.01)
        self.assertEqual(self.http.snapshot()['summary']['websocket'], 1)
        await ws.send_str('progress-test')
        self.assertEqual((await ws.receive()).data, 'progress-test')
        await ws.close()
        await asyncio.sleep(.02)
        state = self.http.snapshot()
        self.assertEqual(state['summary']['observed_connections'], 0)
        self.assertFalse(self.http.requests)

    async def test_distinct_transports_same_ip_and_fd_reuse(self):
        keys = set()
        for _ in range(40):
            async with ClientSession() as client:
                async with client.get(self.server.make_url('/assets/a.js')) as response: await response.read()
                await asyncio.sleep(.001)
                keys.update(r['connection_id'] for r in self.http.snapshot()['connections'])
            await asyncio.sleep(.001)
            self.http.sweep()
        await asyncio.sleep(.02)
        gc.collect(); self.http.sweep()
        self.assertEqual(len(keys), 40)
        self.assertFalse(self.http.rows)
        self.assertFalse(self.http.by_transport)
        self.assertTrue(all(ref() is None for ref in self.captured))

    async def test_closed_transport_key_removed_even_if_other_code_retains_object(self):
        await self.get()
        retained=self.captured[0]()
        await self.client.close()
        await asyncio.sleep(.02)
        self.http.sweep()
        self.assertTrue(retained.is_closing())
        self.assertFalse(self.http.rows)
        self.assertFalse(self.http.by_transport)

    async def test_unknown_version_never_asserts_idle(self):
        self.http.completion_adapter = False
        state = await self.get()
        self.assertEqual(state['connections'][0]['connection_state'], 'unknown')
        self.assertIsNone(state['connections'][0]['last_response_completed_at'])

    async def test_telemetry_failure_does_not_fail_request_and_state_bounded(self):
        with patch.object(self.http, 'begin', side_effect=RuntimeError('simulated')):
            async with self.client.get(self.server.make_url('/assets/a.js')) as response:
                self.assertEqual(response.status, 200)
        self.http.max_records = 1
        await self.get(user='alice')
        async with ClientSession() as client:
            async with client.get(self.server.make_url('/assets/b.js'), headers={'X-Test-User':'bob'}) as response:
                self.assertEqual(response.status, 200)
        self.assertEqual(len(self.http.rows), 1)
        self.assertGreater(self.http.dropped, 0)

    async def test_storage_backward_compatibility_and_route_history(self):
        await self.get(user='alice')
        state = self.monitor.state()
        state['lifecycle'] = self.http.lifecycle
        self.monitor.storage.write(state, [])
        history = self.monitor.storage.history()
        self.assertEqual(history[0]['http_routes']['routes']['javascript']['requests'], 1)
        self.assertEqual(history[0]['http_summary']['idle_http'], 1)

    async def test_history_routes_only_expand_lifecycle_endpoints(self):
        await self.get(user='alice')
        state=self.monitor.state();state['lifecycle']=self.http.lifecycle
        now=time.time()
        for index in range(6):
            state['at']=now-(5-index)*60
            self.monitor.storage.write(state,[])
        history=self.monitor.storage.history()
        self.assertEqual(len(history),6)
        self.assertIn('http_routes',history[0]);self.assertIn('http_routes',history[-1])
        self.assertTrue(all('http_routes' not in row and 'http_routes_zlib' not in row for row in history[1:-1]))

    async def test_user_cardinality_and_browser_declarations_are_bounded(self):
        for i in range(280):
            async with self.client.get(self.server.make_url('/assets/test.js'),headers={'X-Test-User':f'user-{i}'}) as response:
                await response.read()
        await asyncio.sleep(.01)
        state=self.http.snapshot()
        row=state['connections'][0]
        self.assertEqual(len(row['authenticated_user_ids']),16)
        self.assertEqual(len(state['user_routes']),256)
        self.assertTrue(row['identities_truncated'])
        self.assertEqual(row['identity_confidence'],'observed_multiple')
        self.assertFalse(state['summary']['tracking_complete'])


class PeakTests(unittest.TestCase):
    def test_growth_forecast_cooldown_and_business_day(self):
        peaks = peaks_module.HTTPPeaks()
        http = types.SimpleNamespace(rows={}, totals={'opened':0,'closed':0})
        peaks.observe(30, http, 1024, now=100000)
        http.totals['opened'] = 450
        signals = peaks.observe(480, http, 1024, now=100006)
        self.assertIn('http_connections_surge', signals)
        state = peaks.snapshot()
        self.assertEqual(state['fd']['max'], 480)
        self.assertAlmostEqual(state['seconds_to_fd_limit_estimate'], 544/75)
        self.assertFalse(peaks.observe(480, http, 1024, now=100008))

    def test_no_unobserved_tcp_marked_idle(self):
        resource = {'tcp':[{'direction':'inbound', 'fds':[1], 'local_ip':'127.0.0.1','local_port':8180,
                            'remote_ip':'127.0.0.1','remote_port':9999,'inode':'12'}]}
        http = {'connections':[], 'summary':{}}
        peaks_module.correlate_http(resource, http)
        self.assertEqual(http['summary']['os_inbound_composition'], {'unclassified_tcp':1})


if __name__ == '__main__': unittest.main()
