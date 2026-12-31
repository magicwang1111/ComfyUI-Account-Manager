"""Metadata-only canvas task accounting for the isolated employee gateway.

The first startup creates and verifies monitor.sqlite3.before-canvas-v1.bak
using SQLite's backup API. For full rollback stop staff AND monitor, retain the
current database and its WAL/SHM together, and restore the backup as a new
monitor.sqlite3 with no old sidecars. For normal code rollback prefer rollback()
with both services stopped: this leaves non-canvas jobs and newer samples intact.
"""
import asyncio
from contextlib import closing, suppress
import json
import logging
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import uuid

import aiohttp
from aiohttp import web

from .diagnostics import NODE_TYPES, diagnose, safe_node
from .store import Store, monitor_connection

LOG = logging.getLogger(__name__)
TERMINAL = ('completed','cancelled','failed')
BATCH = 64

# The monitor never imports employee plugins. Validate the worker's projection
# independently before admitting diagnostic fields to the persistent index.
CANVAS_NODES = NODE_TYPES | {
    'LoadVideo', 'SaveVideo', 'LoadAudio', 'SaveAudio', 'PreviewAudio', 'PreviewImage',
    'ImagePass', 'EmptyImage', 'ImageBatch', 'ImageScale', 'ImageInvert', 'ImageFlip',
    'ImageCrop', 'ImageRotate', 'VHS_LoadVideo', 'Load Image Batch', 'MediaInput.Files',
    'MediaInput.PickImage', 'MediaInput.PickAudio', 'MediaInput.PickVideo', 'MediaInput.Merge',
    'ComfyUI-GPT-image Edit', 'MiniMaxTextToSpeech', 'Wan 3.0 API Preview Video',
    'ComfyUI-LLM Qwen Agent', 'ComfyUI-LLM Qwen Bailian', 'ComfyUI-LLM Bailian ASR',
    'ComfyUI-LLM Qwen', 'ComfyUI-LLM Claude', 'ComfyUI-LLM Gemini', 'ComfyUI-LLM DeepSeek',
    'ComfyUI-LLM GPT', 'ComfyUI-LLM Timestamp Concat', 'ComfyUI-LLM Split Segments',
    'ComfyUI-LLM Video Info', 'ComfyUI-LLM Video Output', 'ComfyUI-LLM Concat Video Files',
    'ComfyUI-Nanobanana Nano Banana 2', 'ComfyUI-Nanobanana Nano Banana 2.1',
    'ComfyUI-Nanobanana Nano Banana Pro', 'ComfyUI-Seedream 5.0 Flash',
    'ComfyUI-Seedream 5.0 Lite', 'ComfyUI-Seedream 5.0 Pro', 'ComfyUI-Seedream 5.5',
    'ComfyUI-Seedance Create Asset Group', 'ComfyUI-Seedance Upload Asset',
    'ComfyUI-Seedance First-Frame-to-Video', 'ComfyUI-Seedance Multimodal-to-Video',
    'ComfyUI-Seedance Preview Video', 'Comfyui-Kling-Wrapper Preview Video',
    'Comfyui-Kling-Wrapper Image2Video', 'Comfyui-Kling-Wrapper Text2Video',
    'Comfyui-Kling-Wrapper Kling 4.5 Image2Video', 'Comfyui-Kling-Wrapper Kling 4.5 Text2Video',
}
CANVAS_NODES = CANVAS_NODES | {
    'ComfyUI-LLM Agent SDK','ComfyUI-LLM Gemini 4 Agent','QwenImageAPI','GoumeiReferencePack',
    'Video Preprocess Detect Captions','Video Preprocess Mask Faces (IMM)','Video Preprocess Process Captions',
    'Comfyui-Kling-Wrapper Kling 4.5 Reference2Video','Comfyui-Kling-Wrapper Kling Video History',
}
CANVAS_NODES |= {'Comfyui-Kling-Wrapper Kling 4.0 OmniVideo', 'Comfyui-Kling-Wrapper Advanced Element Create',
                 'TencentMPSVideoEnhance','TrimAudioDuration','Comfyui-Kling-Wrapper Kling 4.5 Draft2Video'}
