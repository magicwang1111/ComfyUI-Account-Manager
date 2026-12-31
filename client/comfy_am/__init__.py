"""Internal 114 client. The network helper owns the credential and certificate selection."""
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
import tempfile
import threading
from urllib.parse import quote, urlencode, parse_qsl
import uuid

__version__ = '0.3.3'


def _mac_helper():
    # The signed portable CLI lives alongside the Keychain agent, even under App Translocation.
    if getattr(sys,'frozen',False) and sys.platform=='darwin':
        return Path(sys.executable).resolve().with_name('ComfyAM')
    module=Path(__file__).resolve()
    if module.parents[1].name=='Resources' and module.parents[2].name=='Contents':
        return module.parents[2]/'MacOS'/'ComfyAM'
    # Preserve previously installed clients. Never execute a guessed file from Downloads.
    return Path('/Applications/Comfy AM.app/Contents/MacOS/ComfyAM')


MAC_HELPER = _mac_helper()
BASE = 'https://172.16.4.114'
PRE_ADMISSION = {
    'mac_identity_rejected','mac_identity_unavailable','tls_verification_failed',
    'maintenance_paused','api_inflight_limit','api_prompt_paused','request_rate','PROGRAMMATIC_API_DISABLED',
    'local_auth','local_device','multiple_devices','mac_missing','mac_keychain','api_ip_denied','api_device_denied',
    'api_device_unverified','api_ineligible','api_key_revoked','account_restricted',
    'device_unapproved','invalid_api_key','activation_required','api_scope_denied','source_denied','mfa_required',
}
TERMINAL = {'completed','failed','cancelled','canceled','success','error'}
MESSAGES = dict(reconciliation_required='请核对原任务和供应商交付记录，禁止自动重发。',
                maintenance_paused='系统正在更新，暂停接收新订单。已提交的任务可继续查询和下载。',
                multiple_devices='发现多个员工证书，请联系管理员确认本机有效证书。',
                queue_full='队列已满，此编号已被拒绝。',local_device='请检查本机不可导出的员工证书。',local_auth='本机尚未激活，请在员工页面申请。',
                network_error='服务连接中断，请核对原请求。',unsupported_platform='请使用公司已配置的 Mac 或 Windows 设备。',
                mac_missing='请从画布下载并打开 Comfy AM，使用应用内的客户端。',
                activation_expired='领取已过期，请在画布重新验证动态码。',
                activation_required='请在画布点击申请 API。',api_ip_denied='当前 IP 与申请时不一致，请恢复原网络或联系管理员。',
                api_device_denied='当前设备与登记不符，请联系管理员。',api_device_unverified='请联系管理员核实受管设备证明。',
                canvas_format='检测到画布 JSON，请在 ComfyUI 导出 API Format。',invalid_workflow='工作流格式错误。',
                pending='受理情况尚未确认，请按原编号核对。',idempotency_conflict='请求编号对应不同内容。')


class APIError(Exception):
    def __init__(self, code, **data):
        self.data = dict(error=code,**data)
        self.data.setdefault('message',MESSAGES.get(code,'请求失败，请检查输入或服务状态。'))
        super().__init__(self.data['message'])


def windows(method, path, *, body=None, rid=None, upload=None, download=None, original_ref=None):
    if sys.platform!='win32':
        raise APIError('unsupported_platform')
    engine = Path(os.environ['SystemRoot'])/'System32/WindowsPowerShell/v1.0/powershell.exe'
    cmd=[str(engine),'-NoProfile','-NonInteractive','-File',str(Path(__file__).with_name('windows.ps1'))]
    return _invoke(cmd,method,path,body,rid,upload,download,original_ref,subprocess.CREATE_NO_WINDOW)


def macos(method, path, *, body=None, rid=None, upload=None, download=None, original_ref=None):
    if sys.platform!='darwin':
        raise APIError('unsupported_platform')
    if not MAC_HELPER.is_file():
        raise APIError('mac_missing')
    return _invoke([str(MAC_HELPER),'--rpc'],method,path,body,rid,upload,download,original_ref,0)


