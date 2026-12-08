"""Compare no monitoring, phase 1 and phase 2 in separate isolated server processes."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time

from aiohttp import ClientSession, TCPConnector


async def run(args):
    rows=[]
    output=Path(args.output);output.parent.mkdir(parents=True,exist_ok=True)
    for mode in ('off','phase1','phase2','phase2','phase1','off'):
        with tempfile.TemporaryDirectory(prefix='am-http-bench-') as root:
            env=os.environ.copy();env['AM_HTTP_MONITOR_ENABLED']='1' if mode=='phase2' else '0'
            process=await asyncio.create_subprocess_exec(sys.executable,'-m','tests.http_isolated_experiments',
                '--worker','--directory',root,'--enabled','0' if mode=='off' else '1',
                env=env,stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,limit=16*1024*1024)
            info=json.loads(await process.stdout.readline())
            async def state():
                process.stdin.write(b'state\n');await process.stdin.drain()
                return json.loads(await process.stdout.readline())
            try:
                async with ClientSession(connector=TCPConnector(limit=6)) as client:
                    async def request():
                        async with client.get(f'http://127.0.0.1:{info["port"]}/assets/bench.js') as response:await response.read()
                    await asyncio.gather(*(request() for _ in range(100)))
                    baseline=await state();start=time.perf_counter()
                    await asyncio.gather(*(request() for _ in range(3000)))
                    burst=time.perf_counter()-start
                    latencies=[]
                    for _ in range(500):
                        start=time.perf_counter();await request();latencies.append(time.perf_counter()-start)
                    # Includes at least one full detailed sample and minute persistence.
                    await asyncio.sleep(31)
                    final=await state()
                    row={'mode':mode,'burst_requests':3000,'burst_seconds':burst,
                        'serial_p50_seconds':statistics.median(latencies),'serial_p95_seconds':sorted(latencies)[474],
                        'server_cpu_seconds':final['cpu']-baseline['cpu'],
                        'rss_baseline':baseline['resource']['rss_bytes'],'rss_final':final['resource']['rss_bytes'],
                        'fd_baseline':baseline['resource']['fd_total'],'fd_final':final['resource']['fd_total'],
                        'monitor_errors':final['monitor_errors']}
                    rows.append(row);output.write_text(json.dumps(rows,indent=2),encoding='utf-8');print(json.dumps(row),flush=True)
            finally:
                process.stdin.write(b'stop\n');await process.stdin.drain();await asyncio.wait_for(process.wait(),30)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',default='outputs/http-monitor-benchmark.json')
    asyncio.run(run(parser.parse_args()))
