"""Socket-activated scheduler writer. No access to provider credentials."""
from contextlib import closing
import json
import logging
import os
import re
import socket
import sys
import time
import uuid

from api_log_dedupe import DedupingRecorder
from provider_evidence import PROVIDERS, evidence
from scheduler_store import SchedulerStore


def assigned(db, prompt, port, stamp):
    # pool_dispatch.admit stores a server-generated stub. Only the home calls
    # providers. worker_port is historical while parked and can change on resume.
    job = db.execute("""SELECT status,worker_port,wait_round,ingress_port,request_source,
                       resource_class,substr(payload,1,1025) AS stub,finished_at
                       FROM scheduler_jobs WHERE prompt_id=? AND started_at<=?
                       AND (finished_at IS NULL OR finished_at>=?)""",
                     (prompt, stamp, stamp)).fetchone()
    if job is None:
        return False
    terminal = job['finished_at'] is not None
    if job['ingress_port'] == 443 and job['request_source'] == 'web':
        if (job['resource_class'] != 'api' or not job['wait_round'] or
                (not terminal and job['status'] not in ('waiting', 'queued', 'running'))):
            return False
        item = json.loads(job['stub'])
        if not (isinstance(item, list) and len(item) == 6 and item[1] == prompt
                and isinstance(item[3], dict)):
            return False
        slot = item[3].get('home')
        return type(slot) is int and 1 <= slot <= 8 and port == 8179 + slot
    # Non-pool requests retain the original execution lease check.
    return (not job['wait_round'] and job['worker_port'] == port
            and (job['status'] == 'running' or terminal))


def ingest(recorder, ports, provider, row):
    prompt = row['prompt_id']
    stamp = row['recorded_at']
    status = row['http']
    method = row['method']
    route = row['route']
    if (provider not in PROVIDERS or str(uuid.UUID(prompt,version=4)) != prompt or
            type(stamp) not in (float,int) or not abs(time.time()-stamp)<120 or
            type(row['uid']) is not int or row['uid'] not in ports or
            method not in ('GET','POST','PUT','PATCH','DELETE','HEAD','OPTIONS') or
            not re.fullmatch('[a-f0-9]{20}',route) or
            (status is not None and (type(status) is not int or not 100<=status<=599))):
        raise ValueError('bad envelope')
    detail = evidence(dict(row['detail'],provider=provider,node=row['node'],node_type=row['node_type']))
    node = detail['node']
    with closing(recorder.store._connect()) as db:
        if not assigned(db, prompt, ports[row['uid']], stamp):
            raise ValueError('unassigned job')
    error = row.get('error')
    if error not in ('ReadTimeout','ConnectTimeout','Timeout','TimeoutError','ConnectionError','ConnectError',
                     'ReadError','SSLError','RemoteProtocolError','WriteTimeout','PoolTimeout'):
        error = 'transport' if status is None else None
    if detail.get('code') or detail.get('status') in ('failed','failure','rejected'):
        error = error or 'provider'
    return recorder(prompt_id=prompt, recorded_at=stamp, client='am114.v1', method=method,
                    url=f'provider://{provider}/{node}/{route}',request_headers='{}',response_headers='{}',
                    response_status=status,response_body=json.dumps(detail,ensure_ascii=False).encode(),error=error)


def main(key):
    import pwd
    if key not in PROVIDERS or os.getenv('LISTEN_PID')!=str(os.getpid()) or os.getenv('LISTEN_FDS')!='1':
        raise RuntimeError('invalid activation')
    channel = socket.socket(fileno=3)
    if channel.getsockname()!=f'/opt/am114-providers/root-{key}/api-audit.sock':
        raise RuntimeError('invalid socket')
    ports = {pwd.getpwnam(f'amcanvas{i}').pw_uid:8179+i for i in range(1,9)}
    recorder = DedupingRecorder(SchedulerStore('/var/lib/am114-jobs/scheduler.sqlite3',attach_existing=True))
    while True:
        packet = channel.recv(8193)
        try:
            if len(packet)>8192:
                raise ValueError('oversize')
            ingest(recorder,ports,key,json.loads(packet))
        except Exception as exc:
            logging.warning('audit record rejected (%s)',type(exc).__name__)


if __name__=='__main__':
    main(sys.argv[1])