def _invoke(cmd,method,path,body,rid,upload,download,original_ref,flags):
    call = dict(method=method,path=path,body=json.dumps(body,ensure_ascii=False,allow_nan=False) if body else None,
                rid=rid,upload=upload,download=download,original_ref=original_ref)
    try:
        proc = subprocess.run(cmd,
                              input=json.dumps(call,default=str).encode(),capture_output=True,timeout=450 if upload or download else 90,
                              check=True,creationflags=flags)
        result = json.loads(proc.stdout)
        if isinstance(result,dict) and 'credential' in result:
            raise APIError('local_auth')
    except (OSError,subprocess.SubprocessError,ValueError):
        raise APIError('network_error') from None
    if isinstance(result,dict) and isinstance(result.get('error'),str):
        err = result.pop('error')
        raise APIError(err,**result)
    return result


def check_id(rid):
    if (not isinstance(rid,str) or 'am_live_' in rid.lower() or
            not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127}',rid)):
        raise APIError('invalid_request_id',message='请使用独立业务编号，不要使用凭据。')


def workflow(data):
    if isinstance(data,dict) and isinstance(data.get('nodes'),list):
        raise APIError('canvas_format')
    graph = data.get('prompt',data) if isinstance(data,dict) else None
    if not isinstance(graph,dict) or not graph or not all(isinstance(n,dict) and isinstance(n.get('class_type'),str)
                                                        for n in graph.values()):
        raise APIError('invalid_workflow')
    return graph


def inspect_workflow(path):
    data = json.loads(Path(path).read_text('utf-8-sig'))
    if isinstance(data,dict) and isinstance(data.get('nodes'),list):
        return dict(format='canvas',nodes=sorted({n['type'] for n in data['nodes'] if isinstance(n,dict) and 'type' in n}))
    return dict(format='api',nodes=sorted({n['class_type'] for n in workflow(data).values()}))


def outputs(value):
    if isinstance(value,str) and value.startswith(('/api/view?','/view?')):
        fields=dict(parse_qsl(value.partition('?')[2],max_num_fields=12))
        if fields.get('type') in ('output','temp') and 'filename' in fields:
            yield from outputs(fields)
    elif isinstance(value,list):
        for item in value:
            yield from outputs(item)
    elif isinstance(value,dict):
        if isinstance(value.get('filename'),str) and value.get('type','output') in ('temp','output'):
            yield dict(filename=value['filename'],subfolder=value.get('subfolder',''),type=value.get('type','output'))
        else:
            for item in value.values():
                yield from outputs(item)


def needs_review(info):
    return info.get('reconciliation_required') or info.get('detail_status')=='reconciliation_required'


class Record(dict):
    __getattr__ = dict.__getitem__


@dataclass
class Job:
    client: 'ComfyClient'
    prompt_id: str
    request_id: str = ''
    state: str = 'accepted'

    def status(self):
        return self.client.job(self.prompt_id)

    def wait(self,timeout=7200,interval=5):
        deadline = time.monotonic()+timeout
        while time.monotonic() < deadline:
            info = self.status()
            if needs_review(info):
                raise APIError('reconciliation_required',detail=info,request_id=self.request_id,prompt_id=self.prompt_id)
            if info.get('status') in TERMINAL:
                if info['status'] not in ('completed','success'):
                    raise APIError('job_failed',detail=info,request_id=self.request_id,prompt_id=self.prompt_id)
                return self
            time.sleep(max(interval,info.get('retry_after',0)))
        raise APIError('pending',request_id=self.request_id,prompt_id=self.prompt_id)

    def outputs(self):
        rows = outputs(self.client.history(self.prompt_id).get(self.prompt_id,{}).get('outputs',{}))
        return list({tuple(x.values()):x for x in rows}.values())

    def download_all(self,folder,*,stem=None):
        folder = Path(folder).resolve()
        folder.mkdir(parents=True,exist_ok=True)
        result = []
        for i,item in enumerate(self.outputs()):
            name = Path(item['filename']).name
            if not name or name in ('.','..') or ':' in name or '\\' in name:
                raise APIError('invalid_output')
            target = folder/f'{i+1:02d}-{name}'
            if stem:
                if Path(stem).name!=stem or ':' in stem or '\\' in stem:
                    raise APIError('invalid_output')
                target=folder/(stem+(f'-{i+1}' if i else '')+Path(name).suffix)
            tmp = folder/(uuid.uuid4().hex+'.part')
            try:
                self.client.call('GET','/view?'+urlencode(item),download=tmp)
                if not tmp.stat().st_size:
                    raise APIError('empty_output')
                tmp.replace(target)
                result.append(str(target))
            finally:
                tmp.unlink(missing_ok=True)
        return result

    def cancel(self):
        return self.client.call('POST','/am/api/jobs/'+quote(self.prompt_id,safe='')+'/cancel')


