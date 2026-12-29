"""Narrow signed delegation to account administration; no business-file writes here."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import time
import urllib.error
import urllib.request


def bridge_path(default):
    directory = os.environ.get('AM_CREDENTIALS_DIRECTORY')
    if directory is None:
        return default
    if not Path(directory).is_absolute():
        raise ValueError('AM_CREDENTIALS_DIRECTORY must be absolute')
    return Path(directory) / 'admin_bridge.key'


def signature(key, envelope):
    raw=json.dumps(envelope,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()
    return hmac.new(key,b'am-admin-v1\n'+raw,hashlib.sha256).hexdigest()


def sign(key, actor, action):
    body={'actor':actor,'at':time.time(),'nonce':secrets.token_hex(16),'action':action}
    return {**body,'signature':signature(key,body)}


def verify(key, data):
    if set(data)!={'actor','at','nonce','action','signature'}: raise ValueError('bridge_envelope')
    body={k:v for k,v in data.items() if k!='signature'}
    if (not isinstance(body['actor'],str) or not 1<=len(body['actor'])<=128
            or type(body['at']) not in (float,int) or not abs(time.time()-body['at'])<=30
            or not isinstance(body['nonce'],str) or len(body['nonce'])!=32
            or any(c not in '0123456789abcdef' for c in body['nonce'])
            or not isinstance(body['action'],dict) or not isinstance(data['signature'],str)
            or not hmac.compare_digest(signature(key,body),data['signature'])):
        raise ValueError('bridge_signature')
    return body


class AdminBridge:
    def __init__(self, key_path, ports):
        self.key_path,self.ports=bridge_path(key_path),list(ports)
        self.selected=None

    def request(self, actor, action):
        key=self.key_path.read_bytes()
        if len(key)!=32: raise OSError('bridge_key_unavailable')
        read=action.get('action')=='read'
        ports=([self.selected] if self.selected else [])+[p for p in self.ports if p!=self.selected]
        if not read: ports=ports[:1]  # Never retry a write with uncertain outcome.
        for port in ports:
            request=urllib.request.Request(f'http://127.0.0.1:{port}/am/admin/bridge',
                data=json.dumps(sign(key,actor,action)).encode(),headers={'Content-Type':'application/json'})
            try:
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request,timeout=4) as response:
                    raw=response.read(4_000_001)
                    if len(raw)>4_000_000: raise OSError('bridge_response_too_large')
                    self.selected=port
                    return response.status,json.loads(raw)
            except urllib.error.HTTPError as exc:
                status=exc.code;exc.close()
                if not read or status not in (401,404,503): return status,{'error':'administration_rejected'}
            except (OSError,ValueError):
                if not read: break
        return 503,{'error':'ADMIN_SERVICE_UNAVAILABLE','message':'管理服务暂不可用；写入结果不确定时请刷新核验后再操作。'}
