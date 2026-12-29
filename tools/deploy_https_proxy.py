"""Render a dedicated nginx configuration. Never start, stop or reload services."""
import argparse
from http.client import HTTPSConnection, HTTPException
import ssl
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from monitor.ingress import load
from monitor.isolated_tls import check_files, validate_tls

SITE = Path('/etc/comfy-https/ingress.conf')
CLEAR = ('Forwarded X-Forwarded-Host X-Forwarded-Port X-Forwarded-Server X-Forwarded-Ssl '
         'X-Account-Manager-Signature X-Account-Manager-Timestamp X-AM-Gateway X-AM-Device-ID X-AM-Audience X-AM-Peer X-AM-Peer-Time X-AM-Peer-Proof X-AM-Client-Cert '
         'X-AM-Client-Verify X-SSL-Client-Cert X-SSL-Client-Verify').split()
HEADER = '''pid /run/comfy-ingress.pid;
error_log /dev/null;
events { worker_connections 4096; }
http {
map $uri $am_route {
    default other;
    /login login;
    /logout logout;
    ~^/(api/)?ws$ socket;
    ~^/(api/)?upload/ upload;
    ~^/(api/)?view$ media;
    ~^/(api/)?prompt$ submit;
}
log_format limited '$request_id $server_port $am_route $status $request_time';
access_log /var/log/nginx/comfy-ingress.log limited;
map $http_upgrade $am_connection { default upgrade; '' close; }
map "$http_upgrade:$http_origin" $am_bad_upgrade { default 1; ~^: 0; ~*^websocket:https:// 0; }
'''


def render(cfg):
    template = (ROOT/'deploy/220/server.conf.in').read_text()
    out = HEADER
    for port, public in sorted(cfg.ports.items()):
        authority = cfg.origin(port)[8:]
        rules = cfg.networks['management' if port == '8191' else 'staff']
        block = template.replace('listen @authority@', f'listen {cfg.host}:{public}')
        if cfg.passkeys and port != '8191':
            block = block.replace('server_name @host@;', '''server_name localhost;
    ssl_client_certificate /etc/comfy-https/device-ca.crt;
    ssl_verify_client on;
    ssl_session_tickets off;
    ssl_session_cache off;''').replace('@clear@', '''@clear@
        proxy_set_header X-AM-Device-Cert $ssl_client_escaped_cert;
        include /etc/comfy-https/device-proxy.conf;''')
        for key, value in dict(authority=authority, host=cfg.host, port=port,
                               escaped=authority.replace('.', '[.]'), size=cfg.upload + 2,
                               allow='\n    '.join(f'allow {net};' for net in rules),
                               clear='\n        '.join(f'proxy_set_header {h} "";' for h in CLEAR)).items():
            block = block.replace('@'+key+'@', str(value))
        out += block
    return out + '}\n'


def install(text, action, site=SITE):
    backup = site.with_suffix('.previous')
    if site.exists():
        check_files(site)
    old = site.read_bytes() if site.exists() else None
    if action == 'rollback':
        check_files(backup)
        data = backup.read_bytes()
    else:
        data = text.encode()
    with tempfile.TemporaryDirectory(dir=site.parent) as folder:
        stage = Path(folder)/'site.conf'
        stage.write_bytes(data)
        subprocess.run(['nginx', '-t', '-c', stage], check=True)
        if action == 'validate' or data == old:
            return
        if old and action == 'apply':
            previous = Path(folder)/'previous'
            previous.write_bytes(old)
            previous.replace(backup)
        stage.replace(site)


def readiness(cfg, role, context, serial, source=None):
    """No redirects or retries. Report only predeclared paths, not response bodies."""
    results = []
    for port, path in cfg.readiness(role):
        name = 'localhost' if cfg.passkeys and role == 'staff' else cfg.host
        conn = HTTPSConnection(name,port,timeout=5,context=context,source_address=source)
        try:
            conn.connect()
            if int(conn.sock.getpeercert()['serialNumber'],16) != serial:
                status = 'certificate mismatch'
            else:
                conn.request('GET',path,headers={'Connection':'close'})
                with conn.getresponse() as response:
                    status = response.status
        except (OSError,HTTPException) as exc:
            status = type(exc).__name__
        finally:
            conn.close()
        results.append((port,path,status))
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', nargs='?', default='plan', choices=('plan','render','validate','apply','status','rollback'))
    parser.add_argument('--config', type=Path, default=SITE.with_name('ingress.json'))
    parser.add_argument('--role', choices=('staff','management','clients'), default='staff')
    parser.add_argument('--test-client-pem',type=Path,help='Isolated staff readiness only, temporary test identity')
    args = parser.parse_args()
    cfg = load(args.config)
    text = render(cfg)
    if args.action == 'render':
        print(text, end='')
    elif args.action in ('plan', 'status'):
        for port in sorted(cfg.ports):
            print(cfg.origin(port), '->', port, cfg.application(port) or 'management')
        print('sources', {k: len(v) for k,v in cfg.networks.items()})
        print('configuration', 'current' if SITE.exists() and SITE.read_text() == text else 'pending')
        if args.action == 'status':
            from tools.https_220 import inspect_leaf
            validate_tls(SITE.parent,cfg.host)
            context = ssl.create_default_context(cafile=str(SITE.parent/'ca.crt'))
            if cfg.passkeys and args.role == 'staff':
                if not args.test_client_pem or args.test_client_pem.stat().st_mode & 0o077:
                    parser.error('provide a private temporary --test-client-pem for isolated mTLS checks')
                check_files(args.test_client_pem)
                context.load_cert_chain(args.test_client_pem,password=b'')
            checks = readiness(cfg,args.role,context,inspect_leaf(SITE.parent/'server.crt').serial_number)
            for check in checks:
                print(*check)
            if any(status != 200 for _,_,status in checks):
                raise SystemExit(1)
    else:
        os.umask(0o077)
        check_files(args.config)
        validate_tls(SITE.parent, cfg.host)
        install(text, args.action)


if __name__ == '__main__':
    main()
