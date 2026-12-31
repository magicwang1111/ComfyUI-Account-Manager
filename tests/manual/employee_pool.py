"""Run in a clean Linux network namespace with only loopback and a temporary HOME."""
import asyncio
from contextlib import closing
from functools import partial
import io
import json
import multiprocessing
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time

ROOT=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(ROOT),str(ROOT/'tests'),str(ROOT/'client')]


def worker(state,port):
    import execution,server,nodes,folder_paths
    from app.assets.manager import default_asset_manager
    from aiohttp import web
    from deploy import pool_worker,canvas_114,canvas_workspace,business_nodes,pool_home,canvas_media
    import shutil
    canvas_media.FFMPEG,canvas_media.FFPROBE=shutil.which('ffmpeg'),shutil.which('ffprobe')
    loop=asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    state.mkdir()
    for name in ('input','output','temp','user'):
        (state/name).mkdir()
        getattr(folder_paths,'set_'+name+'_directory')(str(state/name))
    manager=default_asset_manager()
    s=server.PromptServer(loop,manager)
    s.add_routes()
    business_nodes.install(nodes)
    private=s.prompt_queue
    w=pool_worker.Worker(private,state,port)
    s.prompt_queue=execution.PromptQueue(s)
    canvas_workspace.install(s,state)
    home=pool_home.Home(s,state)
    def consume():
        e=execution.PromptExecutor(s,cache_type=execution.CacheType.NONE,cache_args=dict(ram=0,lru=0,ram_inactive=0),asset_manager=manager)
        while True:
            item,idx=private.get()
            run=e.execute(item[2],item[1],{**item[3],**item[5]},item[4])
            private.task_done(idx,run.history_result,execution.PromptQueue.ExecutionStatus(
                'success' if run.success else 'error',run.success,run.status_messages),lambda p:p[:5])
    threading.Thread(target=consume,daemon=True).start()
    pool_worker.routing(s,w)
    s.app.middlewares.insert(0,business_nodes.business)
    s.app.middlewares.insert(0,canvas_114.guard(os.getuid(),state/'input',s.prompt_queue,canvas_media,canvas_workspace))
    s.app.middlewares.insert(0,pool_worker.gate(os.getuid(),home,w))
    async def run():
        await s.setup()
        runner=web.AppRunner(s.app,access_log=None)
        await runner.setup()
        await web.UnixSite(runner,str(state/'editor.sock')).start()
        await s.publish_loop()
    loop.run_until_complete(run())


def exercise(tmp,base,pem,auth,ctx,otp,pool):
    import requests
    from PIL import Image
    from monitor.security import employee
    from monitor.security.admin import write_policy
    from comfy_am import ComfyClient, APIError
    from test_canvas_media import sample_image,sample_audio,sample_video
    import shutil
    client=requests.Session()
    client.trust_env=False
    client.cert=str(tmp/'pair.pem')
    client.verify=str(pem)
    employee.portal(auth,ctx,'s','u','apply',otp.now())
    activation=client.post(base+'/am/api/activate',headers={'X-AM-Install':'1'},timeout=10)
    assert activation.status_code==200
    client.headers['Authorization']='Bearer '+activation.json()['credential']
    interrupted=True
    posts=[]
    def call(method,path,*,body=None,rid=None,upload=None,download=None):
        nonlocal interrupted
        headers={'Idempotency-Key':rid} if rid else {}
        files={'image':(upload.name,upload.read_bytes())} if upload else None
        r=client.request(method,base+path,headers=headers,files=files,json=body,timeout=30,allow_redirects=False,stream=True)
        if path=='/am/api/prompt':
            posts.append(rid)
            if interrupted and r.ok:
                interrupted=False
                r.close()
                raise TimeoutError
        if not r.ok:
            raise APIError(r.json().get('error','http_error'),status=r.status_code)
        if download:
            with download.open('xb') as f:
                for block in r.iter_content(65536):
                    f.write(block)
            return {}
        return r.json()
    c=ComfyClient(call,tmp/'sdk.sqlite3')
    assert c.me()['device_valid']
    info=c.get_nodes(['EmptyImage','PreviewImage','LoadImage','NoSuchNode'])
    assert info['missing']==['NoSuchNode'],info['missing']
    assert c.search_nodes('image')
    print('registered',len(c.list_nodes()),flush=True)
    graph=json.loads((ROOT/'examples/employee-preview.json').read_text())
    graph['1']['inputs']['width']=-1
    assert not c.validate(graph).valid
    graph['1']['inputs']['width']=64
    assert c.validate(graph).valid
    with closing(pool._connect()) as db:
        assert not db.execute('select count(*) from scheduler_jobs').fetchone()[0]
    job=c.submit(graph,'drop-response')
    assert c.recover(job.request_id).prompt_id==job.prompt_id
    job.wait(timeout=25,interval=.5)
    paths=job.download_all(tmp/'out')
    assert len(paths)==1 and Image.open(paths[0]).size==(64,48)
    assert posts==['drop-response']
    with auth.store.db(True) as db:
        write_policy(db,'',dict(pause_api_submit=True))
    assert not c.me()['submit'] and job.download_all(tmp/'again')
    try:
        c.submit(graph)
        raise AssertionError('pause')
    except APIError as exc:
        assert exc.data['error']=='api_prompt_paused'
    with auth.store.db(True) as db:
        write_policy(db,'',dict(pause_api_submit=False))
    for name,content in [('测试 原件.png',sample_image()),('片段.mp4',sample_video(shutil.which('ffmpeg'))),('声音.wav',sample_audio())]:
        f=tmp/name
        f.write_bytes(content)
        result=c.upload(f)
        assert result.name in c.uploads()
        target=tmp/('back-'+name)
        call('GET','/view?type=input&filename='+result.name,download=target)
        assert target.read_bytes()==content
        if name.endswith('png'):
            image=result.name
            assert c.upload(f).name!=image
    graph['1']=dict(class_type='LoadImage',inputs={'image':image})
    assert c.validate(graph).valid
    second=c.submit(graph).wait(timeout=25,interval=.5)
    result=second.download_all(tmp/'out2')
    assert Image.open(result[0]).size==(12,5)
    with closing(pool._connect()) as db:
        rows=db.execute('SELECT status,worker_port,request_source FROM scheduler_jobs ORDER BY sequence').fetchall()
        print('scheduler',list(map(tuple,rows)),flush=True)
        assert len(rows)==2 and {r[1] for r in rows}=={8180,8181} and all(r[2]=='api' for r in rows)
    print('PASS native CPU, shared dispatcher, raw media, disconnect, pause, download. paid_calls=0',flush=True)