FAILURES = {
    'klingrefs': ('workflow_parameters', '可灵 4.5 参考图与提示词不匹配', '可灵 4.5 参考图与提示词不匹配，请用 @image_1 至 @image_9 逐一引用已连接的图片。'),
    'klingframe': ('workflow_parameters', '可灵 4.5 每个输入只支持一张图', '可灵 4.5 每个输入只支持一张图，宽高至少 300 像素，宽高比须在 0.4 至 2.5 之间。'),
    'klingprompt': ('workflow_parameters', '可灵 4.5 需要提示词', '可灵 4.5 需要提示词，英文最多 52000 字符，非英文最多 22000 字符，混合按比例计算。'),
    'seededit': ('workflow_parameters', 'Seedance 编辑或延长参数不符合要求', '编辑和延长模式须将 ratio 设为 adaptive，编辑模式还须将 duration 设为 -1。'),
    'imagecount': ('workflow_parameters', '输出数量或并发数须为正整数', '输出数量或并发数须为正整数，请检查 n、max_images 和 parallel_requests。'),
    'agentprompt': ('workflow_parameters', '请填写智能体提示词 prompt', '请填写智能体提示词 prompt。'),
    'asraudio': ('workflow_parameters', '视频中没有音轨', '视频中没有音轨，请使用包含声音的视频。'),
    'wantotal': ('workflow_parameters', '参考视频与生成时长之和超过 30 秒', '缩短参考视频或调低 duration。'),
    'refvideo': ('workflow_parameters', '参考视频时长超限', '每段至少 2 秒，Wan 总计最多 15 秒，HappyWan 最多 45 秒。'),
    'refaudio': ('workflow_parameters', '参考音频时长超限', '每段至少 2 秒，Wan 总计最多 15 秒，HappyWan 最多 45 秒。'),
    'refimages': ('workflow_parameters', '参考图片数量超限', '减少参考图片，注意批次内的图片也计入总数。'),
    'promptlimit': ('workflow_parameters', '提示词长度超限', '将提示词缩短至 20000 字以内。'),
    'happyedit': ('workflow_parameters', 'HappyWan 编辑或延长参数不符合要求', '请连接参考视频，设置 ratio 为 adaptive，编辑模式还须将 duration 设为 -1。'),
    'wanmissing': ('workflow_parameters', '缺少参考素材', '请连接参考图片、视频或音频。'),
    'wanres': ('workflow_parameters', '当前模型不支持该分辨率', '请更换分辨率或模型版本。'),
    'tensorlimit': ('workflow_parameters', '输入张量超过传输上限', '请减少批次或降低分辨率。'),
    'localmedia': ('workflow_parameters', '输入素材未能通过本地检查', '请核对格式、文件大小、编码和节点连接。'),
    'localparam': ('workflow_parameters', '节点参数无效', '请检查必填输入、参数范围及素材连接。'),
    'localfile': ('workflow_parameters', '找不到输入文件', '请重新选择或上传素材。'),
    'localerror': ('service_error', '本地节点执行失败', '请核对节点输入，若仍失败请提供任务编号。'),
    'persist': ('service_error', '生成结果保存失败', '请管理员检查磁盘和文件权限，优先恢复已有结果。'),
    'unconfirmed': ('service_error', '未能确认生成请求是否已受理', '请管理员核对原任务状态。'),
    'received': ('service_error', '服务已返回结果，但传输或保存失败', '请管理员先尝试恢复结果。'),
    'arkratio': ('workflow_parameters', '视频编辑或延长要求自适应比例', '请把 ratio 设为 adaptive，核对提示词和任务类型。'),
    'arkmode': ('workflow_parameters', '提示词与所选视频任务类型不匹配', '请核对 reference、edit、extend 和提示词中的操作。'),
    'arkface': ('workflow_parameters', '方舟拒绝了人像素材', '请检查人像授权和素材库状态。'),
    'arkreview': ('workflow_parameters', '方舟内容审核未通过', '请检查提示词和参考素材是否符合平台要求。'),
    'arkasset': ('workflow_parameters', '方舟未找到引用素材', '请检查素材所属项目及素材状态。'),
    'arklimit': ('workflow_parameters', '方舟输入超出限制', '请核对模型允许的参考数量、大小与总时长。'),
    'arkformat': ('workflow_parameters', '方舟不支持当前输入或设置', '请核对所选模型、输入格式与输出规格。'),
    'arkparam': ('workflow_parameters', '方舟参数校验失败', '请核对节点参数，管理员可按任务编号查询错误码和参数。'),
    'arkref': ('workflow_parameters', '参考素材处理失败', '请检查素材状态、项目及授权。'),
    'arkcreate': ('service_error', '方舟创建任务时发生异常，受理状态不明', '请先核对原任务，避免重复提交。'),
    'arkpoll': ('workflow_parameters', '方舟已受理，后续处理失败', '请先让管理员查询原厂任务状态，避免重复提交。'),
    'imm': ('service_error','IMM 人脸脱敏未开通','使用本地人脸遮挡或等待开通 IMM。'),
    'ims': ('service_error','IMS 云端擦除未接入','可选择 blur 本地模糊或 none 透传。'),
    'history': ('service_error','可灵工作区历史查询失败','请检查筛选条件。'),
    'segments': ('service_error','分段提示词格式异常','请检查两段提示词的编号和正文。'),
    'noaudio': ('service_error','视频没有音轨','已在上传前停止，请换用含声音的视频。'),
    'merge': ('service_error','视频拼接失败','请检查同一任务内的两段视频预览和时长。'),
    'reference': ('workflow_parameters','参考图编排校验失败','请核对角色图片、额外标签和总数。'),
    'capability': ('workflow_parameters','暂不支持所选功能','请核对节点可用模式与输入。'),
    'dns': ('connection_failed', '服务域名解析失败', '请管理员检查服务域名及服务器的 DNS 解析。'),
    'tls': ('connection_failed', '无法建立安全连接', '请管理员核对服务端证书链和系统时间。'),
    'network': ('connection_failed', '服务连接失败', '请管理员核对服务可用性和网络出口。'),
    'timeout': ('network_timeout', '服务请求超时', '请先核对服务端是否已受理任务，避免重复提交。'),
    'auth': ('api_auth', '服务接口认证失败', '请管理员核对接口凭据是否有效。'),
    'permission': ('api_auth', '服务拒绝访问', '请管理员核对接口及模型访问权限。'),
    'quota': ('api_quota', '服务额度不足', '请管理员核对服务可用额度。'),
    'rate': ('api_rate_limit', '请求频率受限', '请降低并发，等待限流解除。'),
    'request': ('workflow_parameters', '请求未通过校验', '请检查节点参数、输入格式和模型要求。'),
    'editduration': ('workflow_parameters', 'Seedance 视频编辑要求 duration=-1',
                     '编辑原视频请选择 edit、duration=-1、ratio=adaptive，输入视频须为 4–30 秒。若要指定生成时长，请选择 reference。'),
    'media': ('workflow_parameters', '素材处理失败', '请检查输入素材的格式、大小、时长及节点连接。'),
    'response': ('service_error', '服务响应异常', '请先核对服务端任务状态，避免重复提交。'),
    'result': ('service_error', '未能获取生成结果', '请核对服务端的任务结果和下载状态，避免重复提交。'),
    'upload': ('service_error', '素材上传失败', '请核对素材限制、上传服务及存储权限。'),
    'setup': ('service_error', '生成服务初始化失败', '请管理员检查对应服务的插件加载和配置。'),
    'unknown': ('unknown', '执行失败，原因待核实', '请凭任务 ID 核对节点配置与服务状态，避免重复提交。'),
}


