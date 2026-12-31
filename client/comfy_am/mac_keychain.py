"""Python edition for managed Macs. Never export an identity or print a pickup reply."""
import ctypes as c
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from . import APIError, BASE, check_id

_SERVICE = b'com.comfyam.employee.114.python'
_KEY = re.compile(r'am_live_[0-9a-f]{24}\.[A-Za-z0-9_-]{43}')
_ENV = {'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'}


def _keychain(account, update=None):
    # Legacy per-user login keychain. No access to the signed app's access group.
    sec = c.CDLL('/System/Library/Frameworks/Security.framework/Security')
    cf = c.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
    ptr, n, buf = c.c_void_p, c.c_uint32, c.c_char_p
    common = [ptr, n, buf, n, buf]
    sec.SecKeychainFindGenericPassword.argtypes = common + [c.POINTER(n), c.POINTER(ptr), c.POINTER(ptr)]
    sec.SecKeychainAddGenericPassword.argtypes = common + [n, buf, c.POINTER(ptr)]
    sec.SecKeychainItemModifyAttributesAndData.argtypes = [ptr, ptr, n, buf]
    sec.SecKeychainItemFreeContent.argtypes = [ptr, ptr]
    cf.CFRelease.argtypes = [ptr]
    cf.CFRelease.restype = None
    name = account.encode('ascii')
    length, data, item = c.c_uint32(), c.c_void_p(), c.c_void_p()
    args = (None, len(_SERVICE), _SERVICE, len(name), name)
    status = sec.SecKeychainFindGenericPassword(*args, c.byref(length), c.byref(data), c.byref(item))
    try:
        if status == -25300 and update is None:
            raise APIError('local_auth')
        if update is not None:
            raw = update.encode('ascii')
            if status == -25300:
                status = sec.SecKeychainAddGenericPassword(*args, len(raw), raw, None)
            elif status == 0:
                status = sec.SecKeychainItemModifyAttributesAndData(item, None, len(raw), raw)
            if status == 0 and _keychain(account) == update:
                return
        elif status == 0 and data.value and length.value == 76:
            value = c.string_at(data, length.value).decode('ascii')
            if _KEY.fullmatch(value):
                return value
        raise APIError('mac_keychain', message='无法访问登录钥匙串，请核对系统授权后用 status 检查。')
    finally:
        if data.value:
            sec.SecKeychainItemFreeContent(None, data)
        if item.value:
            cf.CFRelease(item)


def _run(args, stdin=b''):
    return subprocess.run(args, cwd='/', env=_ENV, input=stdin, capture_output=True,
                          check=True, timeout=440).stdout


def _identity():
    listing = _run(['/usr/bin/security', 'find-identity', '-v', '-p', 'ssl-client'])
    matches = re.findall(rb'^\s*\d+\)\s+([0-9A-Fa-f]{40})\s+"(MAC-[0-9A-F]{10})"\s*$', listing, re.M)
    if not matches:
        # The issuing CA for client identities need not be trusted as a server CA locally.
        command = ['/usr/bin/security', 'find-identity', '-p', 'ssl-client']
        listing = _run(command)
        # register.command imports into the login keychain, which may be missing
        # from the current user's default search list. Never modify that list.
        chain = Path.home()/'Library/Keychains/login.keychain-db'
        if b'"MAC-' not in listing and chain.is_file():
            listing = _run(command + [str(chain)])
        # Without -v the same identity can occur in both Matching and Valid.
        # Never treat expiry, revocation, explicit denial or unknown errors as
        # a missing local issuer. TLS and the gateway still verify both peers.
        matches = sorted(set(re.findall(
            rb'^[ \t]*\d+\)[ \t]+([0-9A-Fa-f]{40})[ \t]+"(MAC-[0-9A-F]{10})"'
            rb'[ \t]*(?:\(CSSMERR_TP_NOT_TRUSTED\))?[ \t]*\r?$', listing, re.M)))
    if len(matches) != 1:
        raise APIError('multiple_devices' if matches else 'local_device')
    # security's identity hash is only a local keychain lookup label. The server checks the TLS certificate.
    fingerprint, label = matches[0]
    return fingerprint.decode().upper(), label.decode()


