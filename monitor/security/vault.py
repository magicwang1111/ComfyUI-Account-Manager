"""Reversible custody only for keys issued by the dedicated TLS administrator service."""
import json
import os
import secrets
import time

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import Denied, api_keys
from .identity import digest


def save(db, vault, uid, key, token):
    nonce = os.urandom(12)
    sealed = vault.encrypt(nonce, token.encode(), json.dumps([uid, key]).encode())
    db.execute('INSERT OR REPLACE INTO api_vault VALUES(?,?)', (key, nonce + sealed))


def reveal(db, vault, uid, key):
    row = db.execute("""SELECT ciphertext,proof FROM api_vault JOIN api_keys USING(id)
                        WHERE id=? AND uid=? AND state!='revoked'""", (key,uid)).fetchone()
    if not vault or not row:
        raise Denied('key_unavailable')
    sealed = row['ciphertext']
    try:
        token = vault.decrypt(sealed[:12],sealed[12:],json.dumps([uid,key]).encode()).decode()
    except (InvalidTag, ValueError):
        raise Denied('key_unavailable') from None
    if not secrets.compare_digest(digest(token), row['proof']):
        raise Denied('key_unavailable')
    return token


def approve(store, db, row, data, vault: AESGCM):
    if not vault:
        raise Denied('secure_account_required')
    uid = row['uid']
    fingerprint = 'gateway:' + row['browser']
    device = db.execute('SELECT id FROM api_devices WHERE uid=? AND fingerprint=? AND revoked IS NULL',
                        (uid, fingerprint)).fetchone()
    if device:
        device_id = device['id']
    else:
        device_id = secrets.token_hex(12)
        db.execute('INSERT INTO api_devices VALUES(?,?,?,?,?,NULL)',
                   (device_id, uid, row['label'], fingerprint, time.time()))
    params = dict(action='api_create', label=row['label'], device=device_id, ports=[row['port']],
                  networks=[row['ip']], scopes=data['scopes'], expires=data.get('expires'))
    api_keys.manage(store, db, uid, params, reserved_id=row['key_id'], vault=vault)
    db.execute("UPDATE api_requests SET state='claimed',device=?,scopes=?,expires=? WHERE id=?",
               (device_id,json.dumps(data['scopes']),params['expires'],row['id']))
    return {'id':row['id'], 'key_id':row['key_id']}
