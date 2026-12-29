"""Browser API for the opt-in localhost mTLS profile."""
import asyncio
import uuid
from aiohttp import web
from . import Denied, enrollment, passkeys
from .http import login_response


def answer(payload):
    return web.json_response(payload,headers={'Cache-Control':'no-store'})


async def handle(request,store,auth,minutes):
    ctx = request['security']
    users = auth.users_db
    managed = ctx.get('registered_device')
    if request.method == 'GET' and managed:
        def status():
            with store.db() as db:
                row = enrollment.issued(db, ctx['certificate'])
                return dict(state='device', username=row['username'], asset=row['asset'])
        return answer(await asyncio.to_thread(status))
    if request.method == 'GET':
        return answer(await asyncio.to_thread(passkeys.status,store,ctx))
    if (request.headers.getall('Origin',[]) != [ctx['origin']] or request.content_type != 'application/json'
            or not request.content_length or request.content_length > 65536):
        raise Denied('invalid_request',400)
    try:
        body = await request.json()
    except (ValueError, LookupError, RecursionError):
        raise Denied('invalid_request',400) from None
    if not isinstance(body,dict):
        raise Denied('invalid_request',400)
    operation = body.get('action')
    if managed and operation not in ('device','mfa'):
        raise Denied('invalid_request',400)
    if operation == 'apply':
        rid = await asyncio.to_thread(enrollment.apply,store,users,ctx,body.get('username'),body.get('employee'))
        return answer({'id':rid})
    if operation == 'begin':
        result = await asyncio.to_thread(passkeys.begin,store,ctx,body.get('purpose'),body.get('code'))
        return web.json_response(result,status=result.pop('status',200),headers={'Cache-Control':'no-store'})
    if operation == 'complete':
        rid = await asyncio.to_thread(passkeys.complete,store,users,ctx,body.get('purpose'),
                                      body.get('ticket'),body.get('credential'))
        if body['purpose'] == 'register':
            return answer({'registered':True})
        challenge = code = ''
    elif managed and operation == 'device':
        challenge = code = ''
        rid = None
    elif operation == 'mfa':
        challenge, code = body.get('challenge'), body.get('code')
        if not isinstance(challenge,str) or not challenge or not isinstance(code,str) or len(code)>64:
            raise Denied('invalid_challenge',400)
        rid = None
    else:
        raise Denied('invalid_request',400)
    sid = uuid.uuid4().hex

    def issue():
        with store.db(True) as db:
            if managed:
                row = enrollment.issued(db, ctx['certificate'])
            else:
                row = passkeys.current(db,ctx)
                passkeys.check(store,db,ctx,row,'login')
        if rid is not None and rid != row['id']:
            raise Denied('registration_changed',409)
        from ..editor_identity import editor_record
        uid,record = editor_record(store, users, row['uid'])
        if managed and not uid and row['state'] == 'approved':
            uid = row['uid']
            record = dict(username=row['username'], passkey_only=True, token_version=row['id'])
        if not uid or record['username'] != row['username'] or not record.get('passkey_only'):
            raise Denied('account_changed')
        method = 'device' if managed else 'passkey'
        purpose = f"{method}:{row['id']}:{ctx['origin']}"
        result = store.issue(ctx,uid,record,request.cookies,request.headers.get('User-Agent',''),
                             sid,minutes*60,purpose,challenge,code,False,device_users=users if managed else None)
        return login_response(request,auth,result,uid,row['username'],sid,minutes)

    return await asyncio.to_thread(issue)
