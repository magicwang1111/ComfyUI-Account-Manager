"""The 114 TLS endpoint has no forwarding proxies. Only explicit paths reach a workspace."""
import asyncio
from functools import lru_cache
import hashlib
import io
import zipfile
import os
from pathlib import Path
from collections import OrderedDict
import time
import json
import re
import sqlite3
import uuid

import aiohttp
from aiohttp import web

from . import canvas_accounts, canvas_business, canvas_114, canvas_media, employee_jobs as jobs, employee_nodes as nodes
from .pool_gateway import SOCKET
from . import employee_limits
from .security import Denied, employee

GET = {'/am/api/me':'me', '/am/api/capabilities':'me', '/am/uploads/limits':'upload',
       '/object_info':'nodes', '/api/jobs':'history', '/am/api/uploads':'view', '/view':'view'}
POST = {'/am/api/validate':'validate', '/am/api/prompt':'submit', '/upload/image':'upload',
        '/upload/video':'upload', '/upload/audio':'upload','/upload/mask':'upload'}
UUID = r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}'
MAC_PACKAGE = Path(__file__).resolve().parents[1]/'client/comfy-am-mac.zip'
WINDOWS_PACKAGE = Path(__file__).resolve().parents[1]/'client/comfy-am.zip'
WEB_PACKAGES = {'/am/employee/tool':'windows', '/am/employee/mac':'mac'}
CLIENT_ROUTES = {'/am/api/client/windows':'windows', '/am/api/client/mac':'mac',
                 '/am/api/client/mac_python':'mac_python'}
MESSAGES = {
    'api_global_queue_full':'全机 API 排队已满，请稍后再试。',
    'api_resource_monitor_unavailable':'资源保护服务暂时不可用，请稍后核对原请求。',
    'maintenance_paused':'系统正在更新，本次新订单未受理。已提交的任务会继续处理，请在维护结束后再提交。',
    'windows_unavailable':'Windows 免安装版暂不可用，请稍后再试。',
    'mac_python_unavailable':'Mac Python 工具包暂不可用，请联系管理员核对发布文件。',
    'mac_unavailable':'Mac 免安装版暂不可用，请稍后再试。',
    'api_ip_denied':'当前网络 IP 与 API 授权时绑定的 IP 不一致，已拒绝访问。请联系管理员重置授权。',
    'api_device_unverified':'当前设备缺少受管设备证明，请联系管理员核实证书。',
    'api_device_denied':'请使用登记时的设备证书。如已换机，请联系管理员重置授权。',
    'device_unapproved':'设备未登记、已过期或已撤销。', 'api_ineligible':'API 未开放，请联系管理员开通使用资格。',
    'uploads_limit':'同时上传的文件过多，请稍后再试。','streams_limit':'同时下载的媒体过多，请稍后再试。',
    'invalid_api_key':'本机授权无效。', 'api_key_revoked':'本机授权已撤销。', 'api_scope_denied':'此入口或操作未授权。',
    'api_prompt_paused':'管理员已暂停新增 API 提交。', 'PROGRAMMATIC_API_DISABLED':'程序访问已关闭。',
    'account_restricted':'账号已停用或受限。','activation_required':'请先在员工页面申请并完成本机激活。',
    'activation_expired':'初始化已过期，请重新验证动态码。','mfa_required':'请先登录并完成谷歌身份验证器绑定。',
    'invalid_request':'请求格式不正确，请检查输入。','invalid_request_id':'业务请求编号格式错误。',
    'request_not_found':'未找到该账号的请求，请核对编号，勿自动重发。', 'api_inflight_limit':'在途任务已达上限，请等待已有任务完成。',
    'idempotency_conflict':'该请求编号已用于不同内容，请核对原任务。','storage_unavailable':'存储暂不可用，请先核对原请求。',
    'cancel_unsafe':'仅能取消尚未执行的排队任务。已提交外部服务的任务无法保证取消。',
    'service_unavailable':'服务暂不可用，请按原编号核对。','not_found':'未找到该记录。',
    'source_denied':'无法验证请求来源或当前网络未获准。', 'request_rate':'请求过于频繁，请稍后再试。',
    'media_request_failed':'请检查素材格式、大小、工作区和文件引用。', 'image_dimensions':'图片尺寸超出解码限制。',
    'invalid_media':'素材格式、编码、大小、时长或遮罩参数未通过检查。',
    'too_large':'文件或请求体过大。','workflow_validation_failed':'工作流校验失败，请核对节点参数。',
    'queue_full':'队列已满，本次编号已记录为拒绝。请核对后再发起新请求。','canvas_format':'请在画布中导出 API Format。'}


