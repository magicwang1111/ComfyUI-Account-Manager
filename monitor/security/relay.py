"""Short-lived, authenticated loopback delivery. Never forward a client's API key."""
import json
import re
import secrets
import time

from cryptography.fernet import Fernet, InvalidToken

from . import Denied
from .api_keys import scope
from .identity import digest
from .source import address, matches


def cipher(store):
    return Fernet((store.key_file.parent / 'gateway.key').read_bytes())


def route(store, auth, ip, method, target):
    match = re.fullmatch(r'Bearer (am_live_([0-9a-f]{24})\.[\w-]{43})', auth, re.ASCII)
    if not match:
        raise Denied('invalid_api_key',401)
    key = match[2]
    with store.db() as db:
        row = db.execute("""SELECT k.* FROM api_keys k JOIN api_vault v ON v.id=k.id
                            WHERE k.id=? AND k.state='active'""", (key,)).fetchone()
        if not row or not secrets.compare_digest(row['proof'],digest(match[1])):
            raise Denied('invalid_api_key',401)
        if row['expires'] and row['expires'] <= time.time():
            raise Denied('api_expired')
        if not matches(ip,json.loads(row['networks'])):
            raise Denied('api_ip_denied')
        port = json.loads(row['ports'])[0]
        if port not in range(8180,8188):
            raise Denied('api_port_denied')
        payload = [ip, port, method, target, key, row['proof']]
        ticket = cipher(store).encrypt(json.dumps(payload).encode()).decode()
        return port, {'Authorization':f'Bearer am_live_{key}.gateway','X-AM-Gateway':ticket}


def accept(store, request, port):
    try:
        raw = cipher(store).decrypt(request.headers['X-AM-Gateway'].encode(),ttl=45)
        ip, dest, method, target, key, proof = json.loads(raw)
    except (ValueError, InvalidToken, OSError):
        raise Denied('invalid_gateway',401) from None
    if port != dest or method != request.method or request.raw_path != target:
        raise Denied('invalid_gateway',401)
    if not key and target=='/am/api-request' and method in ('GET','POST') and 'Authorization' not in request.headers:
        request['am_gateway_application'] = True
        return str(address(ip))
    if (not scope(method,request.path)
            or request.headers.getall('Authorization',[]) != [f'Bearer am_live_{key}.gateway']):
        raise Denied('invalid_gateway',401)
    request['am_gateway'] = (key, proof)
    return str(address(ip))
