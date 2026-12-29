"""Provision private TLS services on the ComfyUI host. Never export private keys."""
import argparse
import datetime as dt
import ipaddress
import os
from pathlib import Path
import socket
import ssl
import sqlite3
import subprocess
import tempfile
import time
import sys

from cryptography import x509
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

ROOT = Path('/mnt/ComfyUI/custom_nodes/ComfyUI-Account-Manager')
PYTHON = '/mnt/Comfyui-admin/monitor/venv/bin/python'
KEYS = Path('/etc/comfy-https')
HOST = '172.16.4.220'
UNITS = Path('/etc/systemd/system')
ROLES = ('admin','gateway')


def write(path, data, replace=False, mode=0o600):
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        f.write(data)
        os.fchmod(f.fileno(),mode)
        f.flush()
        os.fsync(f.fileno())
    if replace:
        os.replace(f.name,path)
    else:
        os.link(f.name,path)
        os.unlink(f.name)


def probe(port):
    context = ssl.create_default_context(cafile=str(KEYS/'ca.crt'))
    with socket.create_connection((HOST, port), timeout=5) as conn:
        with context.wrap_socket(conn, server_hostname=HOST) as tls:
            return int(tls.getpeercert()['serialNumber'], 16)


def private(name):
    path = KEYS/name
    if not path.exists():
        key = rsa.generate_private_key(public_exponent=65537,key_size=3072)
        write(path,key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,
                                     serialization.NoEncryption()))
    return serialization.load_pem_private_key(path.read_bytes(),password=None)


def certificates(initial, destination=None):
    now = dt.datetime.now(dt.timezone.utc)
    if not initial and not all((KEYS/f).exists() for f in ('ca.key','ca.crt','server.key','server.crt')):
        raise RuntimeError('Restore existing TLS material')
    def cert(key, name, days):
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,name)])
        return (x509.CertificateBuilder().subject_name(subject).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now-dt.timedelta(minutes=10))
                .not_valid_after(now+dt.timedelta(days=days))
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()),False))
    if (KEYS/'ca.crt').exists() != (KEYS/'ca.key').exists():
        raise RuntimeError('Restore original CA pair')
    ca_key=private('ca.key')
    if not (KEYS/'ca.crt').exists():
        name='ComfyUI 220 Internal CA'
        ca=(cert(ca_key,name,3650).issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,name)]))
            .add_extension(x509.BasicConstraints(ca=True,path_length=0),True)
            .add_extension(x509.KeyUsage(False,False,False,False,False,True,True,False,False),True)
            .add_extension(x509.NameConstraints([x509.IPAddress(ipaddress.ip_network(HOST+'/32')),
                                                  x509.DNSName('comfy220.invalid')],None),True)
            .sign(ca_key,hashes.SHA256()))
        write(KEYS/'ca.crt',ca.public_bytes(serialization.Encoding.PEM))
    ca=x509.load_pem_x509_certificate((KEYS/'ca.crt').read_bytes())
    if ca.public_key().public_numbers()!=ca_key.public_key().public_numbers():
        raise RuntimeError('CA mismatch')
    if (KEYS/'server.crt').exists():
        leaf=x509.load_pem_x509_certificate((KEYS/'server.crt').read_bytes())
        if leaf.subject.rfc4514_string()=='CN=comfy220.invalid' and leaf.not_valid_after_utc>now+dt.timedelta(days=40):
            return False
    key=private('server.key')
    leaf=(cert(key,'comfy220.invalid',365).issuer_name(ca.subject)
          .add_extension(x509.BasicConstraints(ca=False,path_length=None),True)
          .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(HOST))]),False)
          .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),False)
          .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),False)
          .add_extension(x509.KeyUsage(True,False,True,False,False,False,False,False,False),True)
          .sign(ca_key,hashes.SHA256()))
    write(destination or KEYS/'server.crt',leaf.public_bytes(serialization.Encoding.PEM),replace=True)
    return True


def prepare():
    KEYS.mkdir(mode=0o700,exist_ok=True)
    if not (KEYS/'vault.key').exists():
        with sqlite3.connect((ROOT/'security-data/security.sqlite3').as_uri()+'?mode=ro',uri=True) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='api_vault'").fetchone() and db.execute('SELECT 1 FROM api_vault LIMIT 1').fetchone():
                raise RuntimeError('Restore original vault master key')
        write(KEYS/'vault.key',os.urandom(32))
    shared=ROOT/'security-keys/gateway.key'
    if not shared.exists():
        write(shared,Fernet.generate_key())
    renew()
    subprocess.run(['openssl','verify','-CAfile',str(KEYS/'ca.crt'),'-verify_ip',HOST,str(KEYS/'server.crt')],check=True)
    print('CA SHA256',x509.load_pem_x509_certificate((KEYS/'ca.crt').read_bytes()).fingerprint(hashes.SHA256()).hex())


