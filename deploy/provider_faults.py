"""Fixed transport diagnostics. Never forward exception strings or request metadata."""
import re
import socket
import ssl
import subprocess

# These exit codes must remain stable across independent provider and worker updates.
CODES = {
    'klingrefs': (90, '可灵 4.5 参考图与提示词不匹配，请用 @image_1 至 @image_9 逐一引用已连接的图片'),
    'klingframe': (91, '可灵 4.5 每个输入只支持一张图，宽高至少 300 像素，宽高比须在 0.4 至 2.5 之间'),
    'klingprompt': (92, '可灵 4.5 需要提示词，英文最多 52000 字符，非英文最多 22000 字符，混合按比例计算'),
    'seededit': (93, 'Seedance 编辑和延长模式须将 ratio 设为 adaptive，编辑模式还须将 duration 设为 -1'),
    'imagecount': (94, '输出数量或并发数须为正整数，请检查 n、max_images 和 parallel_requests'),
    'agentprompt': (95, '请填写智能体提示词 prompt'),
    'asraudio': (96, '视频中没有音轨，请使用包含声音的视频'),
    'arkratio': (64, '视频编辑或延长要求自适应比例。请把 ratio 设为 adaptive，核对提示词和任务类型。'),
    'arkmode': (65, '提示词与所选视频任务类型不匹配。请核对 reference、edit、extend 和提示词中的操作。'),
    'arkface': (66, '方舟拒绝了人像素材。请检查人像授权和素材库状态。'),
    'arkreview': (67, '方舟内容审核未通过。请检查提示词和参考素材是否符合平台要求。'),
    'arkasset': (68, '方舟未找到引用素材。请检查素材所属项目及素材状态。'),
    'arklimit': (69, '方舟输入超出限制。请核对模型允许的参考数量、大小与总时长。'),
    'arkformat': (70, '方舟不支持当前输入或设置。请核对所选模型、输入格式与输出规格。'),
    'arkparam': (71, '方舟参数校验失败。请核对节点参数，管理员可按任务编号查询错误码和参数。'),
    'arkref': (72, '参考素材处理失败。请检查素材状态、项目及授权。'),
    'arkcreate': (73, '方舟创建任务时发生异常，受理状态不明。'),
    'arkpoll': (74, '方舟已受理，后续处理失败。请先让管理员查询原厂任务状态，避免重复提交。'),
    'imm': (56, 'IMM 人脸脱敏尚未开通，请使用本地人脸遮挡'),
    'ims': (57, 'IMS 云端擦除未接入，可选择 blur 本地模糊或 none 透传'),
    'history': (58, '可灵工作区历史查询失败，请检查筛选条件'),
    'segments': (61, '请按顺序提供【第1段提示词】和【第2段提示词】，每段正文不能为空'),
    'noaudio': (63, '视频没有音轨，已在上传前停止，请换用含声音的视频'),
    'merge': (62, '合并失败，请检查同一任务内两个预览节点的视频输出和时长'),
    'reference': (59, '请检查每个角色的正面、背面、人脸各一张及额外图片标签和总数'),
    'capability': (60, '当前服务不支持所选功能或输入，请核对节点说明'),
    'wantotal': (75, '参考视频与生成时长之和超过 30 秒。缩短参考视频或调低 duration'),
    'refvideo': (76, '参考视频时长超限。每段至少 2 秒，Wan 总计最多 15 秒，HappyWan 最多 45 秒'),
    'refaudio': (77, '参考音频时长超限。每段至少 2 秒，Wan 总计最多 15 秒，HappyWan 最多 45 秒'),
    'refimages': (78, '参考图片数量超限。减少参考图片，注意批次内的图片也计入总数'),
    'promptlimit': (79, '提示词长度超限。将提示词缩短至 20000 字以内'),
    'happyedit': (80, 'HappyWan 编辑或延长参数不符合要求。请连接参考视频，设置 ratio 为 adaptive，编辑模式还须将 duration 设为 -1'),
    'wanmissing': (81, '缺少参考素材。请连接参考图片、视频或音频'),
    'wanres': (82, '当前模型不支持该分辨率。请更换分辨率或模型版本'),
    'tensorlimit': (97, '输入张量超过传输上限。请减少批次或降低分辨率'),
    'localmedia': (83, '输入素材未能通过本地检查。请核对格式、文件大小、编码和节点连接'),
    'localparam': (84, '节点参数无效。请检查必填输入、参数范围及素材连接'),
    'localfile': (85, '找不到输入文件。请重新选择或上传素材'),
    'localerror': (86, '本地节点执行失败。请核对节点输入，若仍失败请提供任务编号'),
    'persist': (87, '生成结果保存失败。请管理员检查磁盘和文件权限，优先恢复已有结果'),
    'unconfirmed': (88, '未能确认生成请求是否已受理。请管理员核对原任务状态'),
    'received': (89, '服务已返回结果，但传输或保存失败。请管理员先尝试恢复结果'),
    'unknown': (40, '执行失败，暂时无法确定原因'),
    'dns': (41, '服务域名解析失败'),
    'tls': (42, '与服务的安全连接失败'),
    'network': (43, '服务连接失败'),
    'timeout': (44, '服务请求超时'),
    'auth': (45, '接口认证失败，请管理员核对服务配置'),
    'permission': (46, '服务拒绝访问，请管理员核对模型和接口权限'),
    'quota': (47, '服务额度不足，请联系管理员'),
    'rate': (48, '服务请求过于频繁'),
    'request': (49, '请求未通过校验，请检查节点参数'),
    'media': (50, '素材处理失败，请检查格式、大小和时长'),
    'response': (51, '服务返回异常'),
    'result': (52, '生成结果未能取回，请管理员核对原任务'),
    'upload': (53, '素材上传失败，请管理员核对上传服务和存储权限'),
    'setup': (54, '生成服务初始化失败，请管理员检查插件和服务配置'),
    'editduration': (55, 'Seedance 视频编辑须设置 duration=-1、ratio=adaptive，使用 4–30 秒的输入视频。若要指定生成时长，请选择 reference 模式'),
}
EXITS = {entry[0]: code for code, entry in CODES.items()}
HTTP = {400:'request', 401:'auth', 402:'quota', 403:'permission', 408:'timeout', 413:'media',
        415:'media', 422:'request', 429:'rate', 504:'timeout'}


