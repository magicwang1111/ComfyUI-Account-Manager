"""Shared employee canvas with per-account data and queue visibility. Never proxy a browser credential."""
import asyncio
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import time
import uuid

import aiohttp
from aiohttp import web, WSMsgType
from .canvas_policy import CLASSES, DEFAULT_WORKFLOW, clean_prompt


FRONT = Path('/opt/am114-frontend')
SLOTS = Path('/var/lib/am114-slots/assignments.sqlite3')
FIXED = {
    '/api/users': dict(storage='server', migrated=True),
    '/api/settings': {'Comfy.Locale':'zh', 'Comfy.InstalledVersion':'1.62.3', 'Comfy.TutorialCompleted':True},
    '/api/default_workflow': DEFAULT_WORKFLOW,
    '/api/v2/userdata': [], '/api/global_subgraphs': {}, '/api/experiment/models': [], '/api/extensions': [],
    '/api/userdata': [], '/api/userdata/comfy.templates.json': [],
}


def assign(uid, path=SLOTS, slots=(1,)):
    # Do not ever recycle a worker after a user, even after an account deletion.
    with closing(sqlite3.connect(path, timeout=4)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS assigned(slot INTEGER PRIMARY KEY, uid TEXT UNIQUE, at REAL)')
        rows = dict(db.execute('SELECT slot,uid FROM assigned'))
        if uid in rows.values():
            return next((s for s in slots if rows.get(s) == uid), None)
        for slot in slots:
            if slot not in rows:
                db.execute('INSERT INTO assigned VALUES(?,?,?)', (slot,uid,time.time()))
                return slot


def static(path):
    if path in ('/user.css','/api/userdata/user.css'):
        return web.Response(text='', content_type='text/css')
    if path in FIXED:
        return web.json_response(FIXED[path])
    if path in ('/', '/materialdesignicons.min.css') or path.startswith(('/assets/','/fonts/')):
        file = (FRONT / (path[1:] or 'index.html')).resolve()
        if not file.is_relative_to(FRONT) or not file.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(file)


async def websocket(request, session, validate, workspace=None):
    client = request.query.get('clientId', '')
    if not re.fullmatch('[a-zA-Z0-9_-]{0,128}', client):
        raise web.HTTPBadRequest()
    if workspace:
        client = workspace + '_' + (client or uuid.uuid4().hex)
    async with session.ws_connect('http://localhost/ws', params={'clientId':client},
                                  max_msg_size=16<<20, heartbeat=25) as worker:
        browser = web.WebSocketResponse(max_msg_size=16384, heartbeat=25)
        await browser.prepare(request)

        async def read():
            async for msg in worker:
                if msg.type == WSMsgType.TEXT:
                    await browser.send_str(msg.data)
                elif msg.type == WSMsgType.BINARY:
                    await browser.send_bytes(msg.data)

        async def write():
            async for msg in browser:
                if msg.type == WSMsgType.TEXT:
                    data = json.loads(msg.data)
                    if isinstance(data, dict) and data.get('type') == 'feature_flags':
                        await worker.send_json({'type':'feature_flags', 'data':{}})

        async def recheck():
            while True:
                await asyncio.sleep(3)
                await asyncio.to_thread(validate)

        tasks = [asyncio.create_task(c()) for c in (read,write,recheck)]
        try:
            await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await browser.close()
        return browser


def problem(message, status=400):
    return web.json_response({'error':{'type':'policy','message':message,'details':''},'node_errors':{}},status=status)


def media_problem(node_id,field,missing):
    reason='找不到素材' if missing else '素材名称、格式或清单无效'
    message=f'节点 {node_id} 的 {field} 字段{reason}。请在该节点重新选择或上传素材。'
    error=dict(type='media_missing' if missing else 'media_invalid',message=message,details='',extra_info={'input_name':field})
    return web.json_response({'error':error,'node_errors':{node_id:{'errors':[error],'dependent_outputs':[]}}},status=400)


async def worker_media_problem(response,graph):
    # Workers are low trust. Never relay raw messages, filenames or unverified identifiers.
    if (response.status!=400 or response.content_type!='application/json' or
            not response.content_length or response.content_length>1024):
        return None
    try:
        data=await response.json()
        if not isinstance(data,dict) or data.get('error') not in ('media_missing','reference_budget'):
            return None
        key,field=data['node_id'],data['field']
        if not isinstance(key,str) or key not in graph or not isinstance(field,str):
            return None
        from .canvas_business import LOAD
        kind=graph[key]['class_type']
        if data['error']=='reference_budget':
            if (not re.fullmatch(r'image_[0-9]{1,2}|reference_images',field) or field not in graph[key]['inputs']
                    or not re.fullmatch(r'[0-9:]+',key)):
                return None
            message=f'节点 {key} 的参考图解码后超过传输限制（单张 256 MiB，合计 512 MiB）。请减少参考图数量或降低图片分辨率后重新运行。'
            error=dict(type='reference_budget',message=message,details='',extra_info={'input_name':field})
            return web.json_response({'error':error,'node_errors':{key:{'errors':[error],'dependent_outputs':[]}}},status=400)
        if ((kind in LOAD and field==LOAD[kind][0]) or
                (kind=='MediaInput.Files' and re.fullmatch(r'manifest\.items\[[0-9]+\]\.file',field))):
            return media_problem(key,field,True)
    except (ValueError,TypeError,KeyError,RecursionError):
        pass
    return None


def worker_session(sock, workspace=None):
    return aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(sock)),
                headers={'X-AM-Workspace':workspace} if workspace else {},
                timeout=aiohttp.ClientTimeout(total=45),cookie_jar=aiohttp.DummyCookieJar())


