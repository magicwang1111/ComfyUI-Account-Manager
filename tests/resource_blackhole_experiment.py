"""Silent packet loss in a PRIVATE Linux network namespace, never host firewall.

Requires root inside an isolated Linux test environment. Namespace has only lo;
all firewall rules disappear with it. Uses the unchanged production WS handler.
"""
import argparse
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import uuid

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from tests.resource_test_support import connection, metrics
from tests.resource_linux_experiments import handler_from_source


async def inner(args):
    reports=[]
    with tempfile.TemporaryDirectory(prefix='am-blackhole-') as directory:
        server=types.SimpleNamespace(sockets={},sockets_metadata={},client_id=None,last_node_id=None,
            get_queue_info=lambda:{},prompt_queue=types.SimpleNamespace(get_current_queue_volatile=lambda:([],[])))
        async def send(kind,data,sid):await server.sockets[sid].send_json({'type':kind,'data':data})
        server.send=send
        monitor=connection.ConnectionMonitor(server,0,Path(directory),lambda user:True)
        app=web.Application(middlewares=[monitor.middleware()]);app.on_response_prepare.append(monitor.prepared)
        app.router.add_get('/ws',handler_from_source(args.core,server))
        client=TestClient(TestServer(app));await client.start_server();monitor.port=client.server.port
        def sample(label):
            resource=metrics.sample_process(os.getpid(),monitor.port)
            row={'experiment':label,'counts':monitor.state()['counts'],'fd_total':resource['fd_total'],
                 'inbound_tcp':resource['tcp_directions']['inbound']}
            reports.append(row);print(json.dumps(row),flush=True)
            args.out.write_text(json.dumps(reports,indent=2),encoding='utf-8')
        rules=[]
        def firewall(action):
            for rule in rules:subprocess.run(['iptables',action,'OUTPUT',*rule,'-j','DROP'],check=True)
        try:
            sample('silent_loss_baseline')
            old=await client.ws_connect('/ws?clientId=silent-loss');await old.receive_json()
            old_server=server.sockets['silent-loss']
            peer_port=old._response.connection.transport.get_extra_info('sockname')[1]
            rules=[['-p','tcp','--sport',str(peer_port),'--dport',str(monitor.port)],
                   ['-p','tcp','--sport',str(monitor.port),'--dport',str(peer_port)]]
            firewall('-A')
            old._response.connection.transport.abort()
            await asyncio.sleep(.05)
            new=await client.ws_connect('/ws?clientId=silent-loss');await new.receive_json()
            sample('silent_loss_reconnected')
            previous=0
            for seconds in (30,120,300):
                await asyncio.sleep(seconds-previous);sample('silent_loss_'+str(seconds)+'s');previous=seconds
            assert monitor.state()['counts']['ws_tracked']==2 and len(server.sockets)==1
            firewall('-D');rules=[]
            try:await old_server.ping()
            except ConnectionError:pass
            await asyncio.sleep(1)
            sample('network_restored_server_ping')
            await new.close();await old.close();await asyncio.sleep(.05)
            sample('silent_loss_test_closed')
        finally:
            if rules:firewall('-D')
            await client.close()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--core',type=Path,required=True)
    parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--inner',action='store_true')
    args=parser.parse_args();args.core=args.core.resolve();args.out=args.out.resolve()
    args.out.parent.mkdir(parents=True,exist_ok=True)
    if args.inner:
        # Prevent an accidental manual --inner from ever changing the host firewall.
        namespace=subprocess.check_output(['ip','netns','identify',str(os.getpid())],text=True).strip()
        if not namespace.startswith('am-resource-blackhole-'):raise SystemExit('Private test namespace required')
        asyncio.run(inner(args));return
    if os.geteuid()!=0:raise SystemExit('Run only in isolated Linux as root; no host firewall is modified')
    name='am-resource-blackhole-'+uuid.uuid4().hex[:12]
    subprocess.run(['ip','netns','add',name],check=True)
    try:
        subprocess.run(['ip','-n',name,'link','set','lo','up'],check=True)
        subprocess.run(['ip','netns','exec',name,sys.executable,'-m','tests.resource_blackhole_experiment',
                        '--inner','--core',str(args.core),'--out',str(args.out)],check=True)
    finally:subprocess.run(['ip','netns','delete',name],check=True)


if __name__=='__main__':main()