def error(reason, status, **fields):
    if reason.startswith('MFA '):
        reason = 'request_rate'
    return web.json_response(dict(error=reason, message=MESSAGES.get(reason,'操作未完成，请核对授权和请求。'),
                                  retryable=status==429 and reason!='queue_full', **fields), status=status,
                             headers={'Cache-Control':'no-store', **({'Retry-After':'10'} if status==429 else {})})


def scope(method, path):
    if method=='GET':
        if re.fullmatch('/object_info/[^/]+',path):
            return 'nodes'
        if re.fullmatch('(/api/jobs/|/history/)'+UUID,path) or re.fullmatch('/am/api/requests/'+jobs.ID,path):
            return 'history'
        return GET.get(path)
    if method=='POST':
        if re.fullmatch('/am/api/jobs/'+UUID+'/cancel',path):
            return 'cancel'
        return POST.get(path)


def exclusive(request):
    return ('Authorization' in request.headers or request.path.startswith(('/am/api/','/object_info','/history/','/upload/'))
            or request.path=='/prompt')


@lru_cache(maxsize=3)
def checked_package(path, expected, version, platform):
    # One verified artifact per platform. Never cache a personalized response.
    data = path.read_bytes()
    if not data or hashlib.sha256(data).hexdigest()!=expected:
        raise Denied(platform+'_unavailable',503)
    if platform=='mac_python':
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                if not {'__main__.py','comfy_am/mac_keychain.py','comfy_am/cli.py'}.issubset(archive.namelist()):
                    raise Denied('mac_python_unavailable',503)
        except zipfile.BadZipFile:
            raise Denied('mac_python_unavailable',503) from None
    return data


def package_digest(platform):
    value = os.environ.get('AM114_'+platform.upper()+'_SHA256','')
    return value if re.fullmatch('[0-9a-f]{64}',value) else None


def client_package(platform):
    expected = package_digest(platform)
    path = {'windows':WINDOWS_PACKAGE,'mac':MAC_PACKAGE,'mac_python':WINDOWS_PACKAGE}[platform]
    if expected:
        try:
            stat = path.stat()
            return checked_package(path,expected,(stat.st_ino,stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns),platform)
        except OSError:
            pass
    raise Denied(platform+'_unavailable',503)


async def web_download(request, auth, sid, uid):
    if request.method!='GET' or request.query_string:
        raise Denied('invalid_request',400)
    platform = WEB_PACKAGES[request.path]
    await asyncio.to_thread(employee.portal,auth,request['security'],sid,uid,platform+'_download')
    filename = 'comfy-am-mac.zip' if platform=='mac' else 'comfy-am.zip'
    return web.Response(body=await asyncio.to_thread(client_package,platform),content_type='application/zip',
                        headers={'Content-Disposition':'attachment; filename='+filename,'Cache-Control':'no-store'})


