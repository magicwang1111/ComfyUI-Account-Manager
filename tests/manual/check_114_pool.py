"""Offline acceptance only. Uses the real test ComfyUI ports and the networkless providers.

Run as am114mon inside the isolated trial, with a synthetic fixture and graph set
supplied by the acceptance runner. Never accepts a production URL or socket.
"""
import asyncio
import base64
import json
import time
import uuid
import aiohttp

HOST = 'http://localhost'


def connect(path, workspace=None):
    return aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=path),
        headers={'X-AM-Workspace': workspace} if workspace else {},
        auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar())


def light():
    return {'1':dict(class_type='EmptyImage', inputs=dict(width=64,height=64,batch_size=1,color=230)),
            '2':dict(class_type='PreviewImage', inputs=dict(images=['1',0]))}


async def run(fixtures, batch, *, pairs=1, ninth=False, timeout=180):
    assert 1 <= pairs <= 8 and len(batch)*pairs <= 8
    workspaces = [uuid.uuid4().hex for _ in range(pairs+1)]
    jobs, events, owners = {}, {}, {}
    start = time.monotonic()
    def log(*data):
        print(json.dumps([round(time.monotonic()-start,3),*data]), flush=True)

    async def query(client, method, path, **kwargs):
        async with client.request(method, HOST+path,allow_redirects=False,**kwargs) as reply:
            if reply.status != 200:
                raise RuntimeError(f'{method} {path.split("?")[0]} {reply.status}')
            return await reply.json()

    def editor(index):
        return connect('/run/am114-pool-test-1/editor.sock', workspaces[index])

    async def submit(index, label, graph):
        job = str(uuid.uuid4())
        async with editor(index) as canvas:
            answer = await query(canvas,'POST','/api/prompt', json=dict(prompt=graph,prompt_id=job))
            assert answer.get('prompt_id')==job and not answer.get('node_errors')
        async with connect('/run/am114-dispatch-test/queue.sock') as queue:
            acknowledgement = await query(queue,'POST','/enqueue',json=dict(job=job,owner=owners[index],slot=1,exempt=not ninth))
            assert acknowledgement['job']==job
        jobs[label]=(index,job)
        events[label]=[]
        log('admit',label,job)

    uploads = asyncio.Semaphore(1)

    async def group(index):
        owners[index] = 'editor:'+str(uuid.uuid4())
        payload = json.dumps(batch)
        async with uploads, editor(index) as canvas:
            for kind,name,raw in fixtures:
                body = aiohttp.FormData()
                body.add_field(kind,base64.b64decode(raw),filename=name)
                saved=await query(canvas,'POST','/api/upload/'+kind,data=body)
                assert saved['type']=='input' and not saved['subfolder']
                payload=payload.replace(name,saved['name'])
                listing=await query(canvas,'GET','/internal/files/input')
                assert saved['name'] in listing
                async with editor(-1) as foreign:
                    assert saved['name'] not in await query(foreign,'GET','/internal/files/input')
        for label,graph in json.loads(payload).items():
            await submit(index,label+str(index),graph)

    async def observe(label,index,job):
        async with editor(index) as canvas:
            status=await query(canvas,'GET','/am114/job/'+job)
            name=status['status']
            if not events[label] or events[label][-1]!=name:
                events[label].append(name)
                log('state',label,name,status.get('wait_round'),status.get('error_code'),status.get('node_id'))
            if name=='completed':
                history=await query(canvas,'GET','/api/history/'+job)
                assert job in history and history[job]['status']['completed']
                outputs=history[job]['outputs']
                async with editor((index+1)%len(workspaces)) as other:
                    assert await query(other,'GET','/api/history/'+job)=={}
                if '21' in outputs:
                    path=outputs['21']['video_url'][0]
                    assert path.startswith('/api/view?')
                    async with canvas.get(HOST+path) as response:
                        data=await response.read()
                        assert response.status==200 and data[4:8]==b'ftyp'
                    log('video',label,len(data))
                elif label=='ninth':
                    assert '2' in outputs
                else:
                    raise AssertionError('Missing video preview')
            return name

    await asyncio.gather(*(group(i) for i in range(pairs)))
    done={}
    while len(done)<len(jobs):
        assert time.monotonic()-start < timeout
        labels=[label for label in jobs if label not in done]
        current=await asyncio.gather(*(observe(label,*jobs[label]) for label in labels))
        for label,state in zip(labels,current):
            if state in ('completed','failed','cancelled'): done[label]=state
        if ninth and len(jobs)==8 and not done and current.count('waiting')==8:
            owners[-1]='editor:'+str(uuid.uuid4())
            await submit(-1,'ninth',light())
        await asyncio.sleep(.25)
    log('done',done)
    assert not ninth or list(done)[0]=='ninth'
    assert all(item=='completed' for item in done.values())
