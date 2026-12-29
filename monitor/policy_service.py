"""Worker-side policy and telemetry. Run only with a systemd-owned Unix socket."""
import asyncio
import json
import os
from pathlib import Path
import socket
import sqlite3
import struct

from aiohttp import web
from .connection_storage import MonitorStorage
from .upload_storage import read_uploads


class Directory:
    """A per-request projection with no account credentials or mutation methods."""
    def __init__(self, roles):
        self.rows = {uid: dict(username='', admin=admin) for uid, admin in roles.items()}

    def load_users(self):
        return self.rows

    def get_user(self, *, user_id):
        return (user_id, self.rows[user_id]) if user_id in self.rows else (None, {})

    def admin(self, uid):
        return self.rows.get(uid, {}).get('admin', False)


def application(root, config, monitor_uid):
    # Deployed as a namespace containing only the required pure Python modules.
    from am_runtime.utils.port_leases import PortLeases, DEFAULTS
    from am_runtime.utils.port_policy import PortPolicy
    from am_runtime.utils.scheduler_store import SchedulerStore
    from am_runtime.utils.direct_gate import ResourceGate, SharedSampler

    jobs = root/'jobs'
    leases = PortLeases(root/'leases.sqlite3', {k: config[k] for k in DEFAULTS if k in config})
    leases.overview()
    queue = SchedulerStore(jobs/'scheduler.sqlite3', attach_existing=True, **{
        k: config[k] for k in ('max_concurrent_jobs_per_user','admin_concurrency_limit',
        'resource_concurrency_limits','dynamic_concurrency','worker_stale_seconds') if k in config})
    storage = MonitorStorage(jobs/'resource-monitor', 0)

    def gate_snapshot():
        gate = ResourceGate(leases, queue, root)
        gate.monitor_dir = storage.root
        sampler = SharedSampler(gate)
        gate.folder = sampler.folder
        try:
            sample = json.loads(sampler.snapshot.read_bytes())
            if 0 <= gate.clock()-sample['metrics']['at'] < sample['config']['sample_ttl']:
                gate.metrics, gate.report = sample['metrics'], sample.get('report', {})
                gate.config, gate.sampler_pid = sample['config'], sample['pid']
                gate.io_blocked, gate.blocked = sample['io'], sample['blocked']
        except (KeyError, ValueError, OSError, TypeError):
            pass
        return gate

    async def handle(request):
        sock = request.transport.get_extra_info('socket')
        _, uid, _ = struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != monitor_uid:
            raise web.HTTPForbidden()
        data = await request.json()
        kind = request.match_info['kind']
        if kind == 'uploads':
            source = jobs/'upload-monitor'
            if not source.is_dir():
                raise web.HTTPServiceUnavailable()
            return web.json_response(await asyncio.to_thread(read_uploads, source, **data))
        if kind == 'connections':
            return web.json_response(dict(instances=await asyncio.to_thread(storage.current)))
        if kind == 'history':
            return web.json_response(dict(samples=await asyncio.to_thread(storage.history, **data),
                                          maintenance=await asyncio.to_thread(storage.maintenance, **data)))
        if kind != 'policy':
            raise web.HTTPNotFound()
        directory = Directory(data['roles'])
        actor, action = data['actor'], data['change']
        if not directory.admin(actor) or action.get('action') not in (
                'read','quota','release','concurrency','cleanup','direct','configure','remove_limits'):
            raise web.HTTPForbidden()
        policy = PortPolicy(leases, 0, directory, directory.admin, queue)
        policy.resource_gate = await asyncio.to_thread(gate_snapshot)
        if action['action'] == 'remove_limits':
            owner = action['user_id']
            if owner in directory.rows:
                raise web.HTTPBadRequest()
            def remove():
                queue.set_user_limit(owner, None)
                with leases.connect(True) as db:
                    for table in ('leases', 'quotas'):
                        db.execute(f'DELETE FROM {table} WHERE user_id=?',(owner,))
                    leases.event(db, actor, owner, None, 'delete_user')
            await asyncio.to_thread(remove)
            action = {'action':'read'}
        return await policy.admin_result(actor, action)

    app = web.Application(client_max_size=1024*1024)
    app.router.add_post('/{kind}', handle)
    return app


if __name__ == '__main__':
    import pwd
    if os.environ.get('LISTEN_PID') != str(os.getpid()) or os.environ.get('LISTEN_FDS') != '1':
        raise SystemExit('Expected a single socket from systemd')
    listener = socket.socket(fileno=3)
    if listener.family != socket.AF_UNIX:
        raise SystemExit('Unix socket required')
    config = json.loads(Path('/opt/am114-policy/config.json').read_text())
    web.run_app(application(Path('/var/lib/am-lab'), config, pwd.getpwnam('am114mon').pw_uid),
                sock=listener, access_log=None)