async def portal(request, auth, sid, uid, limits=None):
    if request.query_string:
        raise Denied('invalid_request',400)
    data = {}
    if request.method=='POST':
        if request.content_type!='application/json' or not 0 < (request.content_length or 0) <= 256:
            raise Denied('invalid_request',400)
        data = await request.json()
        if not isinstance(data,dict) or set(data) not in ({'action'},{'action','otp'}):
            raise Denied('invalid_request',400)
    elif request.method!='GET':
        raise Denied('invalid_request',400)
    if data.get('action') in ('apply_mac','apply_mac_python','apply_windows'):
        await asyncio.to_thread(client_package,data['action'][6:])
        data['action']='apply'
    elif data.get('action') in ('mac_download','windows_download'):
        raise Denied('invalid_request',400)
    result = await asyncio.to_thread(employee.portal,auth,request['security'],sid,uid,**data)
    # Python edition is an explicit deployment choice. Never infer it from a broken signed archive.
    if result.get('eligible') and result.get('verified') and package_digest('mac_python'):
        result['mac_python'] = True
        result['certificate'] = request['security']['certificate']
    if (result.get('state') in ('inactive','expired') and result['eligible'] and result['enabled']
            and result['verified'] and result['device_match']):
        # Use the same cached digest check as download. Recheck on application before consuming OTP.
        result['client_available'] = {}
        for platform in CLIENT_ROUTES.values():
            try:
                await asyncio.to_thread(client_package, platform)
            except Denied:
                result['client_available'][platform] = False
            else:
                result['client_available'][platform] = True
    if result.get('state') in ('pending','active') and result.get('device_match'):
        if limits:
            try:
                status = await limits.call('status',uid)
                result['submit'] = result['submit'] and status['submit']
            except Denied as exc:
                result.update(submit=False,resource_error=exc.reason)
        result['client_sha256'] = {os_name:package_digest(os_name) for os_name in CLIENT_ROUTES.values()}
    return web.json_response(result,status=result.pop('status',200))


async def definition(sock, workspace):
    async with canvas_114.worker_session(sock,workspace) as session:
        async with session.get('http://localhost/api/object_info',allow_redirects=False) as response:
            if response.status!=200:
                raise Denied('service_unavailable',503)
            return await response.json()


class Definitions:
    """One short-lived entry per workspace, bounded across the gateway. Never cache failures."""
    def __init__(self):
        self.entries=OrderedDict()

    async def get(self,sock,workspace,refresh=False):
        key=(sock,workspace)
        now=time.monotonic()
        entry=self.entries.get(key)
        if not entry or entry[0]<=now or refresh:
            task=asyncio.create_task(definition(sock,workspace))
            entry=self.entries[key]=(now+5,task)
            self.entries.move_to_end(key)
            if len(self.entries)>8:
                self.entries.popitem(last=False)
        try:
            return await entry[1]
        except (Exception,asyncio.CancelledError):
            if self.entries.get(key) is entry:
                self.entries.pop(key)
            raise

    def invalidate(self,sock,workspace):
        self.entries.pop((sock,workspace),None)


DEFINITIONS=web.AppKey('employee_definitions', Definitions)


async def cancel(job, uid):
    async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=SOCKET),
                                    timeout=aiohttp.ClientTimeout(total=10)) as session:
        async with session.post('http://localhost/cancel',json=dict(job=job,owner=uid),allow_redirects=False) as r:
            if r.status==409:
                raise Denied('cancel_unsafe',409)
            if r.status!=200 or (await r.json()).get('job')!=job:
                raise Denied('service_unavailable',503)
    return web.json_response(dict(prompt_id=job,state='cancelled'))


NATIVE_MESSAGES = {'required_input_missing':'缺少必填输入。','value_not_in_list':'输入不在可选列表内。',
                   'value_smaller_than_min':'数值低于下限。','value_bigger_than_max':'数值高于上限。',
                   'return_type_mismatch':'连接的输出类型不匹配。','bad_linked_input':'输入连接无效。',
                   'invalid_input_type':'输入类型不匹配。','custom_validation_failed':'节点自定义校验未通过。'}


def native_errors(data, graph):
    # Native error messages can include untrusted input, paths, or plugin tracebacks.
    errors = {}
    for k,row in data.get('node_errors',{}).items():
        if k not in graph or not isinstance(row,dict):
            continue
        items = []
        for e in row.get('errors',[]):
            code = e.get('type','')
            if not isinstance(code,str) or not re.fullmatch('[a-z_]{1,64}',code):
                continue
            field = (e.get('extra_info') or {}).get('input_name')
            items.append(dict(type=code,input=field if isinstance(field,str) else None,message=NATIVE_MESSAGES.get(code,'请检查该节点的输入和连接。')))
        errors[k] = dict(errors=items,class_type=graph[k].get('class_type'))
    return nodes.public(errors)


