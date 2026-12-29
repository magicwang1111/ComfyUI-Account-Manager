"""Per-workspace ComfyUI WebSocket routing behind the authenticated Unix guard."""
import re
from contextvars import ContextVar

from aiohttp import WSMsgType, web

if __package__:
    from . import canvas_workspace as workspace
else:
    import canvas_workspace as workspace


class _PreviewTarget(str):
    """Legacy previews have no prompt ID. Tag their target on the execution thread."""


def install(server):
    from comfy_api import feature_flags
    send = server.send
    send_json = server.send_json
    send_bytes = server.send_bytes
    send_sync = server.send_sync
    delivery = ContextVar('am_ws_delivery', default=None)

    async def status(sid, initial=False):
        with workspace.context(sid[:32]):
            data = {'status': server.get_queue_info()}
        if initial:
            data['sid'] = sid[33:]
        await send_json('status', data, sid)

    @web.middleware
    async def socket(request, handler):
        if request.path not in ('/ws', '/api/ws'):
            return await handler(request)
        sid = request.query.get('clientId', '')
        if (not sid.startswith(workspace.current() + '_') or
                not re.fullmatch('[a-zA-Z0-9_-]{1,128}', sid[33:])):
            raise web.HTTPForbidden()
        ws = web.WebSocketResponse(max_msg_size=16384)
        await ws.prepare(request)
        old = server.sockets.get(sid)
        server.sockets[sid] = ws
        metadata = {'feature_flags': {}}
        server.sockets_metadata[sid] = metadata
        try:
            await status(sid, initial=True)
            if old is not None:
                await old.close()
            if server.client_id == sid and server.last_node_id is not None:
                await dispatch('executing', {'node': server.last_node_id, 'prompt_id': server.last_prompt_id}, sid)
            async for msg in ws:
                if msg.type == WSMsgType.TEXT and server.sockets.get(sid) is ws:
                    try:
                        flags = msg.json()
                    except ValueError:
                        continue
                    if (isinstance(flags, dict) and flags.get('type') == 'feature_flags'
                            and isinstance(flags.get('data'), dict)):
                        metadata['feature_flags'] = flags['data']
                        await send_json('feature_flags', feature_flags.get_server_features(), sid)
        finally:
            if server.sockets.get(sid) is ws:
                server.sockets.pop(sid)
                server.sockets_metadata.pop(sid, None)
        return ws

    def publish(event, data, sid=None):
        if event == 'status':
            return send_sync(event, {}, sid)
        if not isinstance(sid, str):
            return
        sender = workspace.active()
        if sender is not None and not sid.startswith(sender + '_'):
            return
        if isinstance(event, int) and sender is not None:
            sid = _PreviewTarget(sid)
        send_sync(event, data, sid)

    async def dispatch(event, data, sid=None):
        if event == 'status':
            for target in list(server.sockets) if sid is None else [sid]:
                if target in server.sockets:
                    await status(target)
            return
        if not isinstance(sid, str) or sid not in server.sockets:
            return
        metadata = data[1] if isinstance(data, tuple) and len(data) == 2 else data
        if isinstance(metadata, dict):
            if workspace.owner(metadata.get('prompt_id')) != sid[:32]:
                return
        elif type(sid) is not _PreviewTarget:
            return
        marker = delivery.set(sid)
        try:
            await send(event, data, sid)
        finally:
            delivery.reset(marker)

    async def guarded_bytes(event, data, sid=None):
        if sid is not None and sid == delivery.get():
            await send_bytes(event, data, sid)

    async def guarded_json(event, data, sid=None):
        if sid is not None and sid == delivery.get():
            await send_json(event, data, sid)

    server.send = dispatch
    server.send_bytes = guarded_bytes
    server.send_json = guarded_json
    server.send_sync = publish
    server.app.middlewares.insert(0, socket)