def install():
    revision=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
    release=Path('/mnt/Comfyui-admin/https')/revision
    if not release.exists():
        release.mkdir(parents=True,mode=0o700)
        archive=subprocess.check_output(['git','archive',revision,'monitor','web/js/apiApplication.js','tools/https_220.py','tools/deploy_https_proxy.py'],cwd=ROOT)
        subprocess.run(['tar','-xf','-','-C',str(release)],input=archive,check=True)
    subprocess.run([PYTHON,'-c','import monitor.https'],cwd=release,check=True)
    units={}
    for role in ROLES:
        hidden = ' '.join(str(KEYS/f) for f in (['ca.key','vault.key'] if role=='gateway' else ['ca.key']))
        units[f'comfy-https-{role}.service']=f'''[Unit]
Description=ComfyUI HTTPS {role}
After=network-online.target
Wants=network-online.target
[Service]
WorkingDirectory={release}
Environment=AM_INGRESS=/etc/comfy-https/ingress.json
ExecStart={PYTHON} -B -m monitor.https {role} --root {ROOT} --host {HOST}
Restart=on-failure
RestartSec=5
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
CapabilityBoundingSet=
StateDirectory=comfy-security
ReadWritePaths={ROOT}/security-data
InaccessiblePaths={hidden}
[Install]
WantedBy=multi-user.target
'''
    units['comfy-https-renew.service']=f'''[Unit]
Description=Renew the ComfyUI IP certificate
[Service]
Type=oneshot
ExecStart={PYTHON} -B {release}/tools/https_220.py renew
'''
    units['comfy-https-renew.timer']='''[Unit]
Description=Check ComfyUI HTTPS certificate daily
[Timer]
OnCalendar=*-*-* 03:15:00
Persistent=true
[Install]
WantedBy=timers.target
'''
    for name,text in units.items():
        dest=UNITS/name
        if dest.exists() and '/mnt/Comfyui-admin/https/' not in dest.read_text() and dest.read_text()!=text:
            raise RuntimeError('Unrecognized unit '+name)
        if dest.exists() and not (release/(name+'.before')).exists():
            write(release/(name+'.before'),dest.read_bytes())
        write(dest,text.encode(),replace=True,mode=0o644)
    subprocess.run(['systemd-analyze','verify',*[str(UNITS/f) for f in units]],check=True)
    subprocess.run(['systemctl','daemon-reload'],check=True)
    print('release staged, service states unchanged',release)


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


def refresh(services, serial):
    if 'comfy-ingress' in services:
        subprocess.run(['nginx','-t','-c',KEYS/'ingress.conf'],check=True)
    for name, ports in services.items():
        action = 'reload' if name == 'comfy-ingress' else 'try-restart'
        subprocess.run(['systemctl',action,name],check=True)
        for port in ports:
            for _ in range(20):
                try:
                    if probe(port) == serial:
                        break
                except OSError:
                    pass
                time.sleep(.5)
            else:
                raise RuntimeError(f'TLS serial mismatch on {port}')


def renew():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from monitor.ingress import load
    from tools.deploy_https_proxy import validate_tls, check_files
    cfg = load(KEYS/'ingress.json')
    check_files(KEYS/'ca.key', KEYS/'ingress.json')
    path = KEYS/'server.crt'
    old = path.read_bytes()
    previous = x509.load_pem_x509_certificate(old)
    remaining = (previous.not_valid_after_utc - dt.datetime.now(dt.timezone.utc)).days
    print('TLS days remaining', remaining, 'alert', next((n for n in (7,14,30,45) if remaining <= n), '-'))
    with tempfile.TemporaryDirectory(dir=KEYS) as folder:
        candidate = Path(folder)/'server.crt'
        if not certificates(False, candidate):
            validate_tls(KEYS,HOST)
            return False
        validate_tls(KEYS,HOST,candidate)
        serial = x509.load_pem_x509_certificate(candidate.read_bytes()).serial_number
        services = active_services(cfg)
        write(KEYS/'server.previous.crt',old,replace=True)
        candidate.replace(path)
        try:
            refresh(services,serial)
        except Exception:
            validate_tls(KEYS,HOST,KEYS/'server.previous.crt')
            write(path,old,replace=True)
            refresh(services,previous.serial_number)
            raise
    return True


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('prepare','install','renew'))
    action=parser.parse_args().action
    os.umask(0o077)
    if action=='prepare':
        prepare()
    elif action=='install':
        install()
    else:
        renew()