async def route(request, auth, tracking, uploads, slots):
    path, method, ctx = request.path, request.method, request['security']
    if any(k in request.headers for k in ('Upgrade','Cookie','Origin','X-AM-Web-Grant','Sec-Fetch-Site')):
        raise Denied('api_scope_denied')
    if path == '/am/api/device-check':
        if (method != 'GET' or request.query_string or request.can_read_body or 'Authorization' in request.headers
                or request.headers.getall('X-AM-Install', []) != ['1']):
            raise Denied('api_scope_denied')
        cert = request.transport.get_extra_info('ssl_object').getpeercert(binary_form=True)
        if not cert or hashlib.sha256(cert).hexdigest() != ctx['certificate']:
            raise Denied('api_device_denied')
        uid, policy, asset = await asyncio.to_thread(employee.check_device, auth, ctx)
        request['user_id'] = uid
        auth.store.traffic.acquire(request, {**policy,'mode':'enforce'}, False, 'am/api/device-check')
        # The SHA-1 label is only the existing macOS keychain account name.
        return web.json_response(dict(asset=asset, certificate=ctx['certificate'],
                                      account=hashlib.sha1(cert, usedforsecurity=False).hexdigest().upper()),
                                 headers={'Cache-Control':'no-store'})
    if path in CLIENT_ROUTES:
        if (method!='GET' or request.query_string or request.can_read_body or 'Authorization' in request.headers
                or request.headers.getall('X-AM-Install',[])!=['1']):
            raise Denied('api_scope_denied')
        request['user_id'],policy = await asyncio.to_thread(employee.bootstrap,auth,ctx)
        auth.store.traffic.acquire(request,{**policy,'mode':'enforce'},False,path.lstrip('/'))
        data = await asyncio.to_thread(client_package,CLIENT_ROUTES[path])
        return web.Response(body=data,content_type='application/zip',
                            headers={'Content-Disposition':'attachment; filename=comfy-am.zip'})
    if method=='POST' and path=='/am/api/activate' and not request.query_string and not request.can_read_body:
        if 'Authorization' in request.headers or request.headers.getall('X-AM-Install',[])!=['1']:
            raise Denied('api_scope_denied')
        return web.json_response(await asyncio.to_thread(employee.pickup,auth,ctx))
    capability = scope(method,path)
    limits = getattr(tracking,'limits',None)
    identity,p = await asyncio.to_thread(employee.authorize,auth,ctx,request.headers,capability,
                                       preview=capability=='submit' or bool(limits and capability=='me'))
    uid = request['user_id'] = identity['uid']
    request['employee_identity'] = identity
    auth.store.traffic.acquire(request,{**p,'mode':'enforce'},False,path.lstrip('/'))
    if any(k.lower() in ('key','api_key','token','authorization') for k in request.query):
        raise Denied('invalid_request',400)
    lease = None
    if limits and capability!='submit':
        lease = await limits.admit(request,employee_limits.channel(path))
        if capability=='me':
            identity,p = await asyncio.to_thread(employee.authorize,auth,ctx,request.headers,capability)
        identity['submit'] = identity['submit'] and lease.grant['submit']
    if path=='/am/api/me':
        return web.json_response(identity)
    if path=='/am/api/capabilities':
        if lease:
            p = dict(p,web_upload=p['web_upload'] and lease.grant['permissions']['upload'],
                     web_view=p['web_view'] and lease.grant['permissions']['download'])
        return web.json_response(dict(submit=identity['submit'],inflight=p['employee_inflight'],
            validation='static',idempotency=True,intervals=lease.grant['intervals'] if lease else {},media=['image','audio','video'],mask=p['web_upload'] and p['web_view'],
            upload=p['web_upload'],view=p['web_view'],history=p['web_history'],cancel='fresh_queued_only'))
    if path.startswith('/am/api/requests/'):
        return web.json_response(await asyncio.to_thread(jobs.lookup,tracking.path,uid,path.split('/')[-1]))
    if capability=='cancel':
        return await cancel(path.split('/')[-2],uid)
    if path=='/am/uploads/limits':
        if lease:
            return web.json_response(dict(lease.grant['limits'],audio=canvas_media.MAX_FILE,
                                          pixels=min(4096**2,lease.grant['pixels'])))
        return web.json_response(dict(image=canvas_media.MAX_FILE,video=canvas_media.MAX_FILE,
                                      audio=canvas_media.MAX_FILE,pixels=4096**2))
    slot, workspace = await asyncio.to_thread(canvas_accounts.account,uid,slots=slots)
    sock = f'/run/am114-canvas-{slot}/editor.sock'
    if capability=='nodes':
        single = path[len('/object_info/'):]
        names = [single] if single else request.query.getall('class_type',[])
        info = await request.app[DEFINITIONS].get(sock,workspace,request.query.get('refresh')=='1')
        data,version = await asyncio.to_thread(nodes.catalog,info,names,request.query.get('brief')=='1',request.query.get('q',''))
        if single and not data:
            raise Denied('not_found',404)
        headers = {'ETag':'"'+version+'"','X-AM-Definition-Version':version}
        if request.headers.get('If-None-Match')==headers['ETag']:
            return web.Response(status=304,headers=headers)
        return web.json_response(data,headers=headers)
    target = {'/am/api/prompt':'/api/prompt','/am/api/validate':'/api/media-input/preflight',
              '/am/api/uploads':'/internal/files/input'}.get(path,path)
    if path.startswith(('/history/','/upload/')):
        target = '/api'+path
    # Internal URL chosen from the allowlist. dispatch constructs a new request without TLS or cookie headers.
    worker = request.clone(rel_url=request.rel_url.with_path(target).with_query(request.query))
    async def send():
        return await canvas_114.dispatch(worker,sock,p,None,business=True,workspace=workspace)
    if capability in ('submit','validate'):
        if request.content_type!='application/json' or not request.content_length or request.content_length>4<<20:
            raise Denied('invalid_request',400)
        raw = await worker.json()
        if isinstance(raw,dict) and isinstance(raw.get('nodes'),list):
            raise Denied('canvas_format',400)
        body = canvas_business.clean_prompt(raw)
        if capability=='validate':
            data = await asyncio.to_thread(nodes.validate,body,await definition(sock,workspace))
            if p['web_submit']:
                checked = await send()
                if checked.status==200 and json.loads(checked.body)!={'checked':True}:
                    raise Denied('service_unavailable',503)
                if checked.status!=200:
                    if checked.status>=500:
                        raise Denied('service_unavailable',503)
                    detail = json.loads(checked.body)
                    data.update(valid=False,node_errors=detail.get('node_errors',{}))
                    data['errors'].append(dict(code=detail['error']['type'],message=detail['error']['message']))
            else:
                data.update(valid=False,permission=False)
            return web.json_response(nodes.public(data))
        values = request.headers.getall('Idempotency-Key',[])
        if len(values)>1:
            raise Denied('invalid_request_id',400)
        rid = values[0] if values else uuid.uuid4().hex
        jobs.check_id(rid)
        digest=await asyncio.to_thread(jobs.content_digest,raw)
        def admit(current,policy):
            if current['uid']!=uid:
                raise Denied('api_device_denied')
            return jobs.reserve(tracking.path,current,slot,rid,raw,policy['employee_inflight'],digest=digest)
        def commit():
            return employee.authorize(auth,ctx,request.headers,'submit',reserve=admit)
        if limits:
            job,fresh=await limits.reserve(request,tracking,rid,digest,p['employee_inflight'],commit)
            if fresh:
                request['resource_lease'].audit.update(prompt_id=job,nodes=len(body['prompt']))
        else:
            job,fresh=await asyncio.to_thread(commit)
        if not fresh:
            result = await asyncio.to_thread(jobs.lookup,tracking.path,uid,rid)
            if result['state']=='queue_full':
                return error('queue_full',429,request_id=rid)
            if result['state']=='rejected':
                return error('workflow_validation_failed',400,request_id=rid)
            return web.json_response(result,status=200 if result['prompt_id'] else 202)
        worker['employee_reservation'] = job
        reply = await tracking.submit(worker,uid,slot,send)
        if reply.status!=200:
            if reply.status>=500:
                return error('service_unavailable',503,request_id=rid,state='reconciliation_required')
            if reply.status==429:
                return error('queue_full',429,request_id=rid)
            return error('workflow_validation_failed',400,request_id=rid,stage='validation',
                         node_errors=nodes.public(json.loads(reply.body).get('node_errors',{})))
        return web.json_response(dict(nodes.public(json.loads(reply.body)),request_id=rid))
    if capability=='upload' and uploads:
        response = await uploads.observe(worker,uid,identity['username'],slot,send)
    else:
        response = await send()
    if response.prepared:
        return response
    if capability=='upload' and response.status==200:
        request.app[DEFINITIONS].invalidate(sock,workspace)
    data = json.loads(response.body)
    if response.status>=400:
        code=data.get('error')
        if capability=='upload':
            code={413:'too_large',429:'uploads_limit',502:'service_unavailable',503:'service_unavailable',
                  504:'service_unavailable'}.get(response.status,code)
            if response.status==400 and code=='media_request_failed':
                code='invalid_media'
        return error(code if isinstance(code,str) and code in MESSAGES else 'media_request_failed',response.status)
    if path.startswith('/api/jobs/'):
        job = path.split('/')[-1]
        rows = await asyncio.to_thread(jobs.find,tracking.path,uid,job=job)
        if rows:
            row = rows[0]
            for name in ('request_id','detail_status','created','started_at','finished_at','wait_round','node_id',
                         'node_type','reason_code','summary','suggestion','error_code','cancellable','elapsed_seconds',
                         'initial_queue_seconds'):
                data[name]=row[name]
            data['prompt_id']=job
            if data.get('status') in ('completed','failed','cancelled'):
                data.update(detail_status=data['status'],cancellable=False)
            elif data['detail_status'] in ('accepted','handoff') and data.get('status'):
                data['detail_status']=data['status']
            data['reconciliation_required']=jobs.reconciliation(data['detail_status'],row['error_code'])
    return web.json_response(nodes.public(data))


