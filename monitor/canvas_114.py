"""One persistent private editor per approved pilot user. Never proxy a browser credential."""
import asyncio
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import time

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


async def websocket(request, session, validate):
    client = request.query.get('clientId', '')
    if not re.fullmatch('[a-zA-Z0-9_-]{0,128}', client):
        raise web.HTTPBadRequest()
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


async def dispatch(request, sock, policy, validate):
    path = request.path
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
        elif path not in ('/api/features','/api/i18n','/api/object_info','/api/system_stats','/api/queue',
                          '/api/prompt','/internal/files/input'):
            raise web.HTTPNotFound()
    elif request.method == 'POST' and path == '/api/prompt' and policy['web_submit']:
        if request.content_type != 'application/json':
            raise web.HTTPBadRequest()
        try:
            options['json'] = clean_prompt(await request.json())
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
    try:
        async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(sock)),
                timeout=aiohttp.ClientTimeout(total=45),cookie_jar=aiohttp.DummyCookieJar()) as session:
            if path == '/ws':
                return await websocket(request,session,validate)
            async with session.request(request.method, 'http://localhost'+path, params=params,
                                       allow_redirects=False, **options) as result:
                if result.status != 200:
                    raise web.HTTPBadRequest() if result.status < 500 else web.HTTPBadGateway()
                if path == '/api/view':
                    if result.content_type != 'image/png':
                        raise web.HTTPBadGateway()
                    return web.Response(body=await result.read(), content_type='image/png')
                data = await result.json()
                if path == '/api/object_info':
                    data = {k:v for k,v in data.items() if k in CLASSES}
                if path == '/api/system_stats':
                    data = dict(system={k:v for k,v in data['system'].items() if k in ('comfyui_version','required_frontend_version')},devices=[])
                    data['system']['argv'] = []
                return web.json_response(data)
    except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
        raise web.HTTPServiceUnavailable(text='独立工作实例暂不可用，请稍后重试。') from None
