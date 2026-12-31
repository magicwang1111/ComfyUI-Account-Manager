"""114 gateway side of the narrow Unix resource admission protocol."""
import asyncio
from contextlib import closing
import logging
import time

from aiohttp import web

from . import employee_jobs as jobs, local_policy
from .pool_admission import SOCKET
from .security import Denied

LOG = logging.getLogger('am114.employee.limits')


class Refusal(Denied):
    def __init__(self, result):
        super().__init__(result['error'],result['status'])
        self.message = result['message']
        self.delay = result['delay']


def channel(path):
    if path.startswith('/upload/'):
        return 'upload'
    if path=='/view':
        return 'download'
    if path in ('/api/jobs','/am/api/uploads'):
        return 'history'
    if path.startswith(('/api/jobs/','/history/')):
        return 'poll'
    return 'metadata'


def check_new(path, uid, rid, digest, limit):
    with closing(jobs.connect(path)) as db:
        row = db.execute('SELECT digest FROM employee_jobs WHERE uid=? AND request_id=?',(uid,rid)).fetchone()
        if row:
            if row[0]!=digest:
                raise Denied('idempotency_conflict',409)
            return None
        jobs.check_limit(db,uid,limit)
        return [list(r) for r in db.execute('SELECT e.prompt_id,e.uid FROM canvas_pending p JOIN employee_jobs e '
                                           'ON p.prompt_id=e.prompt_id LIMIT 129')]


class Limits:
    def __init__(self, path=SOCKET):
        self.path = path
        self.lock = asyncio.Lock()

    async def call(self, action, uid, **fields):
        try:
            async with asyncio.timeout(2):
                reply = await local_policy.call(self.path,action,dict(owner=uid,**fields))
            if 'error' in reply:
                raise Refusal(reply)
            return reply
        except (web.HTTPException, TimeoutError, OSError, KeyError, ValueError, TypeError):
            raise Denied('api_resource_monitor_unavailable',503) from None

    async def admit(self, request, kind, pending=()):
        uid = request['user_id']
        context = request['security']
        result = await self.call('admit',uid,kind=kind,ip=context['ip'],pending=pending)
        lease = Lease(self,uid,result,kind,request.content_length or 0,context['ip'])
        request['resource_lease'] = lease
        return lease

    async def reserve(self,request,tracking,rid,digest,limit,commit):
        # Single 443 ingress. No SQLite writer is held across the policy request.
        # Recheck the account, idempotency and in-flight cap inside the actual writer.
        async with self.lock:
            pending = await asyncio.to_thread(check_new,tracking.path,request['user_id'],rid,digest,limit)
            if pending is not None:
                if len(pending)>128:
                    raise Denied('api_global_queue_full',429)
                await self.admit(request,'prompt',pending)
            else:
                await self.call('status',request['user_id'])
            # A disconnected caller cannot cancel an already running SQLite writer.
            writer = asyncio.create_task(asyncio.to_thread(commit))
            try:
                return await asyncio.shield(writer)
            except asyncio.CancelledError:
                await writer
                raise

    async def web_upload(self,uid,send):
        try:
            result = await self.call('web',uid)
        except Denied:
            # The direct limiter may stop program requests, never the canvas.
            LOG.warning('Web upload observation unavailable')
            return await send()
        if 'delay' in result:
            raise web.HTTPTooManyRequests(headers={'Retry-After':str(result['delay'])})
        lease = Lease(self,uid,result,'web',0,None)
        async def observe():
            while True:
                await asyncio.sleep(60)
                try:
                    await lease.renew()
                except Denied:
                    return
        task = asyncio.create_task(observe())
        try:
            return await send()
        finally:
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)
            await lease.close(200)


class Lease:
    def __init__(self, limits, uid, grant, kind, size, ip):
        self.limits, self.uid, self.grant, self.kind = limits, uid, grant, kind
        self.key, self.size = grant['key'], size
        self.start = self.tick = time.monotonic()
        self.audit = dict(ip=ip,nodes=0,prompt_id=None)

    async def renew(self):
        reply = await self.limits.call('renew',self.uid,key=self.key)
        if not reply.get('ok'):
            raise Denied('api_resource_monitor_unavailable',503)
        self.tick = time.monotonic()

    async def transfer(self, stream):
        received = 0
        async for block in stream:
            received += len(block)
            if self.kind=='download':
                self.size += len(block)
                delay = self.start+self.size/self.grant['rate']-time.monotonic()
                if delay>0:
                    await asyncio.sleep(delay)
            if time.monotonic()-self.tick>=2 or (self.kind=='upload' and received==self.size):
                await self.renew()
            yield block

    async def close(self,status):
        self.audit.update(status=status,ms=round((time.monotonic()-self.start)*1000))
        try:
            await self.limits.call('finish',self.uid,key=self.key,size=self.size,audit=self.audit)
        except Denied:
            # An acknowledgement or a paid submission must not be replayed to repair telemetry.
            LOG.warning('Resource accounting unavailable for %s',self.kind)