async def guarded(request, auth, tracking, uploads, slots):
    status=500
    try:
        response=await _guarded(request,auth,tracking,uploads,slots)
        status=response.status
        return response
    finally:
        lease=request.get('resource_lease')
        if lease:
            await lease.close(status)


async def _guarded(request, auth, tracking, uploads, slots):
    response=None
    try:
        response=await route(request,auth,tracking,uploads,slots)
        if response.status<400 or response.prepared:
            return response
        status=response.status
        try:
            reason=json.loads(response.body)['error']
            if not isinstance(reason,str):
                raise ValueError
        except (ValueError,KeyError,TypeError):
            response=None
            raise Denied('service_unavailable',503) from None
    except employee_limits.Refusal as exc:
        reason,status=exc.reason,exc.status
        response=web.json_response(dict(error=reason,message=exc.message,retryable=exc.delay>0,
                                        retry_after=exc.delay,pre_admission=request.path=='/am/api/prompt'),status=status,
            headers={'Cache-Control':'no-store',**({'Retry-After':str(exc.delay)} if exc.delay else {})})
    except Denied as exc:
        reason,status = exc.reason,exc.status
    except web.HTTPException as exc:
        status=exc.status
        reason={502:'service_unavailable',503:'service_unavailable',504:'service_unavailable',404:'not_found',413:'too_large',403:'api_scope_denied'}.get(status,'invalid_request')
    except (ValueError,TypeError,KeyError,RecursionError,OverflowError):
        reason,status='invalid_request',400
    except (aiohttp.ClientError,OSError,sqlite3.Error,asyncio.TimeoutError):
        reason,status='service_unavailable',503
    def log():
        with auth.store.db(True) as db:
            auth.store.log(db,request['security'],'employee_denied',request['security'].get('staff_name',''),reason)
    await asyncio.to_thread(log)
    return response if response is not None else error(reason,status)