async def dispatch(request, sock, policy, validate, *, business=False, workspace=None):
    if workspace is not None and not (business and re.fullmatch('[0-9a-f]{32}',workspace)):
        raise web.HTTPForbidden()

    def connect():
        return worker_session(sock,workspace) if workspace else worker_session(sock)

    path = request.path
    singled = None
    if business:
        from . import canvas_business, canvas_extensions, canvas_media
        if request.path == '/am/uploads/limits' and request.method == 'GET':
            if not policy.get('web_upload'):
                raise web.HTTPForbidden()
            return web.json_response(dict(image=canvas_media.MAX_FILE, video=15<<20, pixels=4096**2))
        if canvas_media.supports(request):
            try:
                async with connect() as session:
                    return await canvas_media.forward(request, session, policy)
            except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
                raise web.HTTPServiceUnavailable() from None
        if request.method == 'GET':
            response = canvas_extensions.static(path)
            if response is not None:
                return response
            if path.startswith('/api/object_info/'):
                singled = path[len('/api/object_info/'):]
                path = '/api/object_info'
    if request.method == 'GET':
        response = static(path)
        if response is not None:
            return response
    params, options = {}, {}
    if path == '/ws' and request.method == 'GET':
        if request.headers.getall('Origin', []) != [request['security']['origin']]:
            raise web.HTTPForbidden()
    elif request.method == 'GET':
        if path == '/api/view':
            name = request.query.get('filename','')
            kind = request.query.get('type','output')
            if not policy['web_view'] or kind not in ('output','temp','input') or not re.fullmatch(r'[\w .-]{1,190}\.png',name):
                raise web.HTTPForbidden()
            params = dict(filename=name,type=kind)
        elif path in ('/api/history','/api/jobs') or re.fullmatch('/api/(history|jobs)/[a-f0-9-]{36}',path):
            if not policy['web_history']:
                raise web.HTTPForbidden()
            params = {k:v for k,v in request.query.items() if k in ('status','limit','offset','sort_order','sort_by','max_items','workflow_id')}
        elif business and path == '/api/magicwrapper/prompts':
            pass
        elif path not in ('/api/features','/api/i18n','/api/object_info','/api/system_stats','/api/queue',
                          '/api/prompt','/internal/files/input'):
            raise web.HTTPNotFound()
    elif business and request.method == 'POST' and path in ('/api/prompt', '/api/media-input/preflight') and policy['web_submit']:
        if (request.content_type != 'application/json' or not request.content_length
                or request.content_length > 4 << 20 or 'Content-Encoding' in request.headers):
            raise web.HTTPBadRequest()
        try:
            body = await request.json()
            options['json'] = canvas_business.clean_prompt(body)
            if 'employee_identity' in request and path=='/api/media-input/preflight':
                options['headers'] = {'X-AM-Static-Check':'1'}
            if workspace and options['json'].get('client_id'):
                options['json']['client_id'] = workspace + '_' + options['json']['client_id']
        except canvas_business.ProtectedInput as exc:
            return problem(f'节点 {exc.node_id} 的 {exc.field} 涉及服务端配置或文件访问，请检查该字段。')
        except (ValueError, TypeError, OverflowError, RecursionError, KeyError, LookupError):
            return problem('无法读取画布请求，请检查 JSON、客户端标识和 prompt 对象。')
    elif request.method == 'POST' and path == '/api/prompt' and policy['web_submit']:
        if request.content_type != 'application/json':
            raise web.HTTPBadRequest()
        try:
            body = await request.json()
            options['json'] = clean_prompt(body)
            if 'partial_execution_targets' in body:
                options['json']['partial_execution_targets'] = body['partial_execution_targets']
        except (ValueError, TypeError, RecursionError, KeyError, LookupError):
            return web.json_response({'error':{'type':'policy','message':'试点仅支持已批准的 CPU 图片节点，请检查工作流和图片尺寸。','details':''},'node_errors':{}},status=400)
    elif request.method == 'POST' and path == '/api/upload/image' and policy['web_upload']:
        if not request.content_length or request.content_length > (4<<20)+16384 or not request.content_type.startswith('multipart/'):
            raise web.HTTPBadRequest()
        fields = await request.post()
        image = fields.get('image')
        if not isinstance(image, web.FileField) or fields.get('type','input') != 'input':
            raise web.HTTPBadRequest()
        form = aiohttp.FormData()
        form.add_field('image', image.file.read((4<<20)+1), filename='image',content_type='application/octet-stream')
        options['data'] = form
    else:
        raise web.HTTPForbidden()
    if request.method == 'POST' and path == '/api/prompt' and 'canvas_prompt_id' in request:
        options['json']['prompt_id'] = request['canvas_prompt_id']
    try:
        async with connect() as session:
            if path == '/ws':
                return await websocket(request,session,validate,workspace)
            async with session.request(request.method, 'http://localhost'+path, params=params,
                                       allow_redirects=False, **options) as result:
                if business and path in ('/api/prompt', '/api/media-input/preflight') and result.status != 200:
                    detail=await worker_media_problem(result,options['json']['prompt'])
                    if detail is not None:
                        return detail
                    if ('employee_identity' in request and result.status==400 and result.content_type=='application/json'
                            and 0 < (result.content_length or 0) <= 1<<20):
                        from .employee_http import native_errors
                        details = native_errors(await result.json(),options['json']['prompt'])
                        return web.json_response(dict(error={'type':'workflow_validation_failed','message':'工作流校验失败'},
                                                      node_errors=details),status=400)
                    if result.status == 429:
                        return problem('任务队列已满，请稍后再提交。', 429)
                    if result.status >= 500:
                        return problem('当前服务未就绪，请检查任务状态后再试。', 503)
                    return problem('校验失败。请重新选择素材，确认节点输入和参数完整。')
                if result.status == 404 and 'employee_identity' in request:
                    raise web.HTTPNotFound()
                if result.status != 200:
                    raise web.HTTPBadRequest() if result.status < 500 else web.HTTPBadGateway()
                if path == '/api/view':
                    if result.content_type != 'image/png':
                        raise web.HTTPBadGateway()
                    return web.Response(body=await result.read(), content_type='image/png')
                data = await result.json()
                if path == '/api/object_info':
                    if singled is not None and singled not in data:
                        raise web.HTTPNotFound()
                    allowed = data if business else CLASSES
                    data = {k:v for k,v in data.items() if k in allowed and (singled is None or singled == k)}
                if path == '/api/magicwrapper/prompts':
                    data = {'items':[{'name':r['name']} for r in data.get('items',[]) if isinstance(r,dict)
                                     and isinstance(r.get('name'),str) and re.fullmatch(r'[\w .()（）-]{1,100}',r['name'])]}
                if path == '/api/system_stats':
                    data = dict(system={k:v for k,v in data['system'].items() if k in ('comfyui_version','required_frontend_version')},devices=[])
                    data['system']['argv'] = []
                return web.json_response(data)
    except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
        raise web.HTTPServiceUnavailable(text='独立工作实例暂不可用，请稍后重试。') from None
