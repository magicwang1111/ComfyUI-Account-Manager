"""Exercise committed orders across replacement of the home, dispatcher and HTTPS gateway.

The fixture uses the same loopback-only synthetic session as employee_pool. No paid nodes.
The old gateway must only be started after all admissions have been acknowledged.
"""
import asyncio
from contextlib import closing
import importlib.util
import io
import json
import multiprocessing
import os
from pathlib import Path
import socket
import sys
import tempfile
import time

import employee_pool as fixture

PORTS = (8180,8181)


def dispatch(root, tmp, ready):
    from aiohttp import web
    sys.path.insert(0,str(root))
    from deploy import pool_dispatch as service
    assert Path(service.__file__).resolve().parents[1]==root
    spec=importlib.util.spec_from_file_location('scheduler_store',root/'utils/scheduler_store.py')
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    store=module.SchedulerStore(tmp/'scheduler.sqlite3',resource_concurrency_limits={'api':2})
    service.PORTS=PORTS
    endpoints={p:(str(tmp/str(p)/'editor.sock'),os.getuid()) for p in PORTS}
    async def run():
        app=service.application(store,endpoints,os.getuid())
        if root==fixture.ROOT:
            app.cleanup_ctx.insert(0,fixture.attach_protection(service,module,store,tmp))
        runner=web.AppRunner(app,access_log=None)
        await runner.setup()
        await web.UnixSite(runner,str(tmp/'queue.sock')).start()
        ready.set()
        await asyncio.Event().wait()
    asyncio.run(run())


async def websocket(origin, ca, pair):
    import ssl
    import aiohttp
    context=ssl.create_default_context(cafile=str(ca))
    context.load_cert_chain(pair)
    async with aiohttp.ClientSession(cookies={'trial':'web'}) as client:
        async with client.ws_connect(origin+'/ws?clientId=handover',ssl=context,origin=origin) as ws:
            message=await ws.receive_json(timeout=10)
            assert message['type']=='status' and 'sid' in message['data']


