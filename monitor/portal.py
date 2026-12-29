"""Serve the HTTPS employee page without granting access to the admin session."""
import asyncio
import json
import re

import aiohttp
from aiohttp import web

from . import api
from .ingress import current
from .security.relay import cipher
from .security import Denied, applications, vault


STAFF_SCOPES = ['upload', 'submit', 'jobs', 'history', 'download']


def issue(state, rid, ip, port):
    """Only consume the fresh reservation returned by the OTP-verifying worker."""
    store = state.security
    with store.db(True) as db:
        row = db.execute("""SELECT * FROM api_requests WHERE id=? AND ip=? AND port=?
                            AND state='pending' AND fingerprint=''""", (rid, ip, port)).fetchone()
        if not row:
            raise Denied('request_unavailable', 409)
        uid = row['uid']
        account = api.read_accounts(state.config.users).get(uid)
        policy = db.execute('SELECT body FROM policy WHERE uid=?', (uid,)).fetchone()
        # Explicit suspension and previous grants must survive a change of browser or port.
        if not account or account['admin'] or (policy and json.loads(policy[0]).get('program') is False):
            reason = 'api_user_disabled'
        elif db.execute('SELECT 1 FROM api_keys WHERE uid=?', (uid,)).fetchone():
            reason = 'key_already_issued'
        else:
            result = applications.decide(store, db, uid, dict(action='api_approve_request', id=rid,
                                         scopes=STAFF_SCOPES), vault=state.vault)
            result['secret'] = vault.reveal(db, state.vault, uid, result['key_id'])
            store.log(db, dict(ip=ip, peer=ip, port=port), 'api_auto_issue', account['username'],
                      rid + ' ' + result['key_id'])
            return result
        db.execute("UPDATE api_requests SET state='cancelled' WHERE id=?", (rid,))
    raise Denied(reason, 409)


@web.middleware
async def portal(request, handler):
    if not request.path.startswith('/apply/'):
        return await handler(request)
    cfg = current()
    if cfg and cfg.passkeys:
        # Host-only localhost credentials must stay on the mTLS staff origin.
        raise web.HTTPNotFound()
    port = request.match_info.get('port')
    if cfg and port and not cfg.application(port):
        raise web.HTTPNotFound()
    config = request.app[api.STATE].config
    if request.host != f'{config.host}:{config.port}':
        raise web.HTTPBadRequest()
    if cfg and request.method == 'POST':
        return web.json_response({'error':'issuance_disabled'},status=403,headers={'Cache-Control':'no-store'})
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
        name = f'__Host-am_web_{port}' if current() else 'jwt_token'
        prefix = '__Host-editor-' if current() else ''
        cookies = {k:v for k,v in request.cookies.items() if k == name or re.fullmatch(prefix+'am_device_[a-f0-9]{16}',k)}
        if not cookies.get(name):
            return web.json_response({'error':'session_expired'},status=401)
        body = None
        applying = False
        if request.method == 'POST':
            data = await request.json()
            if not isinstance(data, dict):
                raise Denied('invalid_application', 400)
            if data.get('action') == 'cancel' and set(data) == {'action', 'id'}:
                body = json.dumps(data).encode()
            elif (data.get('action') == 'apply' and set(data) == {'action', 'otp'}
                  and isinstance(data['otp'], str) and re.fullmatch('[0-9]{6}', data['otp'])):
                applying = True
                body = json.dumps(dict(data, label=f'ComfyUI {port}', scopes=STAFF_SCOPES)).encode()
            else:
                raise Denied('invalid_application', 400)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as client:
                async with client.request(request.method,'http://'+origin+target,headers=headers,cookies=cookies,
                                          data=body,allow_redirects=False) as response:
                    if response.content_type!='application/json':
                        return web.json_response({'error':'session_expired'},status=401)
                    result = await response.json()
                    if current() and response.status == 200:
                        result['read_only'] = True
                    if applying and response.status == 200:
                        result = await state.work(issue, state, result['id'], request.remote, port)
                    return web.json_response(result, status=response.status)
        except (aiohttp.ClientError,asyncio.TimeoutError):
            return web.json_response({'error':'request_unavailable'},status=503)

    app.router.add_get('/apply/application.js',script)
    base = '/apply/{port:818[0-7]}'
    app.router.add_get(base,page)
    app.router.add_get(base+'/request',submit,allow_head=False)
    app.router.add_post(base+'/request',submit)