def failure_fields(data):
    node, kind, code = (data.get(k) for k in ('node_id', 'node_type', 'error_code'))
    node = safe_node(node) if type(node) is str and node.isascii() else None
    kind = kind if type(kind) is str and kind in CANVAS_NODES else None
    code = code if type(code) is str and code in FAILURES else 'unknown'
    reason, summary, suggestion = FAILURES[code]
    details = data.get('details')
    if type(details) is dict and code == 'tensorlimit':
        actual, limit, count, w, h, channels = (details.get(k) for k in
            ('actual', 'limit', 'count', 'width', 'height', 'channels'))
        if (all(type(v) is int for v in (actual, limit, count, w, h, channels))
                and 0 < w <= 16384 and 0 < h <= 16384 and channels in (1, 3, 4)
                and 0 < count <= 64000000 and limit < actual <= 100000000
                and limit == (384 if count > 1 and channels in (3, 4) else 256)*1024
                and actual == (count*w*h*channels*4+1023)//1024):
            summary = f'{count} 张 {w}×{h} 图片约 {actual/1024:.2f} MiB，超过 {limit//1024} MiB 上限'
            frame_bytes = w*h*channels*4
            maximum = limit*1024//frame_bytes if frame_bytes <= 256 << 20 else 0
            suggestion = (f'请将此批次减至 {maximum} 张以内，或降低分辨率。' if maximum else '请降低图片分辨率。')
    if type(details) is dict and kind in ('Wan 3.0 API Reference To Video','HappyWan Preview Reference To Video'):
        n, limit, out = (details.get(k) for k in ('actual','limit','output'))
        if type(n) is int and 0<=n<=100000000 and type(limit) is int:
            if (code=='wantotal' and kind.startswith('Wan ') and limit==30000 and 2000<=n<=15000
                    and type(out) is int and 2<=out<=30 and n+1000*out>limit):
                summary += f'（参考 {n/1000:g} 秒 + 生成 {out} 秒 = {n/1000+out:g} 秒）'
                alternative = f'，或将参考视频裁至 {30-out} 秒以内' if out <= 28 else ''
                suggestion = f'将 duration 改为 {(limit-n)//1000} 秒以内{alternative}。'
            elif code in ('refvideo','refaudio') and limit in (15000,45000):
                summary += f'（测得 {n/1000:g} 秒，允许 2 至 {limit//1000} 秒）'
            elif code=='refimages' and limit==1 and kind.startswith('HappyWan ') and n>1:
                summary = f'单个图片输入有 {n} 张，最多 1 张'
                suggestion = '请拆分批次，分别连接每张图片。'
            elif code in ('promptlimit','refimages') and limit in (10,50,20000):
                summary += f'（当前 {n}，上限 {limit}）'
    location = ' '.join(part for part in ('节点' if node or kind else '画布', node, kind) if part)
    return dict(node_id=node, node_type=kind, error_code=code if code != 'unknown' else None,
                reason_code=reason, summary=f'{location} · {summary}', suggestion=suggestion, message_state=None)


def include_canvas(source,path):
    """Join live counts without creating fake scheduler ports or instances."""
    if not Path(path).is_file():
        return
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=.25)) as db:
        db.row_factory=sqlite3.Row
        db.execute('BEGIN')
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='canvas_pending'").fetchone():
            return
        counts=source.get('counts')
        if counts is not None:
            for state,count in db.execute('SELECT status,count(*) FROM jobs WHERE sequence=0 GROUP BY status'):
                counts[state]=counts.get(state,0)+count
        rows=db.execute("""SELECT prompt_id,owner_id,status,submitted_at,started_at,ingress_port,worker_port,
                request_source,wait_round,summary,reason_code FROM jobs WHERE sequence=0
                AND status IN ('running','queued','waiting') ORDER BY submitted_at LIMIT 129""").fetchall()
        if len(rows)>128:
            source['partial']=True
        source['jobs'].extend(dict(row) for row in rows[:128])


