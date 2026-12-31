"""Private admission channel. Never expose the administrative policy socket to staff."""
import asyncio
from contextlib import suppress
import ipaddress
import os
from pathlib import Path
import re
import socket
import sqlite3
import struct
import subprocess

from aiohttp import web

SOCKET = ('/run/am114-admission-test/gate.sock' if os.getenv('AM114_ACCEPTANCE')=='1'
          else '/run/am114-admission/gate.sock')
KINDS = {'prompt', 'upload', 'download', 'history', 'poll', 'metadata'}


def check(ok):
    if not ok:
        raise ValueError('Invalid admission request')


def claim_snapshot(gate, pressure):
    with gate.store.connect() as db:
        c = gate.settings(db)
        now = gate.clock()
        # Switches govern new admissions. Never strand an already accepted order.
        stop = (gate.shared_io(db) or gate.transfer_stop(c)
                or gate.blocked or pressure(gate.metrics,c))
        active = dict(db.execute("SELECT kind,count(*) FROM direct_calls WHERE expires>? AND kind IN ('web','upload') "
                                 'GROUP BY kind', (now,)))
        # Send no account directory, credentials or configurable server paths to the dispatcher.
    return dict(at=now, ttl=min(2,c['sample_ttl']), stop=bool(stop),
                config={k:c[k] for k in ('running','workers','user_tasks','tasks','web_uploads','heavy','disk','delivery')},
                web=active.get('web',0), uploads=active.get('upload',0))


def operate(gate, errors, action, data):
    owner = data['owner']
    check(type(owner) is str and re.fullmatch(r'[a-zA-Z0-9_:.@-]{1,256}',owner))
    if action == 'web':
        result = gate.web(owner)
        return {'key':result} if isinstance(result,str) else {'delay':result}
    check(not owner.startswith('editor:') or action in ('renew','finish'))
    if action == 'status':
        with gate.store.connect() as db:
            c, user = gate.settings(db), gate.settings(db,owner)
            enabled = bool(c['enabled'] and user.get('enabled',1))
            for allowed,code in ((c['enabled'],'api_globally_disabled'),(user.get('enabled',1),'api_user_disabled'),
                                 (user.get('query',1),'api_permission_denied')):
                if not allowed:
                    status,message = errors[code]
                    return dict(error=code,status=status,message=message,delay=0)
            return dict(enabled=enabled,submit=bool(enabled and c['prompt_enabled'] and user.get('prompt',1)))
    if action == 'admit':
        kind = data['kind']
        check(kind in KINDS)
        pending = data.get('pending', [])
        check(isinstance(pending,list) and len(pending)<=128 and all(
            isinstance(p,list) and len(p)==2 and all(isinstance(s,str) and len(s)<=256 for s in p) for p in pending))
        ctx = dict(port=443, source='员工 API',peer=str(ipaddress.ip_address(data['ip'])),
                   route='POST /am/api/prompt' if kind=='prompt' else kind)
        result = gate.admit(owner,kind,ctx,pending=pending)
        if 'error' in result:
            status, message = errors[result['error']]
            return dict(result,status=status,message=message)
        c = result['config']
        return dict(key=result['key'],limits=c.get('limits') or gate.store.media_limits(),
                    probe={k:c[k] for k in ('isolate','cores','ram','read','write')},
                    pixels=c['pixels']*1000000,rate=int((1<<20)*min(c['speed']/c['user_downloads'],
                                                                     c['total_speed']/c['downloads'])),
                    submit=bool(c['prompt_enabled'] and result['permissions']['prompt']),
                    permissions=result['permissions'],
                    intervals=dict(upload=result['upload_interval'],**{k:c[k] for k in ('task_interval','history','poll','queries')}))
    key = data['key']
    check(isinstance(key,str))
    with gate.store.connect() as db:
        row = db.execute('SELECT kind FROM direct_calls WHERE owner=? AND id=?',(owner,key)).fetchone()
    check(row is not None and (not owner.startswith('editor:') or row[0]=='web'))
    if action == 'finish':
        size = data['size']
        check(type(size) is int and 0<=size<=1<<44)
        gate.finish(key,size)
        if row[0]=='prompt':
            audit = data['audit']
            pid = audit.get('prompt_id')
            check(pid is None or re.fullmatch('[a-f0-9-]{36}',pid))
            gate.audit_prompt(owner,dict(port=443,peer=str(ipaddress.ip_address(audit['ip'])),
                client='employee',prompt_id=pid,status=int(audit['status']),bytes=size,
                nodes=int(audit['nodes']),ms=int(audit['ms']),code=None))
        return {'ok':True}
    check(action=='renew' and row[0] in ('download','upload','web'))
    code = None
    if row[0]=='upload':
        code = gate.recheck(owner)
    if row[0]=='download':
        with gate.store.connect() as db:
            c, user = gate.settings(db), gate.settings(db,owner)
            code = gate.transfer_stop(c) or gate.shared_io(db)
            if not c['enabled'] or not user.get('enabled',1) or not user.get('download',1):
                code = 'api_permission_denied'
    if code:
        gate.interrupted(owner,code,{'port':443},row[0])
        status, message = errors[code]
        return dict(error=code,status=status,message=message,delay=30)
    return {'ok':bool(gate.renew(key,upload=row[0]=='upload'))}


def service(gate, gateway_uid, errors, pressure):
    async def handle(request):
        sock = request.transport.get_extra_info('socket')
        action = request.match_info['action']
        expected = os.geteuid() if action=='claim' else gateway_uid
        if (sock.family!=socket.AF_UNIX or struct.unpack('3i',sock.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))[1]!=expected
                or request.query_string or 'Content-Encoding' in request.headers):
            raise web.HTTPForbidden()
        try:
            if action=='claim':
                result = await asyncio.to_thread(claim_snapshot,gate,pressure)
            else:
                result = await asyncio.to_thread(operate,gate,errors,action,await request.json())
            return web.json_response(result)
        except (KeyError,TypeError,ValueError):
            raise web.HTTPBadRequest() from None
        except (sqlite3.Error,OSError):
            raise web.HTTPServiceUnavailable() from None
    app = web.Application(client_max_size=65536)
    app.router.add_post('/{action:claim|web|status|admit|finish|renew}',handle)
    return app


def lifecycle(gate, uid, errors, pressure, path=SOCKET):
    async def run(app):
        runner = web.AppRunner(service(gate,uid,errors,pressure),access_log=None)
        await runner.setup()
        try:
            # systemd owns the directory lifecycle. Only the service can replace this socket.
            folder = Path(path).parent
            check(folder.stat().st_uid==os.geteuid() and not folder.stat().st_mode & 0o022)
            await web.UnixSite(runner,path).start()
            os.chmod(path,0o600)
            if uid != os.geteuid():
                subprocess.run(['/usr/bin/setfacl','-m',f'u:{uid}:rw-',str(path)],check=True)
            yield
        finally:
            await runner.cleanup()
            with suppress(FileNotFoundError):
                Path(path).unlink()
    return run
