"""Validate TLS material for the isolated proxy and native test listeners."""
import hashlib
import os
import ssl
import subprocess


def check_files(*paths):
    owners = {0, os.geteuid()}
    for p in paths:
        if (not p.is_absolute() or p.resolve() != p or not p.is_file() or p.stat().st_uid not in owners
                or p.stat().st_mode & (0o077 if p.suffix == '.key' else 0o022)
                or p.parent.stat().st_mode & 0o022 or p.parent.stat().st_uid not in owners):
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
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key, password=b'')
    subprocess.run(['openssl', 'verify', '-purpose', 'sslserver', '-no-CApath', '-no-CAstore', '-CAfile', ca,
                    '-verify_ip', host, cert], check=True)
    return context