def checked(value):
    return value if type(value) is str and value in CODES else 'unknown'


class Failure(ValueError):
    def __init__(self, message, code):
        super().__init__(message)
        self.code = checked(code)


def seedance_constraint(payload):
    """Project only a recognized Ark task constraint, never the provider text."""
    error = payload.get('error') if isinstance(payload, dict) else None
    if not isinstance(error, dict) or error.get('code') != 'InvalidParameter.TaskTypeConstraint':
        return None
    message = error.get('message')
    if isinstance(message, str):
        message = message[:4096].lower()
        if 'video editing' in message and re.search(r'`duration` must be -1(?:[.,;\s]|$)', message):
            return 'editduration'
    return 'request'


def classify(exc, default='unknown'):
    """Use structured fields, including the original cause of wrapped HTTP errors."""
    fallback = checked(default)
    for _ in range(8):
        if exc is None:
            break
        if isinstance(exc, Failure):
            return exc.code
        if isinstance(exc, subprocess.CalledProcessError):
            return EXITS.get(exc.returncode, fallback)
        kind = type(exc).__name__
        if isinstance(exc, socket.gaierror) or kind in ('NameResolutionError','ClientConnectorDNSError'):
            return 'dns'
        if isinstance(exc, ssl.SSLError) or kind in ('SSLError','ClientConnectorCertificateError','ClientConnectorSSLError'):
            return 'tls'
        if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) or kind in (
                'ReadTimeout','WriteTimeout','ConnectTimeout','PoolTimeout','TimeoutException'):
            return 'timeout'
        if isinstance(exc, ConnectionError) or kind in ('ConnectError','ConnectionError','ClientConnectorError',
                                                        'NetworkError','ReadError','WriteError'):
            fallback = 'network'
        status = getattr(exc, 'status_code', None)
        if type(status) is not int:
            status = getattr(getattr(exc, 'response', None), 'status_code', None)
        if (kind == 'VideoAPIError' and type(exc).__module__ == '_am114_provider.api.client'
                and status in (400, 422)):
            return seedance_constraint(getattr(exc, 'payload', None)) or 'request'
        # The native Wan adapter wraps a rejected HTTP response in an OpcError.
        if kind in ('OpcError','OpcSubmissionUncertain','OpcTransientError') and type(exc).__module__.endswith('.opc'):
            matched = re.match(r'^(?:HappyWan|Bailian|OPC) HTTP ([45][0-9]{2}):', str(exc)[:28])
            if matched:
                status = int(matched.group(1))
        if type(status) is int and 400 <= status <= 599:
            return HTTP.get(status, 'response')
        if kind == 'OssError':
            fallback = 'upload'
        if kind == 'OpcTaskError' and getattr(exc, 'terminal', False):
            fallback = 'response'
        exc = exc.__cause__ or exc.__context__
    return fallback


