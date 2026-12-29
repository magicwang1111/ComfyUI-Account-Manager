"""Isolated HTTPS listeners for employee tools and the security center."""
import argparse
import asyncio
from pathlib import Path
import ssl

import aiohttp
from aiohttp import web
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from yarl import URL

from . import api
from .config import Config
from .ingress import current
from .security import Store, Denied
from .security.api_keys import scope
from .security.http import failure
from .security.relay import route
from .portal import portal, staff_routes
from .security.source import matches


# The office has routed VLANs outside RFC 1918. Do not allow the entire 172/8.
OFFICE_NETWORKS = ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '127.0.0.1',
                   '172.100.19.0/24', '172.100.60.0/24', '172.100.61.0/24', '172.100.63.0/24')


@web.middleware
async def internal_only(request, handler):
    cfg = current()
    networks = OFFICE_NETWORKS
    if cfg:
        local = request.transport.get_extra_info('sockname')
        if local[1] == cfg.gateway:
            role = 'clients'
        elif local[1] == cfg.admin:
            role = 'staff' if request.path.startswith('/apply/') else 'management'
        else:
            raise web.HTTPForbidden()
        if request.headers.getall('Host', []) != [f'{cfg.host}:{local[1]}']:
            raise web.HTTPBadRequest()
        networks = cfg.networks[role]
    if not request.secure or not request.remote or not matches(request.remote, networks):
        raise web.HTTPForbidden()
    return await handler(request)


def admin_app(config, vault):
    config.validate()
    app = web.Application(middlewares=[internal_only,portal,api.security], client_max_size=4096)
    state = api.Runtime(config,background=False)
    state.vault = vault
    app[api.STATE] = state
    app.on_startup.append(state.start)
    app.on_cleanup.append(state.close)

    async def home(request):
        return web.FileResponse(api.STATIC/('secure-login.html' if request.path=='/login' else 'security.html'))

    staff_routes(app,state)
    app.add_routes([web.get('/',home),web.get('/security',home),web.get('/login',home),
                    web.get('/static/{name}',api.static),web.post('/api/login',api.login),
                    web.post('/api/logout',api.logout),web.get('/api/session',api.session),
                    web.get('/api/security',api.center),web.post('/api/security',api.center)])
    return app


def gateway_app(store, authority):
    app = web.Application(middlewares=[internal_only])
    client = None

    async def session(app):
        nonlocal client
        async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar(),auto_decompress=False,
                timeout=aiohttp.ClientTimeout(total=None,connect=8,sock_read=180)) as client:
            yield

    async def proxy(request):
        if request.headers.getall('Host',[]) != [authority]:
            raise web.HTTPBadRequest()
        if request.raw_path == '/healthz' and request.method=='GET':
            return web.json_response({'status':'ok'})
        if not scope(request.method,request.path) or request.raw_path.partition('?')[0] != request.path:
            raise web.HTTPNotFound()
        if 'Content-Encoding' in request.headers or 'Upgrade' in request.headers:
            raise web.HTTPBadRequest()
        auth = request.headers.getall('Authorization',[])
        if len(auth)!=1:
            return failure(Denied('invalid_api_key',401))
        if request.method=='POST' and not request.content_length:
            raise web.HTTPLengthRequired()
        if request.method=='GET' and request.can_read_body:
            raise web.HTTPBadRequest()
        try:
            port,headers = await asyncio.to_thread(route,store,auth[0],request.remote,request.method,request.raw_path)
        except Denied as exc:
            return failure(exc)
        for name in ('Content-Type','Content-Length','Range','If-Range'):
            if name in request.headers:
                headers[name]=request.headers[name]
        headers['Accept-Encoding']='identity'
        url = URL(f'http://127.0.0.1:{port}'+request.raw_path, encoded=True)
        body = request.content.iter_chunked(256*1024) if request.method=='POST' else None
        try:
            async with client.request(request.method,url,headers=headers,data=body,allow_redirects=False) as upstream:
                if 300 <= upstream.status < 400:
                    raise web.HTTPBadGateway()
                out = {k:upstream.headers[k] for k in ('Content-Type','Content-Length','Content-Range','Accept-Ranges',
                       'Content-Disposition','Retry-After','X-Request-Id') if k in upstream.headers}
                out.update({'Cache-Control':'no-store','X-Content-Type-Options':'nosniff',
                            'Content-Security-Policy':"default-src 'none'; sandbox"})
                response = web.StreamResponse(status=upstream.status,headers=out)
                await response.prepare(request)
                async for chunk in upstream.content.iter_chunked(256*1024):
                    await response.write(chunk)
                await response.write_eof()
                return response
        except (aiohttp.ClientError,asyncio.TimeoutError):
            raise web.HTTPBadGateway() from None

    app.cleanup_ctx.append(session)
    app.router.add_route('*','/{path:.*}',proxy)
    return app


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('role',choices=['gateway','admin'])
    parser.add_argument('--root',type=Path,required=True)
    parser.add_argument('--host',required=True)
    parser.add_argument('--keys',type=Path,default=Path('/etc/comfy-https'))
    args = parser.parse_args()
    cfg = current()
    if args.host == '172.16.4.220' and not cfg or cfg and args.host != cfg.host:
        parser.error('220 requires matching AM_INGRESS')
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    cert, key = args.keys/'server.crt', args.keys/'server.key'
    tls.load_cert_chain(cert,key)
    users = args.root/'users_db.json'
    if args.role=='admin':
        port=cfg.admin if cfg else 8444
        config=Config(args.root/'scheduler.sqlite3', users, Path('/var/lib/comfy-security/console.sqlite3'),
                      host=args.host,port=port,tls_cert=str(cert),tls_key=str(key),session_hours=2)
        app=admin_app(config,AESGCM((args.keys/'vault.key').read_bytes()))
    else:
        port=cfg.gateway if cfg else 8443
        store=Store(users)
        store.initialize()
        app=gateway_app(store,f'{args.host}:{port}')
    web.run_app(app,host=args.host,port=port,ssl_context=tls,access_log=None,shutdown_timeout=10)


if __name__=='__main__':
    main()
