"""Loopback-only real-time keep-alive experiment. No production or paid requests."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
import time
import weakref

import aiohttp
from aiohttp import web


async def experiment(args):
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    groups = []
    clients = []
    runners = []
    started = time.monotonic()
    def fd_count():
        try: return len(os.listdir('/proc/self/fd'))
        except OSError: return None
    baseline = fd_count()
    try:
        for setting in args.timeouts.split(','):
            group = {'setting': setting, 'transports': [], 'effective': set(), 'finished': [], 'closed': []}
            async def asset(request, group=group):
                group['transports'].append(weakref.ref(request.transport))
                group['effective'].add(request.protocol.keepalive_timeout)
                return web.Response(body=b'x' * 4096, content_type='application/javascript')
            app = web.Application()
            app.router.add_get('/assets/test.js', asset)
            runner = web.AppRunner(app, access_log=None, **({} if setting == 'default' else {'keepalive_timeout':float(setting)}))
            await runner.setup()
            site = web.TCPSite(runner, '127.0.0.1', 0, backlog=1024)
            await site.start()
            runners.append(runner)
            port = site._server.sockets[0].getsockname()[1]
            semaphore = asyncio.Semaphore(64)
            async def load(group=group, port=port, semaphore=semaphore):
                async with semaphore:
                    reader, writer = await asyncio.open_connection('127.0.0.1', port)
                    clients.append(writer)
                    writer.write(b'GET /assets/test.js HTTP/1.1\r\nHost: localhost\r\n\r\n')
                    await writer.drain()
                    header = await reader.readuntil(b'\r\n\r\n')
                    length = int(next(line.split(b':', 1)[1] for line in header.split(b'\r\n') if line.lower().startswith(b'content-length:')))
                    await reader.readexactly(length)
                    ended = time.monotonic()
                    group['finished'].append(ended)
                await reader.read()
                group['closed'].append(time.monotonic() - ended)
            group['tasks'] = [asyncio.create_task(load()) for _ in range(args.connections)]
            groups.append(group)
            while len(group['finished']) < args.connections:
                if any(t.done() and t.exception() for t in group['tasks']):
                    await asyncio.gather(*group['tasks'])
                await asyncio.sleep(.05)
        peak = fd_count()
        with output.open('w', encoding='utf-8') as handle:
            def emit(final=False):
                data = {'elapsed':round(time.monotonic()-started, 3), 'aiohttp':aiohttp.__version__,
                        'fd_baseline':baseline, 'fd_peak_combined_client_server':peak, 'fd_current':fd_count(), 'final':final,
                        'groups':[{ 'setting':g['setting'], 'effective_timeout':sorted(g['effective']),
                            'requests_completed':len(g['finished']), 'server_open':sum(r() is not None and not r().is_closing() for r in g['transports']),
                            'client_eof':len(g['closed']), 'idle_to_eof_min':min(g['closed'], default=None),
                            'idle_to_eof_max':max(g['closed'], default=None)} for g in groups]}
                handle.write(json.dumps(data)+'\n'); handle.flush()
            emit()
            next_progress = 60
            while time.monotonic()-started < args.duration:
                await asyncio.sleep(2)
                emit()
                if time.monotonic()-started >= next_progress:
                    print(json.dumps({'elapsed':int(time.monotonic()-started),'remaining':[sum(r() is not None and not r().is_closing() for r in g['transports']) for g in groups]}), flush=True)
                    next_progress += 60
            emit(True)
    finally:
        for writer in clients: writer.close()
        await asyncio.gather(*(w.wait_closed() for w in clients), return_exceptions=True)
        await asyncio.gather(*(t for g in groups for t in g['tasks']), return_exceptions=True)
        for runner in runners: await runner.cleanup()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True)
    parser.add_argument('--connections', type=int, default=450)
    parser.add_argument('--timeouts', default='default,120,60,30')
    parser.add_argument('--duration', type=float, default=3660)
    args = parser.parse_args()
    if not 1 <= args.connections <= 1000: parser.error('connections must be 1..1000')
    asyncio.run(experiment(args))
