"""Fixed transport diagnostics. Never forward exception strings or request metadata."""
import re
import socket
import ssl
import subprocess

# These exit codes must remain stable across independent provider and worker updates.
CODES = {
    'arkratio': (64, '视频编辑或延长要求自适应比例。请把 ratio 设为 adaptive，核对提示词和任务类型。'),
    'arkmode': (65, '提示词与所选视频任务类型不匹配。请核对 reference、edit、extend 和提示词中的操作。'),
    'arkface': (66, '方舟拒绝了人像素材。请检查人像授权和素材库状态。'),
    'arkreview': (67, '方舟内容审核未通过。请检查提示词和参考素材是否符合平台要求。'),
    'arkasset': (68, '方舟未找到引用素材。请检查素材所属项目及素材状态。'),
    'arklimit': (69, '方舟输入超出限制。请核对模型允许的参考数量、大小与总时长。'),
    'arkformat': (70, '方舟不支持当前输入或设置。请核对所选模型、输入格式与输出规格。'),
    'arkparam': (71, '方舟参数校验失败。请核对节点参数，管理员可按任务编号查询错误码和参数。'),
    'arkref': (72, '参考素材处理失败。请检查素材状态、项目及授权。'),
    'arkcreate': (73, '方舟创建视频任务请求被拒绝。请联系管理员核对创建阶段的错误码。'),
    'arkpoll': (74, '方舟已受理，后续处理失败。请先让管理员查询原厂任务状态，避免重复提交。'),
    'imm': (56, 'IMM 人脸脱敏尚未开通，请使用本地人脸遮挡'),
    'ims': (57, 'IMS 云端擦除未接入，可选择 blur 本地模糊或 none 透传'),
    'history': (58, '可灵工作区历史查询失败，请检查筛选条件'),
    'segments': (61, '请按顺序提供【第1段提示词】和【第2段提示词】，每段正文不能为空'),
    'noaudio': (63, '视频没有音轨，已在上传前停止，请换用含声音的视频'),
    'merge': (62, '合并失败，请检查同一任务内两个预览节点的视频输出和时长'),
    'reference': (59, '请检查每个角色的正面、背面、人脸各一张及额外图片标签和总数'),
    'capability': (60, '当前服务不支持所选功能或输入，请核对节点说明'),
    'unknown': (40, '外部服务没有返回可用结果'),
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


def public_message(code):
    code = checked(code)
    return f'[AM114:{code}] {CODES[code][1]}。请先核对任务状态，避免重复提交。'
