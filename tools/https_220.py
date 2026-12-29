"""Validate externally issued test certificates. Never sign, bootstrap or enable a service."""
import argparse
import datetime as dt
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import time

from cryptography import x509

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from monitor.ingress import load
from tools.deploy_https_proxy import SITE
from monitor.isolated_tls import check_files, validate_tls

KEYS = SITE.parent


def probe(host, port, folder=KEYS):
    context = ssl.create_default_context(cafile=str(folder/'ca.crt'))
    with socket.create_connection((host, port), timeout=5) as conn:
        with context.wrap_socket(conn, server_hostname=host) as tls:
            return int(tls.getpeercert()['serialNumber'], 16)


def active_services(cfg):
    services = {'comfy-ingress': list(cfg.ports.values()), 'comfy-https-admin': [cfg.admin],
                'comfy-https-gateway': [cfg.gateway]}
    result = {}
    for name, ports in services.items():
        state = subprocess.check_output(['systemctl','show','--property=ActiveState','--value',name], text=True).strip()
        if state == 'active':
            result[name] = ports
        elif state not in ('inactive', 'failed'):
            raise RuntimeError('Unstable service state: '+name)
    return result


def refresh(cfg, services, serial):
    if 'comfy-ingress' in services:
        subprocess.run(['nginx','-t','-c',SITE],check=True)
    for name, ports in services.items():
        action = 'reload' if name == 'comfy-ingress' else 'try-restart'
        subprocess.run(['systemctl',action,name],check=True)
        for port in ports:
            for _ in range(20):
                try:
                    if probe(cfg.host, port) == serial:
                        break
                except OSError:
                    pass
                time.sleep(.5)
            else:
                raise RuntimeError(f'TLS serial mismatch on {port}')


def inspect_leaf(path):
    return x509.load_pem_x509_certificate(path.read_bytes())


def expires_at(leaf):
    # cryptography 41 exposes a naive UTC datetime. Version 42 added the aware property.
    expiry = getattr(leaf, 'not_valid_after_utc', None)
    if expiry is None:
        return leaf.not_valid_after.replace(tzinfo=dt.timezone.utc)
    return expiry


def rotate(cfg, folder, candidate, activate):
    """Stage a public leaf for the existing test key and restore a valid previous leaf on failure."""
    path = folder/'server.crt'
    check_files(path, candidate)
    previous = inspect_leaf(path)
    with tempfile.TemporaryDirectory(dir=folder) as work:
        staged = Path(work)/'next.crt'
        staged.write_bytes(candidate.read_bytes())
        validate_tls(folder,cfg.host,staged)
        new = inspect_leaf(staged)
        if staged.read_bytes() == path.read_bytes():
            return False
        if new.serial_number == previous.serial_number or expires_at(new) <= expires_at(previous):
            raise ValueError('expected a new serial and longer validity')
        backup = folder/'server.previous.crt'
        saved = Path(work)/'previous.crt'
        saved.write_bytes(path.read_bytes())
        saved.replace(backup)
        staged.replace(path)
        try:
            activate(new.serial_number)
        except Exception:
            validate_tls(folder,cfg.host,backup)
            saved.write_bytes(backup.read_bytes())
            saved.replace(path)
            activate(previous.serial_number)
            raise
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('check','renew'), nargs='?', default='check')
    parser.add_argument('--candidate',type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    check_files(KEYS/'ingress.json',KEYS/'server.crt')
    cfg = load(KEYS/'ingress.json')
    remaining = expires_at(inspect_leaf(KEYS/'server.crt')) - dt.datetime.now(dt.timezone.utc)
    print('TLS days remaining', remaining.days, 'alert', next((n for n in (7,14,30,45) if remaining.days <= n), '-'))
    if args.action == 'check' or remaining > dt.timedelta(days=40):
        validate_tls(KEYS,cfg.host)
        return
    if not args.candidate:
        parser.error('renewal due: supply an externally issued test certificate')
    services = active_services(cfg)
    rotate(cfg,KEYS,args.candidate,lambda serial:refresh(cfg,services,serial))


if __name__ == '__main__':
    main()
