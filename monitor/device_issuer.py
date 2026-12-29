"""Run with python -m monitor.device_issuer. Loopback lab only."""
import argparse
import asyncio
import ssl
from pathlib import Path

from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from .auth import read_accounts
from .ingress import load
from .security import Store, Denied
from .security.device_registration import request_device, collect
from .security.source import matches


def application(cfg, users, ca, key, *, local_peer=None):
    if not cfg.device_registration or not cfg.networks['staff']:
        raise ValueError('Enable isolated device registration and specify staff sources')
    store = Store(users)
    app = web.Application(client_max_size=16384)

    async def handle(request):
        if local_peer is None:
            if not request.secure:
                raise web.HTTPForbidden()
            ip, port = request.remote, request.transport.get_extra_info('sockname')[1]
        else:
            ip, port = local_peer(request)
        if (not matches(ip, cfg.networks['staff']) or 'Origin' in request.headers
                or request.content_type != 'application/json'):
            raise web.HTTPForbidden()
        ctx = dict(secure=True, ip=ip, peer=ip, port=port)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, LookupError, RecursionError):
            raise web.HTTPBadRequest() from None
        try:
            if request.path == '/request':
                accounts = await asyncio.to_thread(read_accounts, users, True)
                result = await asyncio.to_thread(request_device, store, accounts, ctx, body)
            else:
                result = await asyncio.to_thread(collect, store, ctx, body, ca, key)
        except Denied as exc:
            return web.json_response(dict(error=exc.reason), status=exc.status)
        return web.json_response(result, headers={'Cache-Control':'no-store'})

    app.router.add_post('/request', handle)
    app.router.add_post('/poll', handle)
    return app


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('ingress', 'users', 'tls', 'client_ca', 'signer'):
        parser.add_argument('--'+name, required=True, type=Path)
    args = parser.parse_args()
    cfg = load(args.ingress)
    if not (args.users.parent/'security-data'/'initialized').exists():
        parser.error('expected initialized lab security database')
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(args.tls)
    ca = x509.load_pem_x509_certificate(args.client_ca.read_bytes())
    key = load_pem_private_key(args.signer.read_bytes(), password=None)
    web.run_app(application(cfg, args.users, ca, key), host='127.0.0.1', port=9445, ssl_context=tls, access_log=None)
