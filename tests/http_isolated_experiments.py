"""Isolated Linux HTTP pressure, proxy reuse and telemetry overhead experiments.

All sockets bind/connect to loopback; fixtures contain no workflows or production accounts.
"""
import argparse
import asyncio
import gc
import json
import os
from pathlib import Path
import resource
import sys
import tempfile
import time
import types

from aiohttp import ClientSession, TCPConnector, web
from .resource_test_support import connection, metrics


async def worker(args):
    server = types.SimpleNamespace(sockets={}, prompt_queue=None)
    monitor = connection.ConnectionMonitor(server, 8280, Path(args.directory), lambda _:True, interval=30)
    @web.middleware
    async def identity(request, handler):
        # Test identity fixture only; no production authentication is replaced.
        user = request.headers.get('X-Test-User')
        if user: request['user_id'] = request['user'] = user
        return await handler(request)
    app = web.Application(middlewares=([monitor.middleware()] if args.enabled else []) + [identity] +
                          ([monitor.identity_middleware()] if args.enabled and monitor.http else []))
    async def asset(request): return web.Response(body=b'x'*4096, content_type='application/javascript')
    app.router.add_get('/assets/{name}', asset)
    if args.enabled:
        app.on_response_prepare.append(monitor.prepared)
        app.on_startup.append(monitor.start)
        app.on_cleanup.append(monitor.stop)
    runner = web.AppRunner(app, access_log=None, keepalive_timeout=args.timeout)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0, backlog=1024)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    monitor.port = port
    print(json.dumps({'port':port,'pid':os.getpid()}), flush=True)
    try:
        while True:
            command = await asyncio.to_thread(sys.stdin.readline)
            if command.strip() == 'stop' or not command: break
            if command.strip() == 'state':
                state = monitor.state() if args.enabled else {'http':None, 'peaks':None}
                sampled = await asyncio.to_thread(metrics.sample_process, os.getpid(), port)
                print(json.dumps({'http':state['http'], 'peaks':state['peaks'], 'resource':sampled,
                    'cpu':resource.getrusage(resource.RUSAGE_SELF).ru_utime+resource.getrusage(resource.RUSAGE_SELF).ru_stime,
                    'monitor_errors':monitor.failures, 'dropped':monitor.dropped}), flush=True)
            if command.strip() == 'gc': gc.collect()
    finally:
        await runner.cleanup()


