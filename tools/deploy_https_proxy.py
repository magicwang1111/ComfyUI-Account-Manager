"""Render a dedicated nginx configuration. Never start, stop or reload services."""
import argparse
import hashlib
import os
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from monitor.ingress import load

SITE = Path('/etc/comfy-https/ingress.conf')
CLEAR = ('Forwarded X-Forwarded-Host X-Forwarded-Port X-Forwarded-Server X-Forwarded-Ssl '
         'X-Account-Manager-Signature X-Account-Manager-Timestamp X-AM-Gateway X-AM-Audience X-AM-Peer X-AM-Peer-Time X-AM-Peer-Proof X-AM-Client-Cert '
         'X-AM-Client-Verify X-SSL-Client-Cert X-SSL-Client-Verify').split()
HEADER = '''pid /run/comfy-ingress.pid;
error_log /dev/null;
events { worker_connections 4096; }
http {
log_format limited '$request_id $server_port $status $request_time';
access_log /var/log/nginx/comfy-ingress.log limited;
map $http_upgrade $am_connection { default upgrade; '' close; }
map "$http_upgrade:$http_origin" $am_bad_upgrade { default 1; ~^: 0; ~*^websocket:https:// 0; }
'''


def render(cfg):
    template = (ROOT/'deploy/220/server.conf.in').read_text()
    out = HEADER
    for port, public in sorted(cfg.ports.items()):
        authority = f'{cfg.host}:{public}'
        rules = cfg.networks['management' if port == '8191' else 'staff']
        block = template
        for key, value in dict(authority=authority, host=cfg.host, port=port,
                               escaped=authority.replace('.', '[.]'), size=cfg.upload + 2,
                               allow='\n    '.join(f'allow {net};' for net in rules),
                               clear='\n        '.join(f'proxy_set_header {h} "";' for h in CLEAR)).items():
            block = block.replace('@'+key+'@', str(value))
        out += block
    return out + '}\n'


def check_files(*paths):
    for p in paths:
        if (not p.is_absolute() or p.resolve() != p or not p.is_file() or p.stat().st_uid != 0
                or p.stat().st_mode & (0o077 if p.suffix == '.key' else 0o022)
                or p.parent.stat().st_mode & 0o022 or p.parent.stat().st_uid != 0):
            raise ValueError(f'unsafe file: {p}')


def validate_tls(folder, host, cert=None):
    cert = cert or folder/'server.crt'
    key, ca = folder/'server.key', folder/'ca.crt'
    check_files(cert, key, ca)
    if (folder/'ca.key').exists():
        raise ValueError('keep CA signing material outside the service environment')
    pem = ca.read_text(encoding='ascii').strip()
    if pem.count('-----BEGIN CERTIFICATE-----') != 1:
        raise ValueError('expected one test root')
    fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
    if fingerprint == '36386b035a8bdddd6443d0026229ad71d8edd7f550e80dccb0d47df2dcf449f7':
        raise ValueError('retired root')
    ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert, key)
    subprocess.run(['openssl', 'verify', '-purpose', 'sslserver', '-CAfile', ca,
                    '-verify_ip', host, cert], check=True)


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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', nargs='?', default='plan', choices=('plan','render','validate','apply','status','rollback'))
    parser.add_argument('--config', type=Path, default=SITE.with_name('ingress.json'))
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
            from tools.https_220 import probe
            validate_tls(SITE.parent,cfg.host)
            for port in [*cfg.ports.values(), cfg.admin, cfg.gateway]:
                print(port, probe(cfg.host,port))
    else:
        os.umask(0o077)
        check_files(args.config)
        validate_tls(SITE.parent, cfg.host)
        install(text, args.action)


if __name__ == '__main__':
    main()