def exercise(tmp,stable):
    from aiohttp.test_utils import unused_port
    from PIL import Image
    import requests
    import pytest
    from monitor import canvas_accounts,canvas_tracking
    from monitor.store import Store
    from test_api_keys import tls_pair
    from test_employee_api import staff
    from test_pool_dispatch import scheduler
    from tools.rolling_restart_idle import drain_workers
    auth,_,otp=staff.__wrapped__(tmp,pytest.MonkeyPatch())
    _,_,pem,fp=tls_pair(tmp)
    ca=tmp/'ca.pem'
    ca.write_bytes(pem)
    (tmp/'other-ca.pem').write_bytes(pem)
    os.environ['AM114_VERIFIED_DEVICE_CERTS']=fp
    with auth.store.db(True) as db:
        db.execute("UPDATE enrollments SET cert=? WHERE id='a'",(fp,))
    index=Store(tmp/'monitor.sqlite3')
    canvas_tracking.install(index.path)
    pool=scheduler.SchedulerStore(tmp/'scheduler.sqlite3',resource_concurrency_limits={'api':2})
    workspace=canvas_accounts.account('u',path=tmp/'assign.sqlite3',slots=(2,))[1]
    (tmp/'accounts.json').write_text(json.dumps({workspace:'employee-a'}))
    graph=json.loads((fixture.ROOT/'examples/employee-preview.json').read_text())
    ctx=multiprocessing.get_context('spawn')
    pending=None
    bearer=api_job=None
    employee_stable=(stable/'monitor/employee_http.py').is_file()
    if employee_stable:
        (tmp/'protected').touch()
    for n,old in enumerate((True,False,True,False)):
        # No running jobs when replacing processes. Retain the real databases and workspace.
        children=[]
        hold=None
        port=unused_port()
        origin=f'https://127.0.0.1:{port}'
        root=stable if old else fixture.ROOT
        try:
            for p in PORTS:
                (tmp/str(p)/'editor.sock').unlink(missing_ok=True)
                proc=ctx.Process(target=start_worker,args=(tmp,p,old))
                proc.start()
                children.append(proc)
            for _ in range(300):
                assert all(proc.is_alive() for proc in children)
                if all((tmp/str(p)/'editor.sock').exists() for p in PORTS):
                    break
                time.sleep(.1)
            else:
                raise TimeoutError('worker sockets')
            (tmp/'queue.sock').unlink(missing_ok=True)
            for target,args in [(dispatch,(root,tmp)),(fixture.gateway,(tmp,port))]:
                ready=ctx.Event()
                extra=() if target==dispatch else (False,stable if old else None)
                proc=ctx.Process(target=target,args=(*args,ready,*extra))
                proc.start()
                children.append(proc)
                assert ready.wait(20) and proc.is_alive()
            asyncio.run(websocket(origin,ca,tmp/'pair.pem'))
            with requests.Session() as web, requests.Session() as api:
                for client in (web,api):
                    client.trust_env=False
                    client.cert=str(tmp/'pair.pem')
                    client.verify=str(ca)
                web.headers.update(Origin=origin,Cookie='trial=web')
                if bearer:
                    api.headers.update(Authorization=bearer)
                if old and not employee_stable:
                    refused=api.get(origin+'/am/api/me',timeout=10,allow_redirects=False)
                    assert refused.status_code==302 and refused.headers['Location']=='/login'
                    assert web.get(origin+'/am/api/me',timeout=10,allow_redirects=False).status_code==404
                elif not bearer:
                    assert web.post(origin+'/am/employee',json=dict(action='apply',otp=otp.now()),timeout=10).ok
                    activation=api.post(origin+'/am/api/activate',headers={'X-AM-Install':'1'},timeout=10)
                    bearer='Bearer '+activation.json()['credential']
                    api.headers.update(Authorization=bearer)
                    assert api.get(origin+'/am/api/me',timeout=10).ok
                elif api_job:
                    assert api.get(origin+'/am/api/requests/rollback',timeout=10).json()['prompt_id']==api_job
                if pending:
                    assert pool.get_job(pending)['status']=='queued'
                    drain_workers(tmp/'scheduler.sqlite3',PORTS,False)
                    for _ in range(150):
                        if pool.get_job(pending)['status']=='completed':
                            break
                        time.sleep(.2)
                    assert pool.get_job(pending)['status']=='completed'
                    history=web.get(origin+'/api/history/'+pending,timeout=10).json()
                    output=history[pending]['outputs']['2']['images'][0]
                    image=web.get(origin+'/api/view',params=output,timeout=10)
                    with Image.open(io.BytesIO(image.content)) as decoded:
                        decoded.load()
                        assert decoded.size==(64,48)
                    print('PASS', 'candidate -> stable' if old else 'stable -> candidate',
                          'gateway, dispatcher, home, execution, WSS, persisted order, history and PNG',flush=True)
                if n<3:
                    if employee_stable and not old:
                        # Keep workers healthy for admission. Hold the single heavy slot using
                        # a real upload lease so dispatch is deferred until replacement.
                        from test_direct_gate import gate,leases
                        g=gate.ResourceGate(leases.PortLeases(tmp/'leases.db'),pool,tmp)
                        g.employee_pool=True
                        g.metrics=dict(cpu=1,memory=32,free=300,reserved=0,load=1,busy=5,psi=1,queued=0,running=0,idle=2,at=time.time())
                        hold=g.admit('holder','upload')['key']
                    else:
                        drain_workers(tmp/'scheduler.sqlite3',PORTS,True)
                    if old and not employee_stable:
                        response=web.post(origin+'/api/prompt',json=dict(prompt=graph),timeout=10)
                    else:
                        response=api.post(origin+'/am/api/prompt',headers={'Idempotency-Key':f'order-{n}' if old else 'rollback'},json=dict(prompt=graph),timeout=10)
                    assert response.status_code==200,response.status_code
                    if hold:
                        drain_workers(tmp/'scheduler.sqlite3',PORTS,True)
                    pending=response.json()['prompt_id']
                    if not old:
                        api_job=pending
                    assert pool.get_job(pending)['status']=='queued'
                with closing(index.connect()) as db:
                    assert not db.execute('SELECT 1 FROM canvas_pending').fetchone()
        finally:
            for proc in children:
                proc.terminate()
                proc.join(5)
                if proc.is_alive():
                    proc.kill()
                    proc.join(5)
            if hold:
                g.finish(hold,0)
    with closing(pool._connect()) as db:
        expected={'api':3} if employee_stable else {'web':2,'api':1}
        assert dict(db.execute("SELECT request_source,count(*) FROM scheduler_jobs WHERE status='completed' GROUP BY request_source"))==expected
        assert db.execute('SELECT count(*) FROM scheduler_jobs').fetchone()[0]==3
    if employee_stable:
        print('PASS three employee orders, no duplicates, rollback and upgrade. paid_calls=0',flush=True)
        return
    print('PASS three orders, no duplicates, API unavailable on old gateway, request recovered on upgrade. paid_calls=0',flush=True)


def start_worker(tmp,port,old):
    sys.path.insert(0,sys.argv[1])
    from comfy.cli_args import args
    args.cpu=args.disable_assets=args.cache_none=True
    import nodes, server, execution
    fixture.OLD=set(PORTS) if old else set()
    fixture.worker(tmp/str(port),port)


if __name__=='__main__':
    assert [name for _,name in socket.if_nameindex()]==['lo'] and not os.environ.get('AM114_NATIVE_ACCOUNTS')
    with tempfile.TemporaryDirectory() as folder:
        exercise(Path(folder),Path(sys.argv[2]).resolve(strict=True))
