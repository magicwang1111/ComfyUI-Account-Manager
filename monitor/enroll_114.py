"""114 LAN device enrollment. Network frontend and private Unix issuer run as distinct users."""
import ipaddress
import os
import socket
import ssl
import struct
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from aiohttp import ClientSession, ClientTimeout, UnixConnector, web

HOST = '172.16.4.114'
PORT = 9445
# Employee services bind only to HOST. Device approval, mTLS and MFA remain mandatory.
SOURCES = ('0.0.0.0/0',)
SOCKET = '/run/am114-issuer.sock'


def edge(endpoint=SOCKET, sources=SOURCES):
    networks = [ipaddress.ip_network(cidr) for cidr in sources]
    app = web.Application(client_max_size=16384)
    windows = {}
    current_minute = None

    async def handle(request):
        if (not request.secure or not any(ipaddress.ip_address(request.remote) in n for n in networks)
                or request.content_type != 'application/json' or 'Origin' in request.headers
                or 'Content-Encoding' in request.headers or request.query_string):
            raise web.HTTPForbidden()
        # Use the socket peer only. Discard old counters even for very large office networks.
        nonlocal current_minute
        now = int(time.monotonic() // 60)
        if now != current_minute:
            windows.clear()
            current_minute = now
        bucket = request.remote, request.path
        if bucket not in windows and len(windows) >= 8192:
            raise web.HTTPTooManyRequests()
        count = windows.get(bucket, 0) + 1
        if count > (40 if request.path == '/request' else 300):
            raise web.HTTPTooManyRequests()
        windows[bucket] = count
        payload = await request.read()
        async with ClientSession(connector=UnixConnector(path=endpoint), timeout=ClientTimeout(total=8)) as client:
            async with client.post('http://localhost'+request.path, data=payload, allow_redirects=False,
                                   headers={'X-Device-Source': request.remote, 'Content-Type':'application/json'}) as r:
                if r.content_type != 'application/json':
                    raise web.HTTPBadGateway()
                return web.Response(body=await r.read(), content_type='application/json', status=r.status,
                                    headers={'Cache-Control':'no-store'})

    app.router.add_post('/request', handle)
    app.router.add_post('/poll', handle)
    return app


def peer(request, allowed_uid):
    sock = request.transport.get_extra_info('socket')
    if sock.family != socket.AF_UNIX:
        raise web.HTTPForbidden()
    _, uid, _ = struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != allowed_uid or len(request.headers.getall('X-Device-Source', [])) != 1:
        raise web.HTTPForbidden()
    try:
        return str(ipaddress.IPv4Address(request.headers['X-Device-Source'])), PORT
    except ValueError:
        raise web.HTTPForbidden() from None


def broker(cred):
    import pwd
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    from .device_issuer import application
    users = Path('/var/lib/am114-monitor/users_db.json')
    if not all((users.parent/'security-data'/f).is_file() for f in ('initialized','security.sqlite3')):
        raise SystemExit('Missing initialized monitor database')
    if os.environ.get('LISTEN_PID') != str(os.getpid()) or os.environ.get('LISTEN_FDS') != '1':
        raise SystemExit('Systemd listener required')
    listener = socket.socket(fileno=3)
    if listener.family != socket.AF_UNIX or listener.getsockname() != SOCKET:
        raise SystemExit('Unix listener required')
    uid = pwd.getpwnam('am114edge').pw_uid
    ca = x509.load_pem_x509_certificate((cred/'client-ca.crt').read_bytes())
    key = load_pem_private_key((cred/'client-ca.key').read_bytes(), password=None)
    if (key.public_key() != ca.public_key() or
            list(ca.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value) != [x509.ExtendedKeyUsageOID.CLIENT_AUTH]):
        raise SystemExit('Expected the dedicated client CA')
    cfg = SimpleNamespace(device_registration=True, networks={'staff':SOURCES})
    app = application(cfg, users, ca, key, local_peer=lambda req: peer(req, uid))
    web.run_app(app, sock=listener, access_log=None)


if __name__ == '__main__':
    cred = Path(os.environ['CREDENTIALS_DIRECTORY'])
    if sys.argv[1:] == ['edge']:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(cred/'server.crt', cred/'server.key')
        web.run_app(edge(), host=HOST, port=PORT, ssl_context=tls, access_log=None)
    elif sys.argv[1:] == ['issuer']:
        broker(cred)
    else:
        raise SystemExit('Specify edge or issuer')