def install(path):
    path=Path(path)
    if not path.is_file() or path.is_symlink():
        raise ValueError('Existing monitor index required')
    with closing(sqlite3.connect(path,timeout=4)) as db:
        if db.execute("SELECT value FROM monitor_meta WHERE key='schema_version'").fetchone()!=('1',):
            raise ValueError('Unsupported monitor index')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='canvas_pending'").fetchone():
            return
        if db.execute('SELECT 1 FROM jobs WHERE sequence=0 LIMIT 1').fetchone():
            raise ValueError('Sequence zero already allocated')
        backup=path.with_name(path.name+'.before-canvas-v1.bak')
        # Preserve every prior backup even after a rollback and reinstall.
        if backup.exists():
            backup=path.with_name(backup.name+'.'+uuid.uuid4().hex)
        handle,tmp=tempfile.mkstemp(dir=path.parent,prefix='.canvas-backup-')
        os.close(handle)
        try:
            with closing(sqlite3.connect(tmp)) as out:
                db.backup(out,pages=1024)
                out.execute('PRAGMA journal_mode=DELETE')
                if out.execute('PRAGMA quick_check').fetchall()!=[('ok',)]:
                    raise sqlite3.DatabaseError('Canvas backup failed integrity check')
            os.link(tmp,backup)
        finally:
            os.unlink(tmp)
        db.executescript('''BEGIN IMMEDIATE;
            CREATE TABLE canvas_pending(prompt_id TEXT PRIMARY KEY,owner_id TEXT NOT NULL,
                slot INTEGER NOT NULL CHECK(slot BETWEEN 1 AND 8),submitted REAL NOT NULL,
                due REAL NOT NULL,missing_since REAL);
            CREATE INDEX canvas_due ON canvas_pending(due);
            CREATE INDEX canvas_status ON jobs(status,submitted_at) WHERE sequence=0;
            COMMIT;''')


