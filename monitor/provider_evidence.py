"""Bounded provider diagnostics shared by capture, scheduler and admin display."""
import re

PROVIDERS = ('kling', 'wan', 'seedance', 'dream', 'llm', 'gpt', 'banana', 'mps', 'las', 'mediakit', 'subtitle', 'speech', 'qimage', 'genimage', 'nano', 'wanvideo', 'ark', 'minih', 'kvideo', 'prep', 'horse')
STATES = {'pending','queued','submitted','processing','running','succeeded','succeed','success',
          'failed','failure','cancelled','canceled','expired','unknown','completed','rejected'}
USAGE = ('input_tokens','output_tokens','completion_tokens','prompt_tokens','total_tokens',
         'promptTokenCount','candidatesTokenCount','totalTokenCount')
FIELDS = ('duration','ratio','resolution','model','asset','image','video','audio','prompt','content',
          'watermark','generate_audio','output_format','size','max_tokens','fps','seed','omni_reference_task_type')
REASONS = {
    '视频编辑时长须设为 -1': r'video editing.*duration.*must be -1|duration.*must be -1.*video editing',
    '画幅须设为 adaptive': r'ratio.*adaptive',
    '真人或隐私限制': r'face|portrait|privacyinformation|real.person|真人|肖像',
    '内容安全限制': r'sensitive|moderation|riskcontrol|content.policy|content.filter|unsafe|safety|风控|内容安全',
    '余额或额度不足': r'insufficient|quota|balance|arrears|欠费|余额',
    '请求频率超限': r'rate.limit|too many requests|限流',
    '权限不足': r'permission|accessdenied|forbidden|权限',
    '身份验证失败': r'authentication|invalid.api.key|unauthorized|鉴权',
    '资源不存在': r'not.?found|does not exist|不存在',
    '不支持该参数或格式': r'unsupported|not support|不支持',
    '超过限制': r'exceed|maximum|too long|超出',
    '参数错误': r'invalid.?parameter|invalid.?argument|must be|参数',
    '请求超时': r'timeout|timed out|超时',
}
KLING = dict(zip(range(1000,1005), ('身份验证失败','缺少鉴权信息','鉴权信息非法','令牌尚未生效','令牌已过期')))
KLING.update({1100:'账户异常',1101:'账户欠费',1102:'资源包已用完或过期',1103:'无资源权限',
              1200:'请求参数非法',1201:'参数名或参数值非法',1202:'请求方法无效',1203:'请求的资源不存在',
              1300:'触发平台策略',1301:'内容安全限制',1302:'请求频率超限',1303:'资源包并发或 QPS 超限',
              1304:'触发 IP 白名单策略',1305:'出口 IP 未获授权',5000:'供应商内部错误',5001:'服务暂不可用',5002:'供应商内部超时'})


def evidence(data):
    """Never forward arbitrary provider text, request bodies, URLs or headers."""
    result = {}
    for key, pattern in [('node',r'[a-zA-Z0-9_:-]{1,160}'), ('node_type',r'[a-zA-Z0-9 _.()\[\]-]{1,100}'),
                         ('code',r'[a-zA-Z0-9_.-]{1,100}'), ('request_id',r'[a-zA-Z0-9_-]{1,128}'),
                         ('task_id',r'[a-zA-Z0-9_-]{1,160}'), ('model',r'[a-zA-Z0-9_.-]{1,96}')]:
        value = data.get(key)
        if isinstance(value, str) and re.fullmatch(pattern,value) and not re.match(r'(?i)(sk-|ak-|bearer|eyJ|whsec_|AKIA)',value):
            result[key] = value
    if data.get('provider') in PROVIDERS:
        result['provider'] = data['provider']
    if data.get('stage') in ('request','poll','download','upload','stream'):
        result['stage'] = data['stage']
    if data.get('status') in STATES:
        result['status'] = data['status']
    if data.get('reason') in REASONS:
        result['reason'] = data['reason']
    code = result.get('code','')
    if result.get('provider') == 'kling' and code.isdecimal() and int(code) in KLING:
        result['reason'] = KLING[int(code)]
    fields = data.get('fields')
    if isinstance(fields,list):
        result['fields'] = [k for k in FIELDS if k in fields]
    for key in USAGE:
        if type(data.get(key)) is int and 0 <= data[key] < 2**53:
            result[key] = data[key]
    return result