async def trial(tmp,children):
    from aiohttp import web
    from aiohttp.test_utils import TestServer,unused_port
    from monitor import canvas_114,canvas_accounts,pool_gateway,canvas_tracking,staff_114
    from monitor.store import Store
    from test_api_keys import tls_pair
    from test_employee_api import staff
    from test_pool_dispatch import scheduler
    from deploy import pool_dispatch
    import pytest
    auth,ctx,otp=staff.__wrapped__(tmp,pytest.MonkeyPatch())
    tls,_,pem,fp=tls_pair(tmp)
    ca=tmp/'ca.pem'
    ca.write_bytes(pem)
    with auth.store.db(True) as db:
        db.execute('UPDATE enrollments SET cert=? WHERE id=?',(fp,'a'))
    os.environ['AM114_VERIFIED_DEVICE_CERTS']=fp
    ctx['certificate']=fp
    auth.context=lambda *args:staff_114.Staff.context(auth,*args)
    index=Store(tmp/'monitor.sqlite3')
    canvas_tracking.install(index.path)
    pool=scheduler.SchedulerStore(tmp/'scheduler.sqlite3',resource_concurrency_limits={'api':2})
    pool_dispatch.PORTS=(8180,8181)
    endpoints={p:(str(tmp/str(p)/'editor.sock'),os.getuid()) for p in pool_dispatch.PORTS}
    for _ in range(200):
        if all(Path(e[0]).exists() for e in endpoints.values()):
            break
        assert all(p.is_alive() for p in children)
        await asyncio.sleep(.2)
    runner=web.AppRunner(pool_dispatch.application(pool,endpoints,os.getuid()),access_log=None)
    await runner.setup()
    queue=str(tmp/'queue.sock')
    await web.UnixSite(runner,queue).start()
    canvas_accounts.account=partial(canvas_accounts.account,path=tmp/'assign.sqlite3')
    session=canvas_114.worker_session
    canvas_114.worker_session=lambda path,workspace:session(endpoints[8180][0],workspace)
    tracker=pool_gateway.PoolTracker(index.path,auth,post=partial(pool_gateway.enqueue,path=queue))
    port=unused_port()
    host=f'127.0.0.1:{port}'
    app=staff_114.application(auth,host,['127.0.0.1/32'],'shared',tracking=tracker)
    site=TestServer(app,port=port)
    await site.start_server(ssl=tls)
    try:
        await asyncio.to_thread(exercise,tmp,'https://'+host,ca,auth,ctx,otp,pool)
    finally:
        await site.close()
        await runner.cleanup()


if __name__=='__main__':
    assert [n for _,n in socket.if_nameindex()]==['lo'] and not os.environ.get('AM114_NATIVE_ACCOUNTS')
    sys.path.insert(0,str(Path(sys.argv[1]).resolve()))
    from comfy.cli_args import args
    args.cpu=args.disable_assets=args.cache_none=True
    import nodes,server,execution
    with tempfile.TemporaryDirectory(prefix='am-api-') as path:
        root=Path(path)
        children=[multiprocessing.get_context('fork').Process(target=worker,args=(root/str(p),p)) for p in (8180,8181)]
        try:
            for child in children:
                child.start()
            asyncio.run(trial(root,children))
        finally:
            for child in children:
                if child.pid:
                    child.terminate()
                    child.join(5)