def rollback(path):
    """Offline selective rollback. Refuse to discard unsettled tasks."""
    with closing(monitor_connection(path)) as db,db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT 1 FROM canvas_pending LIMIT 1').fetchone():
            raise ValueError('Canvas jobs still unresolved')
        db.execute('DELETE FROM jobs WHERE sequence=0')
        db.execute('DROP INDEX canvas_status')
        db.execute('DROP TABLE canvas_pending')


def timestamp(ms,submitted,now):
    if type(ms) is int and int(submitted*1000)<=ms<=int((now+1)*1000):
        return max(submitted,ms/1000)


async def observe(slot,prompt_id):
    connector=aiohttp.UnixConnector(path=f'/run/am114-canvas-{slot}/editor.sock')
    async with aiohttp.ClientSession(connector=connector,timeout=aiohttp.ClientTimeout(total=2),
            auto_decompress=False,cookie_jar=aiohttp.DummyCookieJar()) as client:
        async with client.get('http://localhost/am114/job/'+prompt_id,allow_redirects=False,
                              headers={'Accept-Encoding':'identity'}) as response:
            if (response.status!=200 or response.content_type!='application/json' or
                    not response.content_length or response.content_length>512):
                return None
            data=await response.json()
            if (isinstance(data,dict) and data.get('id')==prompt_id and
                    data.get('status') in (*TERMINAL,'queued','running','waiting','missing')):
                result = {k:data.get(k) for k in ('status','start_ms','end_ms')}
                if result['status'] == 'failed':
                    fields = failure_fields(data)
                    result.update({k:fields[k] for k in ('node_id', 'node_type', 'error_code')})
                return result


