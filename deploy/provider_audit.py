"""One-way, best-effort audit adapter for disposable provider children."""
import hashlib
import json
import os
import re
import socket
import sys
from urllib.parse import urlsplit

if __package__:
    from monitor.provider_evidence import FIELDS, REASONS, USAGE, evidence
    from utils import api_audit
else:
    from provider_evidence import FIELDS, REASONS, USAGE, evidence
    import api_audit


def mapping(value):
    return value if isinstance(value, dict) else {}


def project(request, response, error, stream):
    method = request.method.upper()
    path = urlsplit(str(request.url)).path
    headers = getattr(response, 'headers', {})
    mime = headers.get('content-type','').lower()
    status = getattr(response,'status_code',getattr(response,'status',None))
    stage = 'request'
    if method == 'PUT' or 'multipart/' in str(request.headers.get('content-type','')):
        stage = 'upload'
    elif method == 'GET':
        stage = 'poll' if re.search(r'/(tasks?|videos|images|operations|jobs)/',path) or 'json' in mime else 'download'
        if mime.startswith(api_audit.MEDIA_CONTENT_TYPES):
            stage = 'download'
    elif stream:
        stage = 'stream'
    raw = getattr(response, '_content', None) if not stream else None
    data = {}
    if isinstance(raw,bytes) and len(raw) <= 1024*1024 and raw.lstrip().startswith(b'{'):
        try:
            data = mapping(json.loads(raw))
        except (ValueError, RecursionError):
            pass
    nested = mapping(data.get('data')) or mapping(data.get('output')) or mapping(data.get('Response')) or data
    meta = mapping(data.get('ResponseMetadata'))
    err = mapping(data.get('error')) or mapping(nested.get('error')) or mapping(meta.get('Error')) or mapping(nested.get('Error'))
    base = mapping(data.get('base_resp'))
    code = err.get('code',err.get('Code',data.get('error_code',data.get('code',base.get('status_code')))))
    if code in (None,0,'0',200,'200'):
        code = nested.get('code') if nested is not data else None
    state = str(nested.get('task_status') or nested.get('status') or nested.get('Status') or '').lower()
    rid = (data.get('request_id') or data.get('mr_req_id') or meta.get('RequestId') or nested.get('RequestId') or
           next((headers.get(h) for h in ('x-request-id','x-tt-logid','x-acs-request-id','request-id','x-trace-id') if headers.get(h)),None))
    task = nested.get('task_id') or nested.get('TaskId') or nested.get('id')
    info = dict(stage=stage, status=state, request_id=rid, task_id=str(task or ''), model=data.get('model') or nested.get('model_name'))
    if code not in (None,0,'0'):
        info['code'] = str(code)
    if err or 'code' in info or (status or 0)>=400 or state in ('failed','failure','rejected'):
        msg = (err.get('message') or err.get('Message') or nested.get('task_status_msg') or nested.get('message') or
               data.get('message') or base.get('status_msg') or data.get('error') or '')
        text = (str(code)+' '+str(msg))[:4096].lower()
        info['fields'] = [f for f in FIELDS if re.search(r'(?<![a-z])'+f+r'(?![a-z])',text)]
        info['reason'] = next((reason for reason,pattern in REASONS.items() if re.search(pattern,text)),None)
        if not rid:
            match = re.search(r'(?i)request[ _-]?id\s*[:=]\s*([a-z0-9_-]{12,100})',str(msg)[:4096])
            if match:
                info['request_id'] = match[1]
    usage = mapping(data.get('usage')) or mapping(data.get('usageMetadata'))
    info.update({k:usage[k] for k in USAGE if k in usage})
    # Preserve the legacy polling dedupe key without retaining signed URLs.
    return dict(method=method, route=hashlib.sha256(path.encode()).hexdigest()[:20],
                http=status, detail=evidence(info), error=type(error).__name__ if error else None)


def hook_downloads():
    # The shared video downloader streams aiohttp responses. Only inspect headers.
    import aiohttp
    original = aiohttp.ClientSession._request

    async def download(session, method, url, **kwargs):
        request = api_audit._fallback_request(method, url, kwargs)
        try:
            response = await original(session, method, url, **kwargs)
        except Exception as exc:
            api_audit._record('aiohttp',request,error=exc,stream=True)
            raise
        api_audit._record('aiohttp',request,response,stream=True)
        return response

    aiohttp.ClientSession._request = download


def install(name):
    context = os.environ.pop('AM114_API_AUDIT',None)
    if not context:
        return
    try:
        uid, prompt, node = context.split(',',2)
        channel = socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM)
        channel.settimeout(0.1)
        channel.connect('/api-audit.sock')
        def record(**row):
            try:
                row.update(uid=int(uid),node=node,node_type=name)
                channel.send(json.dumps(row,allow_nan=False).encode())
            except Exception:
                print('audit delivery unavailable',file=sys.stderr)
        api_audit.set_current_job(prompt)
        api_audit.install_api_audit(record,projection=project)
        hook_downloads()
    except Exception:
        print('audit installation unavailable',file=sys.stderr)