async def run(args):
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    results = []
    with tempfile.TemporaryDirectory(prefix='am-http-test-') as directory:
        async def launch(enabled, timeout=3630):
            process = await asyncio.create_subprocess_exec(sys.executable, '-m', 'tests.http_isolated_experiments',
                '--worker', '--directory', directory, '--enabled', str(enabled), '--timeout', str(timeout),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=None, limit=16*1024*1024)
            info = json.loads(await process.stdout.readline())
            return process, info
        async def state(process):
            process.stdin.write(b'state\n'); await process.stdin.drain()
            return json.loads(await process.stdout.readline())
        async def stop(process):
            process.stdin.write(b'stop\n'); await process.stdin.drain()
            await asyncio.wait_for(process.wait(), 30)
        def emit(row):
            results.append(row); output.write_text(json.dumps(results, indent=2), encoding='utf-8')
            print(json.dumps(row), flush=True)

        # Keep backend connections open after each response, just as a pool/proxy can.
        process, info = await launch(1)
        writers = []
        try:
            base = await state(process)
            async def one(i):
                reader, writer = await asyncio.open_connection('127.0.0.1', info['port'])
                writer.write(f'GET /assets/resource-{i}.js HTTP/1.1\r\nHost: localhost\r\nX-Test-User: test-user\r\n\r\n'.encode())
                await writer.drain(); await reader.readuntil(b'\r\n\r\n'); await reader.readexactly(4096)
                writers.append(writer)
            await asyncio.gather(*(one(i) for i in range(450)))
            await asyncio.sleep(2.2)
            loaded = await state(process)
            assert loaded['http']['summary']['idle_http'] == 450, loaded['http']['summary']
            assert loaded['resource']['tcp_directions']['inbound'] == 450
            assert loaded['http']['routes']['javascript']['connections'] == 450
            for writer in writers: writer.close()
            await asyncio.gather(*(w.wait_closed() for w in writers))
            await asyncio.sleep(2.2)
            closed = await state(process)
            assert closed['http']['summary']['observed_connections'] == 0
            emit({'experiment':'450_independent_static', 'baseline_fd':base['resource']['fd_total'],
                'loaded_fd':loaded['resource']['fd_total'], 'after_close_fd':closed['resource']['fd_total'],
                'inbound':loaded['resource']['tcp_directions']['inbound'], 'idle_http':loaded['http']['summary']['idle_http'],
                'javascript_connections':loaded['http']['routes']['javascript']['connections'],
                'confirmed_user_connections':sum(r['identity_confidence']=='observed_single' for r in loaded['http']['connections']),
                'after_close_tracked':closed['http']['summary']['observed_connections'], 'peaks':loaded['peaks']})
        finally:
            for writer in writers: writer.close()
            await stop(process)

        # Six browser-side connections; proxy optionally opens one backend per asset and holds it.
        for reuse in (True, False):
            process, info = await launch(1)
            held = []
            backend = ClientSession(connector=TCPConnector(limit=6))
            async def proxy(request):
                if reuse:
                    async with backend.get(f'http://127.0.0.1:{info["port"]}{request.path}', headers={'X-Test-User':'proxy-user'}) as response:
                        body = await response.read()
                else:
                    reader, writer = await asyncio.open_connection('127.0.0.1', info['port'])
                    held.append(writer)
                    writer.write(f'GET {request.path} HTTP/1.1\r\nHost: localhost\r\nX-Test-User: proxy-user\r\n\r\n'.encode())
                    await writer.drain(); await reader.readuntil(b'\r\n\r\n'); body = await reader.readexactly(4096)
                return web.Response(body=body)
            app = web.Application(); app.router.add_get('/assets/{name}', proxy)
            runner = web.AppRunner(app, access_log=None); await runner.setup()
            site = web.TCPSite(runner, '127.0.0.1', 0); await site.start()
            port = site._server.sockets[0].getsockname()[1]
            try:
                async with ClientSession(connector=TCPConnector(limit=6)) as browser:
                    async def fetch(i):
                        async with browser.get(f'http://127.0.0.1:{port}/assets/{i}.js') as response: await response.read()
                    await asyncio.gather(*(fetch(i) for i in range(450)))
                    await asyncio.sleep(.1)
                    observed = await state(process)
                    count = observed['http']['summary']['observed_connections']
                    assert count <= 6 if reuse else count == 450
                    emit({'experiment':'proxy_reuse' if reuse else 'proxy_no_reuse_hold', 'frontend_connection_limit':6,
                        'requests':450,'backend_connections':count,'backend_idle':observed['http']['summary']['idle_http'],
                        'reuse_connection_ratio':observed['http']['summary']['reused_connection_ratio'],
                        'reuse_request_ratio':observed['http']['summary']['reused_request_ratio']})
            finally:
                await backend.close()
                for writer in held: writer.close()
                await asyncio.gather(*(w.wait_closed() for w in held))
                await runner.cleanup(); await stop(process)

        # Alternate modes to reduce warm-cache/order bias. Complete monitor, including sampling/storage.
        for enabled in (0, 1, 1, 0):
            process, info = await launch(enabled)
            try:
                async with ClientSession(connector=TCPConnector(limit=6)) as client:
                    async def request():
                        async with client.get(f'http://127.0.0.1:{info["port"]}/assets/benchmark.js') as response: await response.read()
                    await asyncio.gather(*(request() for _ in range(100)))
                    before = await state(process); start = time.perf_counter()
                    await asyncio.gather(*(request() for _ in range(3000)))
                    elapsed = time.perf_counter()-start
                    # Exercise sampler and persistence too; total interval includes 2 light ticks.
                    await asyncio.sleep(4.2)
                    after = await state(process)
                    emit({'experiment':'performance','monitor_enabled':bool(enabled),'requests':3000,
                        'elapsed_seconds':elapsed,'requests_per_second':3000/elapsed,
                        'server_cpu_seconds':after['cpu']-before['cpu'], 'rss_delta':after['resource']['rss_bytes']-before['resource']['rss_bytes'],
                        'fd_before':before['resource']['fd_total'],'fd_after':after['resource']['fd_total'],
                        'monitor_errors':after['monitor_errors']})
            finally: await stop(process)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--worker', action='store_true')
    parser.add_argument('--enabled', type=int, default=1)
    parser.add_argument('--timeout', type=float, default=3630)
    parser.add_argument('--directory')
    parser.add_argument('--output', default='outputs/http-isolated.json')
    args = parser.parse_args()
    asyncio.run(worker(args) if args.worker else run(args))