def call(default, message, function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except Exception as exc:
        code = classify(exc, default)
    # Raise outside the except block. Even __context__ must not expose raw diagnostics.
    raise Failure(message, code)


# These classifications describe a single invocation, never every node in a graph.
LOCAL = frozenset(('klingrefs', 'klingframe', 'klingprompt', 'seededit', 'imagecount', 'agentprompt', 'asraudio',
                   'wantotal','refvideo','refaudio','refimages','promptlimit','happyedit',
                   'wanmissing','wanres','tensorlimit','localmedia','localparam','localfile'))


def disposition(code):
    code = checked(code)
    if code in LOCAL:
        return 'validation', 'not_submitted', 'correct_input'
    if code in ('received','persist'):
        return 'delivery', 'result_received', 'recover'
    if code == 'arkpoll':
        return 'polling', 'accepted', 'check_order'
    if code == 'result':
        return 'retrieval', 'unknown', 'recover'
    if code == 'arkcreate':
        return 'request', 'unknown', 'check_order'
    if code in ('editduration','arkratio','arkmode','arkparam'):
        return 'request', 'unknown', 'check_order'
    if code in ('arkreview','arkface','arkasset','arklimit','arkformat','arkref'):
        return 'review', 'unknown', 'check_order'
    if code in ('setup','noaudio','segments','reference','capability','imm','ims','history','merge','localerror'):
        return 'processing', 'unknown', 'inspect'
    return {'upload':'upload', 'media':'media', 'request':'request', 'response':'response',
            'dns':'connection','tls':'connection','network':'connection','timeout':'connection',
            'permission':'access','auth':'access','quota':'access','rate':'access',
            'unconfirmed':'submission'}.get(code,'unknown'), 'unknown', 'check_order'


def public_message(code, details=None):
    code = checked(code)
    text = CODES[code][1].rstrip('。') + '。'
    if details:
        actual, limit = details['actual'], details['limit']
        if code == 'tensorlimit':
            prefix = '输入张量'
            if 'count' in details:
                prefix = f"{details['count']} 张 {details['width']}×{details['height']} 图片合批后"
            text = (f'{prefix}约 {actual/1024:.2f} MiB，超过 {limit//1024} MiB 上限。'
                    '请减少批次或降低分辨率。')
        elif code == 'wantotal':
            output = details['output']
            alternative = f'，或将参考视频裁至 {30-output} 秒以内' if output <= 28 else ''
            text = (f'参考视频 {actual/1000:g} 秒 + 生成 {output} 秒 = {actual/1000+output:g} 秒，超过 30 秒。'
                    f'请将 duration 调至 {(limit-actual)//1000} 秒以内{alternative}。')
        elif code in ('refvideo','refaudio'):
            text += f'本次测得 {actual/1000:g} 秒，允许 2 至 {limit//1000} 秒。'
        elif code=='refimages' and limit==1:
            text = f'HappyWan 每个图片输入仅支持 1 张图，当前单个输入有 {actual} 张。请拆分后分别连接。'
        elif code in ('refimages','promptlimit'):
            text += f'当前 {actual}，上限 {limit}。'
    stage, status, action = disposition(code)
    if status == 'not_submitted':
        text += '本次节点调用未提交生成请求。'
    elif action in ('check_order','recover') and '避免重复提交' not in text:
        text += '请先核对原任务，避免重复提交。'
    return f'[AM114:{code}] {text}'


def preflight(name, params, durations):
    """Only deterministic native constraints on resolved inputs. Unknown lengths defer to the plugin."""
    prompt = params.get('prompt')
    if name == 'ComfyUI-LLM Bailian ASR' and durations.get(('audio',id(params.get('video')))) is False:
        return 'asraudio', {}
    if name in ('ComfyUI-GPT-image Edit','ComfyUI-Seedream 5.0 Lite') or name.startswith('ComfyUI-Nanobanana '):
        if any(type(params.get(k)) is int and params[k]<1 for k in ('parallel_requests','max_images','n')):
            return 'imagecount', {}
    if name in ('ComfyUI-LLM Qwen Agent','ComfyUI-LLM Agent SDK') and type(prompt) is str and not prompt.strip():
        return 'agentprompt', {}
    if name == 'ComfyUI-Seedance 2.5 Omni-to-Video' and params.get('omni_reference_task_type') in ('edit','extend'):
        editing = params['omni_reference_task_type']=='edit'
        if (editing and 'duration' in params and str(params['duration'])!='-1') or ('ratio' in params and params['ratio']!='adaptive'):
            return 'seededit', {}
    if name.startswith('Comfyui-Kling-Wrapper Kling 4.5 ') and name.endswith(('Image2Video','Text2Video','Reference2Video')):
        if type(prompt) is str:
            english = sum(c.isascii() for c in prompt)
            if not prompt.strip() or english*22 + (len(prompt)-english)*52 > 52000*22:
                return 'klingprompt', {}
            if name.endswith('Reference2Video'):
                refs = {k for k,v in params.items() if re.fullmatch('image_[1-9]',k) and v is not None}
                if not refs or refs != set(re.findall(r'@(image_[0-9]+)(?![a-zA-Z0-9_])',prompt)):
                    return 'klingrefs', {}
        for key, value in params.items():
            if re.fullmatch('image_[1-9]|first_frame|last_frame', key) and len(getattr(value,'shape',())) == 4:
                batch,h,w,_ = value.shape
                if batch!=1 or min(h,w)<300 or not 0.4<=w/h<=2.5:
                    return 'klingframe', {}
    happy = name == 'HappyWan Preview Reference To Video'
    if not happy and name != 'Wan 3.0 API Reference To Video':
        return
    def items(kind):
        prefix = ('' if happy else 'reference_') + kind + '_'
        return [v for k,v in params.items() if k.startswith(prefix) and k[len(prefix):].isdigit() and v is not None]
    images = items('image') if happy else [params.get('reference_images')]
    batches = [int(x.shape[0]) for x in images if x is not None and len(getattr(x,'shape',())) == 4]
    if happy and max(batches, default=0)>1:
        return 'refimages', dict(actual=max(batches),limit=1)
    count = sum(batches)
    maximum = 50 if happy else 10
    if count > maximum:
        return 'refimages', dict(actual=count, limit=maximum)
    prompt = params.get('prompt')
    if type(prompt) is str and len(prompt)>20000:
        return 'promptlimit', dict(actual=len(prompt), limit=20000)
    videos, audios = items('video'), items('audio')
    if params.get('resolution') not in (None,'480P','720P','1080P'):
        return 'wanres', {}
    output = params.get('duration')
    if type(output) is str and re.fullmatch('-?[0-9]{1,2}',output):
        output = int(output)
    if type(output) is int and output != -1 and not 2<=output<=(45 if happy else 30):
        return 'localparam', {}
    if happy and params.get('reference_task_type') in ('edit','extend'):
        if not videos or params.get('ratio') != 'adaptive' or (params['reference_task_type']=='edit' and output != -1):
            return 'happyedit', {}
    if 'duration' in params and 'resolution' in params and not (any(x is not None for x in images) or videos or audios or params.get('reference_file_url') or params.get('reference_link_url')):
        return 'wanmissing', {}
    limit = 45 if happy else 15
    seconds = [durations.get(id(x)) for x in videos]
    audio = [x['waveform'].shape[-1]/x['sample_rate'] for x in audios if type(x) is dict and x.get('sample_rate') and hasattr(x.get('waveform'),'shape')]
    import math
    for code, lengths in [('refvideo',seconds), ('refaudio',audio)]:
        measured = [v for v in lengths if v is not None and v>0 and math.isfinite(v)]
        bad = next((v for v in measured if v < 2), sum(measured))
        if measured and (bad < 2 or bad > limit):
            return code, dict(actual=math.floor(bad*1000) if bad<2 else math.ceil(bad*1000), limit=limit*1000)
    if not happy and seconds and all(t and t>0 for t in seconds) and type(output) is int and 2<=output<=30:
        total = sum(seconds)
        if total + output > 30:
            return 'wantotal', dict(actual=math.ceil(total*1000),limit=30000,output=output)
