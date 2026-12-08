"""Repeatable loopback-only rate, integrity, failure and performance experiments."""
import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time

import aiohttp
from aiohttp.test_utils import TestServer
import psutil

from test_port_upload import make_app, token


async def one(client, base, monitor, size, rate, enabled=True, multipart=True, pause=0):
    await asyncio.to_thread(monitor.policy.store.configure,{'upload_monitor_enabled':enabled},'test-admin')
    monitor.config['upload_monitor_enabled']=enabled
    started=time.perf_counter();sent=0;digest=hashlib.sha256();chunk=b'upload-validation-0123456789'*2400
    process=psutil.Process();cpu=process.cpu_times();rss=process.memory_info().rss
    fd=process.num_handles() if sys.platform=='win32' else process.num_fds()
    memory_peak=rss;lag_peak=0;done=False;speeds=[];paused=False
    writes=monitor.persist_rows
    async def sample():
        nonlocal memory_peak,lag_peak
        while not done:
            before=time.perf_counter();await asyncio.sleep(.1)
            lag_peak=max(lag_peak,time.perf_counter()-before-.1)
            memory_peak=max(memory_peak,process.memory_info().rss)
            for upload in monitor.active.values():
                state=upload.snapshot()
                if time.perf_counter()-started>3 and state['body_rate_5s'] is not None: speeds.append(state['body_rate_5s'])
    sampler=asyncio.create_task(sample())
    async def body():
        nonlocal sent,paused
        while sent<size:
            data=chunk[:min(len(chunk),size-sent)]
            if rate:
                await asyncio.sleep(max(0,started+(sent+len(data))/rate-time.perf_counter()))
            if pause and not paused and sent>size/2:
                paused=True;await asyncio.sleep(pause)
            digest.update(data);sent+=len(data);yield data
    if multipart:
        data=aiohttp.FormData();data.add_field('image',body(),filename='test.mp4',content_type='video/mp4')
    else: data=body()
    async with client.post(base+'/upload/image',data=data,headers={'Authorization':'Bearer '+token()}) as response:
        result=await response.json()
        assert response.status==200,(response.status,result)
        assert result['bytes']==size and result['sha256']==digest.hexdigest()
    elapsed=time.perf_counter()-started;done=True;await sampler
    cpu_end=process.cpu_times()
    upload_id=response.headers.get('X-AM-Upload-ID')
    row=next((r for r in reversed(monitor.completed) if r['upload_id']==upload_id),None) if enabled else None
    if enabled and row is None:
        saved,_=await asyncio.to_thread(monitor.store.query,time.time()-3600,time.time())
        row=next(r for r in saved if r['upload_id']==upload_id)
    actual=size/elapsed
    observed=row['file_average_bps'] if row and multipart else row['body_average_bps'] if row else None
    error=abs(observed-actual)/actual if observed else None
    metrics={'size':size,'target_bps':rate,'enabled':enabled,'multipart':multipart,'pause_seconds':pause,
        'seconds':elapsed,'sender_effective_bps':actual,'observed_average_bps':observed,'relative_error':error,
        'steady_sample_bps':sum(speeds)/len(speeds) if speeds else None,'sha256_matches':True,
        'cpu_seconds':cpu_end.user+cpu_end.system-cpu.user-cpu.system,'rss_peak_delta':memory_peak-rss,
        'fd_or_windows_handles_delta':(process.num_handles() if sys.platform=='win32' else process.num_fds())-fd,
        'loop_lag_peak_ms':lag_peak*1000,'monitor_errors':monitor.failures,
        'file_bytes':row['file_bytes'] if row else None,'curve_points':len(row['curve']) if row else None,
        'history_rows_written_during_request':monitor.persist_rows-writes}
    if enabled and rate and size/rate>=5 and not pause: assert error<.1,metrics
    print(json.dumps(metrics),flush=True)
    return metrics


async def run(args):
    with tempfile.TemporaryDirectory(prefix='am-upload-experiment-') as root:
        app,access,monitor=make_app(root,config={'port_limit_enabled':False})
        server=TestServer(app);await server.start_server()
        rows=[]
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as client:
            for size in (100_000,1_000_000):
                rows.append(await one(client,str(server.make_url('')).rstrip('/'),monitor,size,None))
            for speed in (500_000,1_000_000,5_000_000,10_000_000):
                rows.append(await one(client,str(server.make_url('')).rstrip('/'),monitor,max(10_000_000,speed*6),speed))
            for size in (100_000_000,500_000_000,1_000_000_000) if args.large else (100_000_000,):
                for enabled in (False,True):
                    rows.append(await one(client,str(server.make_url('')).rstrip('/'),monitor,size,None,enabled))
            rows.append(await one(client,str(server.make_url('')).rstrip('/'),monitor,10_000_000,None,True,False))
            rows.append(await one(client,str(server.make_url('')).rstrip('/'),monitor,10_000_000,1_000_000,True,True,6))
            monitor.task.cancel()
            try: await monitor.task
            except asyncio.CancelledError: pass
            await monitor.flush()
            db_bytes=sum(p.stat().st_size for p in Path(root).rglob('uploads-*.sqlite3*'))
        await server.close()
        args.out.parent.mkdir(parents=True,exist_ok=True)
        args.out.write_text(json.dumps({'aiohttp':aiohttp.__version__,'platform':sys.platform,'database_bytes':db_bytes,
                                      'rows':rows,'note':'单进程客户端+服务端合计CPU/RSS；Windows句柄不是Linux FD。'},indent=2,ensure_ascii=False),encoding='utf-8')


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--large',action='store_true');p.add_argument('--out',type=Path,required=True)
    asyncio.run(run(p.parse_args()))

