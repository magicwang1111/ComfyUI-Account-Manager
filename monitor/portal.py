"""Serve the HTTPS employee page without granting access to the admin session."""
import asyncio
import json
import re

import aiohttp
from aiohttp import web

from . import api
from .security.relay import cipher


@web.middleware
async def portal(request, handler):
    if not request.path.startswith('/apply/'):
        return await handler(request)
    config = request.app[api.STATE].config
    if request.host != f'{config.host}:{config.port}':
        raise web.HTTPBadRequest()
    if request.method=='POST' and request.headers.getall('Origin',[]) != [config.origin]:
        raise web.HTTPForbidden()
    response = await handler(request)
    response.headers.update({'Cache-Control':'no-store','X-Content-Type-Options':'nosniff',
        'Content-Security-Policy':"default-src 'none'; connect-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'",
        'Referrer-Policy':'no-referrer'})
    return response


def staff_routes(app,state):
    async def page(request):
        return web.FileResponse(api.STATIC/'apply.html')

    async def script(request):
        return web.FileResponse(api.STATIC.parents[1]/'web/js/apiApplication.js')

    async def submit(request):
        if 'Authorization' in request.headers or 'Content-Encoding' in request.headers:
            raise web.HTTPBadRequest()
        if request.method=='POST' and (request.content_type!='application/json' or not 0<(request.content_length or 0)<=2048):
            raise web.HTTPBadRequest()
        port = int(request.match_info['port'])
        target = '/am/api-request'
        origin = f'127.0.0.1:{port}'
        payload = [request.remote,port,request.method,target,None,None]
        ticket = (await state.work(cipher,state.security)).encrypt(json.dumps(payload).encode()).decode()
        headers = {'Origin':'https://'+origin,'X-AM-Gateway':ticket,'Content-Type':'application/json'}
        cookies = {k:v for k,v in request.cookies.items() if k=='jwt_token' or re.fullmatch('am_device_[a-f0-9]{16}',k)}
        if not cookies.get('jwt_token'):
            return web.json_response({'error':'session_expired'},status=401)
        body = await request.read() if request.method=='POST' else None
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as client:
                async with client.request(request.method,'http://'+origin+target,headers=headers,cookies=cookies,
                                          data=body,allow_redirects=False) as response:
                    if response.content_type!='application/json':
                        return web.json_response({'error':'session_expired'},status=401)
                    return web.json_response(await response.json(),status=response.status)
        except (aiohttp.ClientError,asyncio.TimeoutError):
            return web.json_response({'error':'request_unavailable'},status=503)

    app.router.add_get('/apply/application.js',script)
    base = '/apply/{port:818[0-7]}'
    app.router.add_get(base,page)
    app.router.add_get(base+'/request',submit,allow_head=False)
    app.router.add_post(base+'/request',submit)