class Tracker:
    def __init__(self,path,read=observe):
        self.path=Path(path)
        self.read=read

    def reserve(self,prompt_id,uid,slot):
        now=time.time()
        with closing(monitor_connection(self.path)) as db,db:
            db.execute('PRAGMA synchronous=FULL')
            db.execute('INSERT INTO canvas_pending VALUES(?,?,?,?,?,NULL)',(prompt_id,uid,slot,now,now+5))

    def update(self,prompt_id,data,now):
        with closing(monitor_connection(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            item=db.execute('SELECT * FROM canvas_pending WHERE prompt_id=?',(prompt_id,)).fetchone()
            if not item:
                return
            prior=db.execute('SELECT * FROM jobs WHERE prompt_id=?',(prompt_id,)).fetchone()
            if prior and (prior['sequence']!=0 or prior['owner_id']!=item['owner_id']):
                raise sqlite3.IntegrityError('Task ownership changed')
            state=data.get('status') if data else None
            submitted=item['submitted']
            started=prior['started_at'] if prior else None
            finished=None
            if state=='rejected':
                if not prior:
                    db.execute('DELETE FROM canvas_pending WHERE prompt_id=?',(prompt_id,))
                return
            if state in ('missing',None):
                since=item['missing_since'] or now
                if now-since>86400:
                    if not prior or prior['status']=='worker_lost':
                        db.execute('DELETE FROM canvas_pending WHERE prompt_id=?',(prompt_id,))
                        return
                lost=now-since>=180
                db.execute('UPDATE canvas_pending SET due=?,missing_since=? WHERE prompt_id=?',
                           (now+(60 if lost else 5),since,prompt_id))
                if not prior or not lost or prior['status']=='worker_lost':
                    return
                state='worker_lost'
                # The actual end time is unknown; never report a fabricated duration.
            elif state in TERMINAL:
                started=timestamp(data.get('start_ms'),submitted,now)
                finished=timestamp(data.get('end_ms'),submitted,now)
                if started and finished and finished<started:
                    finished=None
                db.execute('DELETE FROM canvas_pending WHERE prompt_id=?',(prompt_id,))
            elif state in ('queued','running'):
                if state=='queued' and prior and prior['status']=='running':
                    return
                db.execute('UPDATE canvas_pending SET due=?,missing_since=NULL WHERE prompt_id=?',(now+1,prompt_id))
                if prior and prior['status']==state:
                    return
            else:
                return
            details=diagnose(state)
            details['diagnostic_source']=f"canvas.{item['slot']}.status"
            if state=='failed':
                details.update(failure_fields(data))
            elif state=='worker_lost':
                details.update(summary='画布实例连续三分钟未能确认任务状态，结果可能更新。')
            Store.upsert(db,[dict(prompt_id=prompt_id,owner_id=item['owner_id'],sequence=0,status=state,diagnostic=details,
                ingress_port=443,worker_port=None,request_source='web',submitted_at=submitted,
                started_at=started,finished_at=finished)],now)

    async def submit(self,request,uid,slot,send):
        prompt_id = request.get('employee_reservation')
        if not prompt_id:
            prompt_id=str(uuid.uuid4())
            await asyncio.to_thread(self.reserve,prompt_id,uid,slot)
        request['canvas_prompt_id']=prompt_id
        try:
            response=await send()
        except web.HTTPClientError as exc:
            response=exc
        status=None
        if response.status==200:
            data=json.loads(response.body)
            if not isinstance(data,dict) or data.get('prompt_id')!=prompt_id:
                raise web.HTTPBadGateway()
            status='queued'
        elif 400<=response.status<500:
            status='rejected'
        if status:
            try:
                event={'status':status}
                if response.status==429 and request.get('employee_reservation'):
                    event['queue_full']=True
                await asyncio.to_thread(self.update,prompt_id,event,time.time())
            except sqlite3.Error:
                # Reservation survives. A retry of a confirmed POST could duplicate work.
                LOG.warning('Canvas index update deferred')
        if isinstance(response,web.HTTPException):
            raise response
        return response

    def due(self):
        with closing(monitor_connection(self.path)) as db:
            return db.execute('SELECT slot,prompt_id FROM canvas_pending WHERE due<=? ORDER BY due LIMIT ?',
                              (time.time(),BATCH)).fetchall()

    async def poll(self):
        limit=asyncio.Semaphore(8)
        async def one(slot,prompt_id):
            async with limit:
                try:
                    result=await self.read(slot,prompt_id)
                except (aiohttp.ClientError,asyncio.TimeoutError,OSError,ValueError,RecursionError):
                    result=None
                await asyncio.to_thread(self.update,prompt_id,result,time.time())
        await asyncio.gather(*(one(*row) for row in await asyncio.to_thread(self.due)))

    async def run(self,app):
        await asyncio.to_thread(install,self.path)
        async def reconcile():
            while True:
                try:
                    await self.poll()
                except (sqlite3.Error,OSError):
                    LOG.warning('Canvas reconciliation deferred')
                await asyncio.sleep(1)
        task=asyncio.create_task(reconcile())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
