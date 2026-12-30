"""Run as root on 114 after rollout. No provider credentials or production DB writes."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import pwd
import socket
import subprocess
import sys
import tempfile
import time
import uuid

# The audited client runs as the service account, inside the deployed provider root.
# Redirect only the audit channel to an ephemeral socket. All HTTP is simulated.
PROBE = r'''
import asyncio, httpx, requests, os, socket, sys
import provider_audit, provider_service

class ProbeSocket(socket.socket):
    def connect(self, target):
        if target != '/api-audit.sock':
            raise AssertionError('unexpected network operation')
        return super().connect(sys.argv[2])

socket.socket = ProbeSocket
os.environ['AM114_API_AUDIT'] = sys.argv[1]
provider_audit.install(sys.argv[3])
sys.addaudithook(provider_service.network_policy)
url = 'https://probe.invalid/tasks/test?signature=private-signature'
def reply(req):
    return httpx.Response(400,json={'code':1301,'message':'private-text','request_id':'req-123'})
with httpx.Client(transport=httpx.MockTransport(reply)) as client:
    client.post(url,json={'prompt':'private-input'})
async def send():
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        await client.send(httpx.Request('POST',url))
asyncio.run(send())
class Session(requests.Session):
    def send(self,req,**kwargs):
        response = requests.Response()
        response.request, response.status_code = req, 200
        response._content = b'{"data":{"task_id":"task-123","task_status":"running"}}'
        return response
with Session() as client:
    client.get(url)
    client.get(url)
'''


def probe(key, store, writer, source, name='Audit probe'):
    pid = int(subprocess.check_output(['systemctl','show','am114-providers-'+key,'-p','MainPID','--value']))
    root = Path('/proc')/str(pid)/'root'
    assert root.samefile('/opt/am114-providers/root-'+key)
    account = pwd.getpwnam('am114-p-'+key)
    slot = pwd.getpwnam('amcanvas1').pw_uid
    job = str(uuid.uuid4())
    store.enqueue((0,job,{}, {'home':1},[],{}),'alice',443,resource_class='api',request_source='web')
    with closing(store._connect()) as db:
        db.execute("UPDATE scheduler_jobs SET status='waiting',wait_round=1,worker_port=8186,started_at=? WHERE prompt_id=?",
                   (time.time()-1,job))
    with tempfile.TemporaryDirectory(dir=root/'tmp') as folder, socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM) as channel:
        address = Path(folder)/'test.sock'
        channel.bind(str(address))
        channel.settimeout(2)
        os.chown(address, account.pw_uid, account.pw_gid)
        os.chmod(address, 0o600)
        os.chmod(folder, 0o711)
        env = {k:v for k,v in (entry.split('=',1) for entry in (root.parent/'environ').read_text().split('\0') if '=' in entry)
               if k in ('PYTHONPATH','PATH','LANG','SSL_CERT_FILE')}
        subprocess.run(['/usr/sbin/chroot',f'--userspec={account.pw_uid}:{account.pw_gid}',str(root),
                        '/runtime/bin/python','-B','-s','-',f'{slot},{job},4','/tmp/'+address.parent.name+'/test.sock',name],
                       input=PROBE,text=True,env=env,timeout=30,check=True)
        recorder = writer.DedupingRecorder(store)
        for _ in range(4):
            packet = channel.recv(8193)
            assert b'private-' not in packet and b'probe.invalid' not in packet
            writer.ingest(recorder,{slot:8180},key,json.loads(packet))
    rows = source.provider_audit(job,'alice')
    assert all(row['node_type']==name and row['provider']==key for row in rows)
    assert len(rows)==3 and rows[0]['repeats']==1 and rows[0]['task_id']=='task-123'
    assert rows[-1]['code']=='1301' and rows[-1]['request_id']=='req-123'
    assert not source.provider_audit(job,'bob')
    assert key!='kling' or 'reason' in rows[-1]
    print(key, name, '4 events, 3 records, owner isolation verified',flush=True)


def main():
    sys.path[:0] = ['/opt/am114-audit','/opt/am114-policy/deps','/opt/am114-monitor']
    import provider_audit_writer as writer
    from monitor.source import Source
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--provider',choices=writer.PROVIDERS,action='append')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as work:
        path = Path(work)/'test.sqlite3'
        store = writer.SchedulerStore(str(path))
        for key in args.provider or writer.PROVIDERS:
            if key == 'llm':
                for name in ('Gemini','Gemini 4 Agent','Agent SDK','Qwen Agent'):
                    probe(key,store,writer,Source(path),'ComfyUI-LLM '+name)
            else:
                probe(key,store,writer,Source(path))


if __name__=='__main__':
    main()