class ComfyClient:
    def __init__(self, transport, journal):
        self.transport = transport
        self.intervals = {}
        self.next_call = {}
        self.locks = {name:threading.Lock() for name in ('history','poll','upload','task_interval')}
        self.journal = Path(journal)
        self.journal.parent.mkdir(parents=True,exist_ok=True)
        with closing(sqlite3.connect(self.journal)) as db:
            db.execute('CREATE TABLE IF NOT EXISTS requests(rid TEXT PRIMARY KEY,digest TEXT,job TEXT,state TEXT,at REAL)')

    @classmethod
    def from_local_auth(cls):
        if sys.platform=='darwin':
            return cls(macos,Path.home()/'Library/Application Support/ComfyAM/jobs.sqlite3')
        return cls(windows,Path(os.environ.get('LOCALAPPDATA',Path.home()))/'ComfyAM/jobs.sqlite3')

    @classmethod
    def from_mac_keychain(cls):
        if sys.platform!='darwin':
            raise APIError('unsupported_platform')
        from .mac_keychain import transport
        return cls(transport,Path.home()/'Library/Application Support/ComfyAM/jobs.sqlite3')

    def call(self,method,path,**kwargs):
        route = path.split('?')[0]
        bucket = ('history' if route in ('/api/jobs','/am/api/uploads') else
                  'poll' if route.startswith(('/api/jobs/','/history/')) else
                  'upload' if route.startswith('/upload/') else
                  'task_interval' if route=='/am/api/prompt' else None)
        if not bucket:
            return self._request(method,path,**kwargs)
        with self.locks[bucket]:
            delay = self.next_call.get(bucket,0)-time.monotonic()
            if delay>0:
                time.sleep(delay)
            result = self._request(method,path,**kwargs)
            self.next_call[bucket] = time.monotonic()+self.intervals.get(bucket,0)
            return result

    def _request(self,method,path,**kwargs):
        for attempt in range(3):
            try:
                return self.transport(method,path,**kwargs)
            except APIError as exc:
                delay = exc.data.get('retry_after')
                # Retry only explicitly throttled reads. Never repeat uploads, submissions or downloads.
                if (attempt==2 or method!='GET' or kwargs.get('download') or not exc.data.get('retryable')
                        or exc.data['error'] not in ('api_user_poll_limited','api_global_poll_limited')
                        or type(delay)!=int or not 0<delay<=600):
                    raise
                time.sleep(delay)

    def me(self):
        return self.call('GET','/am/api/me')

    def capabilities(self):
        result = self.call('GET','/am/api/capabilities')
        self.intervals = {key:n for key,n in result.get('intervals',{}).items()
                          if key in self.locks and type(n)==int and 0<n<=86400}
        return result

    def doctor(self):
        status = dict(version=__version__,endpoint=BASE,local_auth=None,https=None,device_valid=None,
                      ip_match=None,eligible=None,query=None,submit=None,nodes=None)
        try:
            status.update(self.me(),https=True,local_auth=True)
            status['nodes'] = bool(self.list_nodes())
            if not status['nodes']:
                raise APIError('nodes_unavailable')
            return status
        except APIError as exc:
            code=exc.data['error']
            if code in ('local_auth','local_device','multiple_devices','unsupported_platform','mac_missing','mac_keychain',
                        'mac_identity_rejected','mac_identity_unavailable'):
                status.update(local_auth=False,https=None)
            elif code=='tls_verification_failed':
                status.update(https=False,local_auth=None)
            elif code!='network_error':
                status.update(https=True,local_auth=True,query=False,submit=False)
            if code=='api_ip_denied':
                status.update(ip_match=False)
            if code in ('local_device','api_device_denied','api_device_unverified','device_unapproved'):
                status.update(device_valid=False)
            if code=='api_ineligible':
                status.update(eligible=False)
            exc.data['checks']=status
            raise

    def list_nodes(self):
        return self.call('GET','/object_info?brief=1')

    def search_nodes(self,query):
        return self.call('GET','/object_info?'+urlencode(dict(brief=1,q=query)))

    def get_nodes(self,names):
        names = list(dict.fromkeys(names))
        data = {}
        for i in range(0,len(names),32):
            data.update(self.call('GET','/object_info?'+urlencode({'class_type':names[i:i+32]},doseq=True)))
        return dict(definitions=data,missing=[n for n in names if n not in data])

    def get_node_info(self,name):
        return self.get_nodes([name])['definitions'][name]

    def upload(self,path):
        path=Path(path).resolve(strict=True)
        try:
            before=set(self.uploads())
        except APIError as exc:
            if exc.data['error']!='api_scope_denied':
                raise
            before=None
        try:
            result=Record(self.call('POST','/upload/image',upload=path))
        except (APIError,TimeoutError,ConnectionError) as exc:
            if before is None or isinstance(exc,APIError) and exc.data['error']!='network_error':
                raise
            # A lost upload response can only be recovered from a new, byte-identical input.
            try:
                import filecmp
                candidates=[n for n in set(self.uploads())-before if Path(n).suffix.lower()==path.suffix.lower()]
                if len(candidates)!=1:
                    raise APIError('upload_unconfirmed',message='上传结果未确认，请核对 uploads 列表。') from None
                name=candidates[0]
                with tempfile.TemporaryDirectory() as folder:
                    tmp=Path(folder)/'check'
                    self.call('GET','/view?'+urlencode(dict(type='input',filename=name)),download=tmp)
                    if not filecmp.cmp(path,tmp,shallow=False):
                        raise APIError('upload_unconfirmed') from None
                result=Record(name=name,subfolder='',type='input')
            except (APIError,OSError):
                raise APIError('upload_unconfirmed',message='上传结果未确认，请核对 uploads 列表。') from None
        result['reference']='/'.join(filter(None,[result.get('subfolder'),result.name]))
        return result

    def upload_mask(self,path,original):
        original=dict(original)
        fields=dict(filename=original.get('filename') or original.get('name'),type=original.get('type','input'),
                    subfolder=original.get('subfolder',''))
        if not fields['filename']:
            raise APIError('invalid_input')
        result=Record(self.call('POST','/upload/mask',upload=Path(path).resolve(strict=True),original_ref=json.dumps(fields)))
        result['reference']='/'.join(filter(None,[result.get('subfolder'),result.name]))
        return result

    def uploads(self):
        return self.call('GET','/am/api/uploads')

    @staticmethod
    def load_workflow(path):
        data=json.loads(Path(path).read_text('utf-8-sig'))
        graph=workflow(data)
        return graph if len(data)==1 and 'prompt' in data else data

    @staticmethod
    def body(data):
        return {'prompt':data} if workflow(data) is data else data

    def validate(self,data):
        return Record(self.call('POST','/am/api/validate',body=self.body(data)))

    def jobs(self,offset=0,limit=20):
        return self.call('GET','/api/jobs?'+urlencode(dict(offset=offset,limit=limit)))

    def job(self,pid):
        result=self.call('GET','/api/jobs/'+quote(pid,safe=''))
        if needs_review(result) or result.get('status') in TERMINAL:
            state='reconciliation_required' if needs_review(result) else result['status']
            with closing(sqlite3.connect(self.journal)) as db, db:
                db.execute('UPDATE requests SET state=? WHERE job=?',(state,pid))
        return result

    def statuses(self,ids):
        return [self.job(pid) for pid in ids]

    def history(self,pid):
        return self.call('GET','/history/'+quote(pid,safe=''))

    def pending(self):
        with closing(sqlite3.connect(self.journal)) as db:
            return [dict(request_id=rid,prompt_id=job,state=state) for rid,job,state in db.execute(
                "SELECT rid,job,state FROM requests WHERE state IN ('sending','accepted','reconciliation_required') ORDER BY at")]

    def _remember(self,rid,data):
        pid=data.get('prompt_id')
        detail=data.get('detail_status') or data.get('state')
        if needs_review(data) or detail=='reconciliation_required':
            state='reconciliation_required'
        elif detail in TERMINAL:
            state=detail
        elif detail in ('rejected','queue_full'):
            state='rejected'
        else:
            state='accepted' if pid else 'sending'
        # A restored journal entry with no known digest can only be queried.
        with closing(sqlite3.connect(self.journal)) as db,db:
            db.execute("""INSERT INTO requests VALUES(?,NULL,?,?,?) ON CONFLICT(rid) DO UPDATE SET
                job=coalesce(excluded.job,requests.job),state=CASE WHEN excluded.state IN ('sending','accepted')
                AND requests.state NOT IN ('deferred','sending','accepted') THEN requests.state ELSE excluded.state END""",
                (rid,pid,state,time.time()))
            state=db.execute('SELECT state FROM requests WHERE rid=?',(rid,)).fetchone()[0]
        if not pid:
            if state=='rejected':
                raise APIError('queue_full' if detail=='queue_full' else 'workflow_validation_failed',request_id=rid)
            raise APIError(state if state=='reconciliation_required' else 'pending',request_id=rid,state=detail)
        return Job(self,pid,rid,state)

    def recover(self,rid):
        check_id(rid)
        try:
            return self._remember(rid,self.call('GET','/am/api/requests/'+quote(rid,safe='')))
        except APIError as exc:
            exc.data['request_id']=rid
            raise

    def submit(self,data,request_id=None):
        rid=request_id or uuid.uuid4().hex
        check_id(rid)
        body=self.body(data)
        digest=hashlib.sha256(json.dumps(body,sort_keys=True,allow_nan=False).encode()).hexdigest()
        with closing(sqlite3.connect(self.journal)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            old=db.execute('SELECT digest,job,state FROM requests WHERE rid=?',(rid,)).fetchone()
            if old and old[0]==digest and old[2]=='deferred':
                db.execute("UPDATE requests SET state='sending' WHERE rid=?",(rid,))
                old=None
            elif not old:
                db.execute("INSERT INTO requests VALUES(?,?,NULL,'sending',?)",(rid,digest,time.time()))
        if old:
            if old[0]!=digest:
                raise APIError('idempotency_conflict',request_id=rid)
            return Job(self,old[1],rid,old[2]) if old[1] else self.recover(rid)
        try:
            result=self.call('POST','/am/api/prompt',body=body,rid=rid)
        except (TimeoutError,ConnectionError):
            return self.recover(rid)
        except APIError as exc:
            if exc.data['error'] in ('network_error','service_unavailable','storage_unavailable'):
                return self.recover(rid)
            exc.data['request_id']=rid
            with closing(sqlite3.connect(self.journal)) as db,db:
                state='deferred' if exc.data['error'] in PRE_ADMISSION or exc.data.get('pre_admission') is True else 'rejected'
                exc.data['pre_admission']=state=='deferred'
                db.execute("UPDATE requests SET state=? WHERE rid=? AND state='sending' AND job IS NULL",(state,rid))
            raise
        return self._remember(rid,result)
