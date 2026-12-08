"""Linux real /proc, real core WS handler, tmux limit inheritance and overhead.

Run in isolated Linux; no ComfyUI import, scheduler DB or paid provider required.
The core handler is extracted unchanged from the specified read-only server.py.
"""
import argparse
import ast
import asyncio
import json
import logging
import os
from pathlib import Path
import resource
import shlex
import socket
import subprocess
import tempfile
import time
import types
import uuid

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from tests.resource_test_support import connection, metrics, ops, ROOT


def handler_from_source(path, server):
    source=path.read_text(encoding='utf-8')
    tree=ast.parse(source)
    node=next(n for n in ast.walk(tree) if isinstance(n,ast.AsyncFunctionDef) and n.name=='websocket_handler')
    node.decorator_list=[]
    module=ast.Module(body=[node],type_ignores=[])
    scope={'self':server,'web':web,'aiohttp':aiohttp,'uuid':uuid,'json':json,'logging':logging}
    exec(compile(ast.fix_missing_locations(module),str(path),'exec'),scope)
    return scope['websocket_handler']


async def experiment(args):
    reports=[]
    with tempfile.TemporaryDirectory(prefix='am-resource-linux-') as directory:
        root=Path(directory)
        server=types.SimpleNamespace(sockets={},sockets_metadata={},client_id=None,last_node_id=None,
            prompt_queue=types.SimpleNamespace(get_current_queue_volatile=lambda:([],[])),get_queue_info=lambda:{})
        async def send(kind,data,sid): await server.sockets[sid].send_json({'type':kind,'data':data})
        server.send=send
        monitor=connection.ConnectionMonitor(server,0,root/'monitor',lambda user:True)
        @web.middleware
        async def auth(request,handler):
            request['user_id']='test';request['user']='test';return await handler(request)
        app=web.Application(middlewares=[monitor.middleware(),auth])
        app.on_response_prepare.append(monitor.prepared)
        app.router.add_get('/ws',handler_from_source(args.core,server))
        media=root/'synthetic.mp4';media.write_bytes(os.urandom(8*1024*1024))
        async def view(request):return web.FileResponse(media)
        app.router.add_get('/view',view)
        client=TestClient(TestServer(app));await client.start_server();monitor.port=client.server.port
        def sample(label):
            row=metrics.sample_process(os.getpid(),monitor.port)
            report={'experiment':label,'at':time.time(),'fd_total':row['fd_total'],
                    'rss_bytes':row['rss_bytes'],
                    'tcp_directions':row['tcp_directions'],'fd_categories':row['fd_categories'],
                    'counts':monitor.state()['counts']}
            reports.append(report);print(json.dumps(report),flush=True)
        try:
            sample('baseline')
            a=await client.ws_connect('/ws?clientId=collision');await a.receive_json()
            b=await client.ws_connect('/ws?clientId=collision');await b.receive_json()
            sample('actual_core_duplicate_client_id')
            assert monitor.state()['counts']['ws_tracked']==2 and len(server.sockets)==1
            await a.close();await asyncio.sleep(.02)
            sample('actual_core_old_closed_new_alive')
            assert monitor.state()['counts']['ws_tracked']==1 and len(server.sockets)==0
            await b.close()
            for enabled in (False,True):
                monitor.enabled=enabled
                started=time.perf_counter();cpu=time.process_time()
                for _ in range(args.cycles):
                    ws=await client.ws_connect('/ws');await ws.receive_json();await ws.close()
                await asyncio.sleep(.05)
                reports.append({'experiment':'churn','enabled':enabled,'cycles':args.cycles,
                    'elapsed_seconds':time.perf_counter()-started,'cpu_seconds':time.process_time()-cpu,
                    'active_records':len(monitor.active),'responses':len(monitor.responses)})
                sample('churn_enabled_'+str(enabled))
            for _ in range(30):
                response=await client.get('/view?filename=synthetic.mp4',headers={'Range':'bytes=0-1048575'})
                await response.content.read(4096);response.close()
            await asyncio.sleep(.2);sample('aborted_range_requests')
            for delay in (30,120,300):
                await asyncio.sleep((delay-(0 if delay==30 else 30 if delay==120 else 120))*args.cooldown_scale)
                sample('closed_after_'+str(delay)+'s'+('' if args.cooldown_scale==1 else '_accelerated'))
            assert not monitor.active and not monitor.responses
            if args.soak_hours:
                end = time.monotonic() + args.soak_hours * 3600
                held = []
                round_number = 0
                while time.monotonic() < end:
                    target = (1, 5, 10, 20)[round_number % 4]
                    for ws in held: await ws.close()
                    held = []
                    for _ in range(target):
                        ws = await client.ws_connect('/ws')
                        await ws.receive_json()
                        held.append(ws)
                    sample('soak_connections_' + str(target))
                    # Checkpoints survive interruption of a multi-day run.
                    args.out.parent.mkdir(parents=True, exist_ok=True)
                    args.out.write_text(json.dumps(reports, ensure_ascii=False, indent=2), encoding='utf-8')
                    await asyncio.sleep(min(60, max(0, end - time.monotonic())))
                    round_number += 1
                for ws in held: await ws.close()
                await asyncio.sleep(1)
                sample('soak_closed')
        finally:await client.close()
        # Dedicated tmux socket: old server inherits 1024, the final Python gets 8192.
        sock='am-resource-test-'+uuid.uuid4().hex
        old=root/'old.json';new=root/'new.json'
        def command(output,wrapped=False):
            code='import os,resource,time,json;from pathlib import Path;Path('+repr(str(output))+').write_text(json.dumps({"pid":os.getpid(),"limits":resource.getrlimit(resource.RLIMIT_NOFILE)}));time.sleep(5)'
            cmd=[str(Path(os.sys.executable)), '-c',code]
            if wrapped:cmd=['bash',str(ROOT/'tools/launch_with_limits.sh'),'8192']+cmd
            return shlex.join(cmd)
        def lower():resource.setrlimit(resource.RLIMIT_NOFILE,(1024,resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
        try:
            subprocess.run(['tmux','-L',sock,'new-session','-d','-s','old',command(old)],check=True,preexec_fn=lower)
            subprocess.run(['tmux','-L',sock,'new-session','-d','-s','new',command(new,True)],check=True)
            for _ in range(30):
                if old.exists() and new.exists():break
                await asyncio.sleep(.1)
            before=json.loads(old.read_text());after=json.loads(new.read_text())
            proc_limits=Path('/proc',str(after['pid']),'limits').read_text()
            assert before['limits'][0]==1024 and after['limits'][0]==8192
            assert before['limits'][1]==after['limits'][1]
            reports.append({'experiment':'tmux_nofile','old':before,'new':after,
                            'proc_limits':next(l for l in proc_limits.splitlines() if l.startswith('Max open files'))})
        finally:subprocess.run(['tmux','-L',sock,'kill-server'],check=False)
        lock=root/'operations.lock'
        with ops.rolling.operation_lock(lock):
            with __import__('unittest').TestCase().assertRaises(SystemExit):
                with ops.rolling.operation_lock(lock):pass
        reports.append({'experiment':'shared_lock','result':'second_operation_refused'})
    args.out.parent.mkdir(parents=True,exist_ok=True)
    args.out.write_text(json.dumps(reports,ensure_ascii=False,indent=2),encoding='utf-8')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--core',type=Path,required=True)
    parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--cycles',type=int,default=1000)
    parser.add_argument('--cooldown-scale',type=float,default=1)
    parser.add_argument('--soak-hours',type=float,default=0,help='Optional isolated 24/72 hour connection-count cycling')
    asyncio.run(experiment(parser.parse_args()))


if __name__=='__main__':main()
