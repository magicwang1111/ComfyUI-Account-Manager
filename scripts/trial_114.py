"""Synthetic, provider-free probes for the private trial sockets only."""
import asyncio
import io
import runpy
from pathlib import Path
import uuid

BASE = 'http://localhost'
TRIAL = Path('/run/am114-pool-test-1/editor.sock')
QUEUE = Path('/run/am114-dispatch-test/queue.sock')


def require(ok, reason):
    if not ok:
        raise ValueError('Trial probe failed: '+reason)


async def native(canvas, queue, other, workspace):
    import aiohttp
    from PIL import Image
    http = {}
    job = str(uuid.uuid4())

    async def request(method, path, label, query, **kwargs):
        async with canvas.request(method,BASE+'/api'+path,allow_redirects=False,**kwargs) as reply:
            require(reply.status==200,label)
            data = await reply.json()
            require(isinstance(data,dict),label)
            http[method+' '+label] = dict(status=reply.status,request=query,
                response=['object'] if label in ('/object_info','/history','/history/{prompt_id}') else sorted(data))
            return data

    info = await request('GET','/object_info','/object_info',['workspace'])
    require({'EmptyImage','PreviewImage'} <= info.keys(),'missing native nodes')
    state = await request('GET','/queue','/queue',['workspace'])
    require({'queue_pending','queue_running'} <= state.keys(),'queue')
    client = workspace+'_'+uuid.uuid4().hex
    async with canvas.ws_connect(BASE+'/ws',params={'clientId':client}) as ws:
        message = await asyncio.wait_for(ws.receive_json(),10)
        require(message.get('type')=='status','websocket status')
        http['GET /ws'] = dict(status=101,request=['clientId'],response=['status',sorted(message['data'])])
    image = io.BytesIO()
    Image.new('RGB',(64,64),'navy').save(image,'PNG')
    body = aiohttp.FormData()
    body.add_field('image',image.getvalue(),filename='probe.png',content_type='image/png')
    upload = await request('POST','/upload/image','/upload/image',['image'],data=body)
    require(upload['type']=='input','image upload')
    query = dict(type='input',filename=upload['name'],subfolder=upload['subfolder'])
    async with canvas.get(BASE+'/api/view',params=query,allow_redirects=False) as reply:
        require(reply.status==200,'view')
        with Image.open(io.BytesIO(await reply.read())) as decoded:
            decoded.load()
            require(decoded.size==(64,64),'image dimensions')
        http['GET /view']=dict(status=reply.status,request=sorted(query),response=['image',64,64])
    async with other.get(BASE+'/api/view',params=query,allow_redirects=False) as reply:
        require(reply.status in (403,404),'foreign workspace read')
    graph = {'1':dict(class_type='EmptyImage',inputs=dict(width=64,height=64,batch_size=1,color=230)),
             '2':dict(class_type='PreviewImage',inputs=dict(images=['1',0])),
             '3':dict(class_type='PreviewImage',inputs=dict(images=['1',0]))}
    payload = dict(prompt_id=job,prompt=graph,partial_execution_targets=['2'],front=True,number=-5,
                   extra_data=dict(extra_pnginfo=dict(workflow={})))
    result = await request('POST','/prompt','/prompt',sorted(payload),json=payload)
    require(result['prompt_id']==job and not result.get('node_errors'),'partial prompt')
    async with queue.post(BASE+'/enqueue',allow_redirects=False,
                          json=dict(job=job,owner='editor:'+str(uuid.uuid4()),slot=1,exempt=True)) as reply:
        require(reply.status==200 and (await reply.json())['job']==job,'enqueue')
    for _ in range(180):
        async with canvas.get(BASE+'/am114/job/'+job,allow_redirects=False) as reply:
            require(reply.status==200,'status')
            status = (await reply.json())['status']
        if status=='completed':
            break
        require(status not in ('failed','cancelled'),'task failed')
        await asyncio.sleep(.5)
    else:
        raise ValueError('Trial job timeout, check its status before retrying')
    history = await request('GET','/history','/history',['workspace'])
    require(job in history,'missing history')
    row = (await request('GET','/history/'+job,'/history/{prompt_id}',['prompt_id']))[job]
    require(row['status']['completed'] and set(row['outputs'])=={'2'} and row['outputs']['2']['images'],
            'partial result')
    http['GET /history/{prompt_id}']['response'] = [sorted(row),sorted(row['outputs']['2'])]
    async with other.get(BASE+'/api/history/'+job,allow_redirects=False) as reply:
        require(reply.status==200 and await reply.json()=={},'foreign history read')
    return info,http


async def collect(ref, gateway):
    # This trial has no public gateway. Require the two gateway observations separately.
    require(gateway['ref']==ref and gateway['target']=='isolated' and gateway['versions'] and
            set(gateway['http'])=={'POST /am/api/prompt','POST /upload/mask'},'gateway evidence')
    for path in (TRIAL,QUEUE):
        require(path.resolve()==path and path.is_socket(),'missing isolated socket')
    connect = runpy.run_path(str(Path(__file__).resolve().parents[1]/'tests/manual/check_114_pool.py'))['connect']
    workspace = uuid.uuid4().hex
    async with connect(str(TRIAL),workspace) as canvas, connect(str(QUEUE)) as queue, \
            connect(str(TRIAL),uuid.uuid4().hex) as other:
        nodes,http = await asyncio.wait_for(native(canvas,queue,other,workspace),120)
    return dict(ref=ref,versions=gateway['versions'],object_info=nodes,http={**gateway['http'],**http})
