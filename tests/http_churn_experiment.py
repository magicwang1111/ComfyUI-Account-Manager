"""Bounded monitoring churn and overlapping connection batches, isolated worker only."""
import argparse
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import time


async def run(args):
    output = Path(args.output); output.parent.mkdir(parents=True, exist_ok=True)
    records = []
    with tempfile.TemporaryDirectory(prefix='am-http-churn-') as root:
        processes, held = [], []
        async def launch(timeout):
            directory = Path(root)/str(timeout); directory.mkdir()
            process = await asyncio.create_subprocess_exec(sys.executable, '-m', 'tests.http_isolated_experiments',
                '--worker','--directory',str(directory),'--timeout',str(timeout),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, limit=16*1024*1024)
            processes.append(process)
            return process, json.loads(await process.stdout.readline())
        async def state(process):
            process.stdin.write(b'state\n'); await process.stdin.drain()
            return json.loads(await process.stdout.readline())
        async def batch(port):
            sockets = []
            async def load():
                reader, writer = await asyncio.open_connection('127.0.0.1', port)
                sockets.append(writer); held.append(writer)
                writer.write(b'GET /assets/test.js HTTP/1.1\r\nHost: localhost\r\n\r\n')
                await writer.drain(); await reader.readuntil(b'\r\n\r\n'); await reader.readexactly(4096)
            await asyncio.gather(*(load() for _ in range(450)))
            return sockets
        def emit(row):
            records.append(row); output.write_text(json.dumps(records,indent=2),encoding='utf-8'); print(json.dumps(row),flush=True)
        try:
            process, info = await launch(3630)
            for index in range(10):
                sockets = await batch(info['port'])
                for writer in sockets: writer.close()
                await asyncio.gather(*(writer.wait_closed() for writer in sockets))
                await asyncio.sleep(2.1)
                snapshot = await state(process)
                assert snapshot['http']['summary']['observed_connections'] == 0
                emit({'experiment':'churn','connections_closed':(index+1)*450,
                    'fd':snapshot['resource']['fd_total'],'rss':snapshot['resource']['rss_bytes'],
                    'tracked':snapshot['http']['summary']['observed_connections'],
                    'dropped':snapshot['http']['summary']['dropped'],'monitor_errors':snapshot['monitor_errors']})
            # One worker per timeout. Same three batches separated by 40 real seconds.
            groups = [await launch(timeout) for timeout in (30,60,120)]
            groups.append((process,info))
            start = time.monotonic()
            for index in range(3):
                if index: await asyncio.sleep(max(0,start+index*40-time.monotonic()))
                await asyncio.gather(*(batch(info['port']) for _,info in groups))
                await asyncio.sleep(2.1)
                for timeout,(p,_) in zip((30,60,120,3630),groups):
                    s=await state(p)
                    emit({'experiment':'overlap','timeout':timeout,'batch':index+1,'elapsed':time.monotonic()-start,
                        'fd':s['resource']['fd_total'],'idle_http':s['http']['summary']['idle_http'],
                        'peak_fd':s['peaks']['fd_today_peak'],'errors':s['monitor_errors']})
        finally:
            for writer in held: writer.close()
            await asyncio.gather(*(writer.wait_closed() for writer in held), return_exceptions=True)
            for p in processes:
                if p.returncode is None:
                    p.stdin.write(b'stop\n'); await p.stdin.drain()
                    await asyncio.wait_for(p.wait(),30)


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',default='outputs/http-churn.json')
    asyncio.run(run(parser.parse_args()))
