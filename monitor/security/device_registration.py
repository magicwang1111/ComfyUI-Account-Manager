"""Opt-in isolated enrollment. Only the separate issuer process receives a signing key."""
import hashlib
import re
import secrets
import time
from datetime import datetime, timedelta, timezone

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa, ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from . import Denied, enrollment


def proof(body):
    token = body.get('token')
    if not isinstance(token, str) or not re.fullmatch('[0-9a-f]{64}', token):
        raise Denied('invalid_token', 400)
    return hashlib.sha256(token.encode()).hexdigest()


def request_device(store, accounts, ctx, body):
    digest = proof(body)
    platform, host, version = (body.get(k) for k in ('platform', 'host', 'version'))
    if platform not in ('Windows', 'macOS') or not all(
            isinstance(s, str) and re.fullmatch(r'[\w. ()-]{1,80}', s) and s.strip() for s in (host, version)):
        raise Denied('invalid_device', 400)
    try:
        csr = x509.load_pem_x509_csr(body['csr'].encode('ascii'))
        key = csr.public_key()
        if not (isinstance(key, rsa.RSAPublicKey) and key.key_size in (2048, 3072, 4096)
                and isinstance(csr.signature_hash_algorithm, hashes.SHA256) and csr.is_signature_valid):
            raise ValueError
    except (KeyError, ValueError, AttributeError, TypeError, UnsupportedAlgorithm):
        raise Denied('invalid_csr', 400) from None
    public = key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    with store.db(True) as db:
        enrollment.expire(db)
        existing = db.execute('SELECT * FROM device_requests JOIN enrollments USING(id) WHERE proof=?',
                              (digest,)).fetchone()
        if existing:
            if existing['public'] != public or any(existing[k] != body.get(k) for k in (
                    'platform', 'host', 'version', 'username', 'employee')):
                raise Denied('request_changed', 409)
            return dict(id=existing['id'], asset=existing['asset'])
        if db.execute('SELECT count(*) FROM enrollments WHERE ip=? AND created>?',
                      (ctx['ip'], time.time()-3600)).fetchone()[0] >= 20:
            raise Denied('request_limit', 429)
        if db.execute('SELECT 1 FROM device_requests WHERE public=?', (public,)).fetchone():
            raise Denied('key_already_registered', 409)
        asset = ('WIN-' if platform == 'Windows' else 'MAC-') + secrets.token_hex(5).upper()
        rid = enrollment.submit(store, accounts, dict(ctx, asset=asset, certificate='pending:'+digest),
                                body.get('username'), body.get('employee'), db)
        db.execute('INSERT INTO device_requests(id,proof,public,host,platform,version) VALUES(?,?,?,?,?,?)',
                   (rid, digest, public, host, platform, version))
        return dict(id=rid, asset=asset)


def issue(ca, key, row):
    now = datetime.now(timezone.utc)
    if (not ca.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
            or not ca.extensions.get_extension_for_class(x509.KeyUsage).value.key_cert_sign
            or not ca.not_valid_before_utc <= now < ca.not_valid_after_utc
            or not isinstance(key, (rsa.RSAPrivateKey, ec.EllipticCurvePrivateKey))
            or key.public_key() != ca.public_key()):
        raise Denied('issuer_unavailable', 503)
    # Subject and extensions are controlled by the issuer. Never copy CSR extensions.
    public = serialization.load_der_public_key(row['public'])
    return (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, row['asset'])]))
            .issuer_name(ca.subject).serial_number(x509.random_serial_number())
            .public_key(public)
            .not_valid_before(now-timedelta(minutes=1)).not_valid_after(min(now+timedelta(days=90), ca.not_valid_after_utc))
            .add_extension(x509.BasicConstraints(False, None), True)
            .add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False), True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(public), False)
            .sign(key, hashes.SHA256()))


def collect(store, ctx, body, ca, key):
    with store.db(True) as db:
        enrollment.expire(db)
        row = db.execute('SELECT * FROM device_requests JOIN enrollments USING(id) WHERE proof=?',
                         (proof(body),)).fetchone()
        if not row:
            raise Denied('unknown_request', 404)
        if row['state'] != 'approved':
            return dict(state=row['state'])
        if store.check_user(db, ctx, row['uid'], False)['pause_logins']:
            raise Denied('logins_paused')
        pem = row['pem']
        if not pem:
            if row['until'] <= time.time():
                raise Denied('request_unavailable', 409)
            cert = issue(ca, key, row)
            pem = cert.public_bytes(serialization.Encoding.PEM).decode('ascii')
            db.execute('UPDATE device_requests SET pem=?,expires=? WHERE id=?',
                       (pem, cert.not_valid_after_utc.timestamp(), row['id']))
            db.execute('UPDATE enrollments SET cert=? WHERE id=?', (cert.fingerprint(hashes.SHA256()).hex(), row['id']))
            store.log(db, ctx, 'device_issued', row['username'], row['id'])
        return dict(state='approved', certificate=pem)