def _response(raw, status, mime, secret=None):
    if (mime.split(b';')[0] != b'application/json' or 300 <= status < 400 or
            (secret and secret.encode() in raw)):
        raise APIError('network_error')
    obj = json.loads(raw)
    if not 200 <= status < 300:
        if not isinstance(obj, dict) or not isinstance(obj.get('error'), str) or b'am_live_' in raw:
            raise APIError('network_error')
        raise APIError(obj.pop('error'), **{k:v for k,v in obj.items() if k not in ('credential','code')})
    return obj


def _http(label, method, path, secret=None, *, body=None, rid=None, upload=None, download=None, original_ref=None):
    if (method not in ('GET','POST') or not re.fullmatch(r'/[a-zA-Z0-9][^\s\\#]*',path) or
            (secret is None and (method,path) != ('POST','/am/api/activate')) or
            (secret is not None and not _KEY.fullmatch(secret)) or
            (download is not None and (method!='GET' or not path.startswith('/view?')))):
        raise APIError('invalid_request')
    # -q must be first. Never put the Bearer header into argv, files, diagnostics or environment.
    args = ['/usr/bin/curl','-q','--silent','--globoff','--proto','=https','--noproxy','*',
            '--connect-timeout','10','--max-time','420','--cert',label,'--request',method,
            '--header','@-','--write-out','\n%{http_code}\t%{content_type}']
    headers = ['Authorization: Bearer '+secret] if secret else ['X-AM-Install: 1']
    if rid is not None:
        check_id(rid)
        headers.append('Idempotency-Key: '+rid)
    with tempfile.TemporaryDirectory(dir=('/tmp' if os.name=='posix' else None),prefix='comfy-am-') as work:
        tmp = Path(work)/'payload'
        if upload is not None:
            extension = Path(upload).suffix
            if not re.fullmatch(r'\.[a-zA-Z0-9]{1,12}', extension):
                raise APIError('invalid_input')
            # Fixed local name prevents curl form syntax in filenames from adding other files.
            media = tmp.with_suffix(extension)
            shutil.copyfile(upload, media)
            args += ['--form','image=@'+str(media)]
            if original_ref:
                args += ['--form-string','original_ref='+original_ref]
        elif body is not None:
            tmp.write_bytes(json.dumps(body,ensure_ascii=False,allow_nan=False).encode())
            headers.append('Content-Type: application/json')
            args += ['--data-binary','@'+str(tmp)]
        elif download is not None:
            args += ['--output',str(tmp)]
        raw = _run(args+['--url',BASE+path], ('\n'.join(headers)+'\n').encode())
        data, meta = raw.rsplit(b'\n',1)
        number, mime = meta.split(b'\t',1)
        status = int(number)
        if download is not None:
            if status == 200:
                if not tmp.stat().st_size or mime.startswith((b'text/html', b'application/json')):
                    raise APIError('network_error')
                with tmp.open('rb') as src, Path(download).open('xb') as dst:
                    shutil.copyfileobj(src,dst)
                return {'downloaded':True}
            data = tmp.read_bytes()
        return _response(data, status, mime, secret)


def transport(method, path, **kwargs):
    if sys.platform!='darwin':
        raise APIError('unsupported_platform')
    try:
        account, label = _identity()
        if method=='ACTIVATE':
            if path!='/am/api/me' or kwargs:
                raise APIError('invalid_request')
            reply = _http(label,'POST','/am/api/activate')
            credential = reply.get('credential') if isinstance(reply,dict) else None
            if not isinstance(credential,str) or not _KEY.fullmatch(credential):
                raise APIError('network_error')
            _keychain(account,credential)
            method='GET'
        result = _http(label, method, path, _keychain(account), **kwargs)
        if isinstance(result,dict) and 'credential' in result:
            raise APIError('local_auth')
        return result
    except (OSError,ValueError,subprocess.SubprocessError):
        raise APIError('network_error') from None
