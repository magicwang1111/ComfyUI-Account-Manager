"""Final failure evidence, sanitized before entering the monitor cache."""

import ast
import json
import re

TERMINAL = ("completed", "failed", "cancelled", "worker_lost")
ACTIVE = ("queued", "running", "waiting")
STATES = ACTIVE + TERMINAL
MAX_ERROR = 16384
MAX_ERROR_RECORD = 262144
IMAGE_MODELS = frozenset({"gemini-nano-banana-3", "gemini-2.5-flash-image", "gemini-3-pro-image",
                          "gemini-3-pro-image-preview", "gemini-3.1-flash-image-preview"})
REASONS = {
    "input_moderation": ("输入内容审核未通过", "检查服务商指出的提示词、参考图片、音频或视频。如有误判，请申请复核。"),
    "output_moderation": ("生成结果审核未通过", "服务商拦截了生成结果。请凭任务号核实审核原因和费用，避免重复提交。"),
    "content_moderation": ("内容安全审核未通过", "服务商未明确指出拦截环节。请核对服务商的内容政策和错误详情。"),
    "identity_moderation": ("人像或隐私审核未通过", "请核对真人肖像、公众人物形象及隐私授权，如有误判请申请复核。"),
    "account_restricted": ("服务商账号受限", "请管理员查看服务商账号通知，核实风控状态或申请复核。"),
    "request_too_large": ("API 请求体过大", "请核对服务商的请求大小限制，减少素材数量或压缩上传文件。"),
    "ip_infringement": ("知识产权审核失败（疑似侵权）", "服务商提示存在知识产权风险。请核对素材授权，如有异议可凭任务号向服务商申请复核并确认费用。"),
    "response_truncated": ("API 响应截断", "按任务时间和执行端口查找日志中的 trace_id，向服务商核实结果与扣费，避免重复提交。"),
    "gemini_no_image": ("Gemini 未返回图片", "检查模型返回信息、输入图片和提示词。"),
    "connection_failed": ("服务连接失败", "检查目标服务是否在线及网络连接。"),
    "invalid_image": ("图片输入无效", "检查输入图片的格式与内容。"),
    "workflow_parameters": ("工作流参数错误", "检查节点参数的类型和取值。"),
    "missing_input": ("节点输入缺失", "检查对应节点的必填输入与连接。"),
    "api_auth": ("API 鉴权失败", "核对供应商账号权限及凭据有效性；不要将凭据粘贴到诊断信息中。"),
    "api_rate_limit": ("API 请求受限", "降低并发并按供应商的限流策略等待；429 本身不能证明余额不足。"),
    "api_quota": ("API 额度不足", "在供应商控制台核对额度或余额。"),
    "cloud_failed": ("云端生成失败", "核对供应商任务结果与错误记录。"),
    "service_error": ("服务返回错误，生成结果待核实", "5xx 不能单独证明生成失败；先核实请求阶段及云端结果，避免重复提交产生费用。"),
    "network_timeout": ("网络请求超时", "先核实云端是否已受理及任务结果，避免重复提交产生费用。"),
    "memory": ("系统内存不足", "检查服务器可用内存和任务并发。"),
    "vram": ("显存不足", "检查显存占用及模型、分辨率和批量设置。"),
    "disk": ("磁盘空间不足", "检查输出卷剩余空间，由运维确认后处理。"),
    "worker_lost": ("调度器标记实例失联，结果可能更新", "先核对实例与云端任务结果，避免重复付费；迟到的完成结果可能修正此状态。"),
    "cancelled": ("任务已取消", "取消状态不能证明云端调用未产生费用。"),
    "unknown": ("失败，未记录明确原因", "凭任务 ID 核对对应实例与供应商记录；不要盲目重新提交付费任务。"),
    "conflicting": ("多条错误证据，需核对", "核对各节点调用结果；不根据早期错误推断最终结果。"),
}

# Deliberately finite allowlists: a syntactically valid arbitrary node/provider name
# can itself contain a credential. Unknown names are not copied to monitor.sqlite3.
NODE_TYPES = frozenset({
    "ComfyUI-Nanobanana Nano Banana 3 Advanced",
    "KSampler", "KSamplerAdvanced", "CLIPTextEncode", "VAEDecode", "VAEEncode",
    "SaveImage", "LoadImage", "CheckpointLoaderSimple", "APIRecovery",
    "WanVideo", "WanVideoAPI", "WanVideoSampler", "Seedance", "SeedanceVideo",
    "Gemini", "GeminiAPI", "GeminiImage", "GeminiImageGeneration", "Gemini Image Generation",
    "VHS_VideoCombine", "EmptyLatentImage", "LoraLoader",
    "HappyWan Preview Text To Video", "HappyWan Preview Frame To Video",
    "HappyWan Preview Reference To Video", "Wan 3.0 API Text To Video",
    "Wan 3.0 API Reference To Video", "Wan 3.0 API Frame To Video",
    "ComfyUI-Seedance 2.5 Omni-to-Video",
})
PROVIDERS = frozenset({"ark", "seedance", "wan", "dashscope", "aliyun", "gemini", "google", "fal", "kling", "vidu", "veo", "happywan", "opc", "bailian", "kuaizi", "vapeur", "seedance_ark"})
PROVIDER_STATES = frozenset({"pending", "queued", "running", "processing", "succeeded", "success", "completed", "failed", "error", "cancelled", "canceled", "submitted", "unknown", "done", "finished"})
CLOUD_STATES = frozenset({"staged", "ready", "submitting", "polling", "receiving", "succeeded", "failed", "submission_unknown", "cancel_requested", "cancelled"})
EXCEPTION_TYPES = frozenset({"RuntimeError", "ValueError", "TypeError", "KeyError", "IndexError",
    "OSError", "IOError", "MemoryError", "OutOfMemoryError", "TimeoutError", "ReadTimeout",
    "ConnectTimeout", "IncompleteResponseError", "ConnectionError", "HTTPError", "AuthenticationError", "RateLimitError"})
MESSAGE_STATES = {
    "missing": "未找到历史错误记录：调度记录和共享历史均未提供异常消息。",
    "unavailable": "共享历史暂时不可用。",
    "invalid": "错误记录格式不完整，无法解析。",
    "conflicting": "错误记录归属或最终执行轮次无法确认。",
    "hidden": "错误内容无法安全分离，已隐藏。",
    "pending": "等待共享历史同步，将自动补查。",
    "oversized": "调度错误记录过长，无法完整解析；共享历史未提供可用异常消息。",
}


def safe_message(value):
    if not isinstance(value, str) or not value.strip():
        return None, "missing"
    if len(value) > MAX_ERROR:
        return None, "hidden"
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", "", value).strip()
    original = text
    # Structured payloads, prompts and tracebacks cannot be separated reliably.
    text = re.split(r'(?i)(?:\{|\[\s*[\{\"\x27]|<\s*(?:script|html|iframe)\b|traceback\s*\(|(?:prompt|negative_prompt|request[ _-]?body|response[ _-]?body|payload|current_inputs|inputs|headers|提示词|请求体)[\s\"\x27]*[:=])', text, maxsplit=1)[0].rstrip()
    text = re.split(r'''(?ix)(?:authorization|proxy-authorization|api[ _-]?key|access[ _-]?key|access[ _-]?token|refresh[ _-]?token|token|secret|password|cookie|signature|credential)[\s"']*[:=]''', text, maxsplit=1)[0].rstrip()
    text = re.sub(r'(?i)\b(?:bearer|basic)\s+[^\s,;]+', '[已脱敏]', text)
    text = re.sub(r'(?i)\b(?:https?|s3|oss|file)://[^\s<>"\x27]+', '[链接已隐藏]', text)
    text = re.sub(r'(?i)(?:[a-z]:[\\/]|\\\\)[^\n,;"\x27]+|(?<![\w:])/[^\s,;"\x27]+', '[路径已隐藏]', text)
    text = re.sub(r'(?i)\b(?:sk-|AIza|secret[-_]|token[-_])[a-z0-9_.-]+', '[已脱敏]', text)
    text = re.sub(r'\b[A-Za-z0-9_+/=-]{24,}\b', '[长标识已隐藏]', text)
    if not text:
        return None, "hidden"
    state = "redacted" if text != original else "available"
    if len(text) > 2048:
        return text[:2037] + "\n[消息已截断]", "truncated"
    return text, state


def final_event(events, context=None, history=False):
    if not events:
        return None, "missing"
    if len(events) > 32:
        return None, "conflicting"
    if len(events) > 1:
        times = [e.get("timestamp") for e in events]
        if any(not isinstance(t, (int, float)) or not 0 <= t <= 253402128000000 for t in times) or len(set(times)) != len(times):
            return None, "conflicting"
        event = max(events, key=lambda e: e["timestamp"])
    else:
        event = events[0]
    if event.get("node_type") == "APIRecovery":
        return None, "conflicting"
    if context:
        if event.get("prompt_id") is not None and event["prompt_id"] != context["prompt_id"]:
            return None, "conflicting"
        stamp = event.get("timestamp")
        # History is shared across attempts. Require the final failure timestamp,
        # not started_at (which the scheduler retains from the first attempt).
        if history:
            finished = context.get("finished_at")
            if (not isinstance(stamp, (int, float)) or not 0 <= stamp <= 253402128000000
                    or finished is None or not -1 <= finished - stamp / 1000 <= 5):
                return None, "conflicting"
    return event, None


def safe_node(value):
    text = str(value) if value is not None else ""
    return text if re.fullmatch(r"\d{1,8}(?::\d{1,8}){0,5}", text) else None


def _allowed(value, values):
    return value if isinstance(value, str) and value in values else None


def _literal(text):
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        try:
            tree = ast.parse(text, mode="eval")
            if sum(1 for _ in ast.walk(tree)) > 2000:
                return None
            return ast.literal_eval(tree)
        except (ValueError, SyntaxError, RecursionError, MemoryError):
            return None


def _events(raw):
    if not isinstance(raw, str) or len(raw) > MAX_ERROR_RECORD:
        return []
    values = [_literal(raw)]
    if values[0] is None:
        values = [_literal(line) for line in raw.splitlines()[:64]]
    events = []
    pending = [(v, 0) for v in values]
    while pending:
        value, depth = pending.pop()
        if depth > 6:
            continue
        if isinstance(value, (list, tuple)):
            if len(value) == 2 and value[0] == "execution_error" and isinstance(value[1], dict):
                events.append(value[1])
            else:
                pending.extend((v, depth + 1) for v in value[:64] if isinstance(v, (dict, list, tuple)))
        elif isinstance(value, dict):
            if value.get("event") == "execution_error" and isinstance(value.get("data"), dict):
                events.append(value["data"])
            elif "exception_type" in value or "exception_message" in value:
                events.append(value)
            elif isinstance(value.get("messages"), list):
                pending.append((value["messages"], depth + 1))
    return events


_IP_CODE = re.compile(
    r"\b(?:ip[_-]?infringement(?:[_-]?suspect(?:ed)?)?|ipr[_-]?error|copyright[_-]?infringement|"
    r"intellectual[_-]?property[_-]?infringement)\b", re.I)
_IP_MESSAGE = re.compile(
    r"\b(?:suspected (?:of (?:being involved in )?)?|blocked (?:due to |for )|rejected (?:due to |for ))"
    r"(?:possible )?(?:ip|copyright|intellectual property) infringement\b|"
    r"(?:涉嫌|疑似|可能涉及)(?:侵犯(?:他人)?(?:知识产权|版权|著作权|商标权)|(?:知识产权|版权|著作权|商标)侵权)"
    r"|(?:知识产权|版权|著作权|商标)审核(?:未通过|失败)|may be related to copyright restrictions", re.I)


# Match explicit rejection signals before generic HTTP status codes. A provider
# may report HTTP 200 for a failed task, or wrap a policy decision in HTTP 403.
_REJECTIONS = (
    ("account_restricted", re.compile(
        r"account (?:has been |is )?(?:flagged for suspicious activity|suspended|deactivated)|账号(?:已被|被)?(?:封禁|冻结)")),
    ("identity_moderation", re.compile(
        r"\bfacedetectionsuspect\b|\.privacyinformation\b|may contain (?:a )?real person|"
        r"suspected to include the likeness of a public figure|(?:真人|肖像|人脸|隐私)审核(?:未通过|失败)")),
    ("ip_infringement", _IP_CODE),
    ("ip_infringement", _IP_MESSAGE),
    ("input_moderation", re.compile(
        r"\binput(?:text|image|audio|video)sensitivecontentdetected\b|input (?:text|image|audio|video)"
        r"(?: 'content\[\d+\]')? may contain sensitive information|green net check rejected [\w-]+ \(input\)|"
        r"(?:输入内容|提示词|参考图|输入素材)审核(?:未通过|失败)")),
    ("output_moderation", re.compile(
        r"\boutput(?:text|image|audio|video)sensitivecontentdetected\b|output (?:text|image|audio|video) "
        r"may contain sensitive information|green net check rejected [\w-]+ \(output\)|"
        r"(?:生成结果|输出内容|生成内容)审核(?:未通过|失败)")),
    ("content_moderation", re.compile(
        r"\b(?:datainspectionfailed|moderation_blocked|content_policy_violation|content_?filter(?![\"\' :=]+(?:false|off|disabled))|"
        r"responsibleaipolicyviolation|contentpolicyviolation)\b|rejected by the safety system|"
        r"model armor template filter matched|(?:finish_?reason|block_?reason)[\"' :=]+(?:image_)?(?:safety|prohibited_content)\b|"
        r"内容(?:安全)?审核(?:未通过|失败)|违反内容安全政策")),
    ("request_too_large", re.compile(r"body buffer overflow|(?:payload|request (?:body|entity)) too large|请求体过大")),
    ("api_quota", re.compile(r"insufficient_quota|insufficient balance|balance insufficient|quota exhausted|budget_exceeded|余额不足")),
)


def _provider_rejection(message, event):
    fields = []
    for key in ("error_code", "code", "internal_name", "finish_reason", "finishReason", "blockReason"):
        value = event.get(key)
        if isinstance(value, str) and len(value) <= 96:
            fields.append(f"{key}={value}")
    evidence = "\n".join([*fields, message[:4096]]).lower()
    for reason, pattern in _REJECTIONS:
        if pattern.search(evidence):
            return reason
    return None


def classify_error(event):
    kind = str(event.get("exception_type", ""))[:160].lower()
    message = str(event.get("exception_message", ""))[:4096].lower()
    code = next((event.get(key) for key in ("status_code", "error_code", "code") if event.get(key) is not None), None)
    # Classification is independent of the separately sanitized error message.
    code = str(code) if isinstance(code, (str, int)) else ""
    if not re.fullmatch(r"[45]\d\d", code):
        found = re.search(r"(?:http(?: status)?|status(?:_code)?|error code|api error|api request failed(?: with)?|response(?: status)?)\s*[:= (]\s*([45]\d\d)\b", message)
        code = found.group(1) if found else None
    evidence = kind + " " + message
    if "outofmemory" in kind and ("cuda" in kind or "cuda" in message) or "cuda out of memory" in evidence:
        reason = "vram"
    elif "memoryerror" in kind or "cannot allocate memory" in message or "out of memory" in message:
        reason = "memory"
    elif "no space left on device" in message or "disk full" in message or "errno 28" in message:
        reason = "disk"
    elif "required input is missing" in message or "missing required input" in message:
        reason = "missing_input"
    elif "prompt_outputs_failed_validation" in evidence or "invalid parameter" in message or "invalid input type" in message or "value_not_in_list" in evidence:
        reason = "workflow_parameters"
    elif (kind.rsplit(".", 1)[-1] == "incompleteresponseerror" or "incomplete api response model=" in message
          or "peer closed connection without sending complete message body" in message):
        reason = "response_truncated"
    elif rejection := _provider_rejection(message, event):
        reason = rejection
    elif code == "413":
        reason = "request_too_large"
    elif code in ("401", "403") or "authenticationerror" in kind or "invalid api key" in message or "unauthorized" in message:
        reason = "api_auth"
    elif code == "429" or "ratelimiterror" in kind or "rate limit" in message or "too many requests" in message or "429 resource_exhausted" in message:
        code = code or ("429" if "429" in message else None)
        reason = "api_rate_limit"
    elif "timeout" in kind or "timed out" in message or "request timeout" in message:
        reason = "network_timeout"
    elif "generation failed" in message or "cloud generation failed" in message:
        reason = "cloud_failed"
    elif "gemini did not generate an image for this request" in message:
        reason = "gemini_no_image"
    elif "connection refused" in message:
        reason = "connection_failed"
    elif "invalid image" in message:
        reason = "invalid_image"
    elif code and int(code) >= 500:
        reason = "service_error"
    else:
        reason = "unknown"
    return reason, code


def diagnose(status, raw=None, wait_round=0, *, context=None, events=None, source="scheduler_jobs.error:execution_error"):
    result = {"reason_code": None, "summary": "状态待核对", "node_id": None, "node_type": None,
              "provider": None, "error_code": None, "suggestion": None,
              "diagnostic_source": "scheduler_jobs.status", "error_message": None,
              "message_state": None, "exception_type": None}
    if status not in STATES:
        return result
    if status == "completed":
        result["summary"] = "执行完成" + (f"，曾挂起 {int(wait_round)} 次" if wait_round else "")
        result["suggestion"] = "执行成功不代表用户已下载结果。"
        return result
    if status in ("queued", "running", "waiting"):
        result["summary"] = {"queued": "等待调度", "running": "执行中", "waiting": "等待恢复或云端处理"}[status]
        return result
    reason = status if status in ("cancelled", "worker_lost") else "unknown"
    if status == "failed":
        parsed = _events(raw) if events is None else events
        event, message_state = final_event(parsed, context, history=source.startswith("history"))
        result["message_state"] = message_state or "missing"
        if message_state == "conflicting":
            reason = "conflicting"
        elif event is not None:
            reason, code = classify_error(event)
            if reason == "response_truncated":
                match = re.search(r"(?:/models/|model=)([a-z0-9.-]+)(?=:generateContent|\s|$)",
                                  str(event.get("exception_message", ""))[:4096])
                if match and match[1] in IMAGE_MODELS:
                    result["response_model"] = match[1]
            message, message_state = safe_message(event.get("exception_message"))
            result.update(node_id=safe_node(event.get("node_id")),
                          node_type=_allowed(event.get("node_type"), NODE_TYPES),
                          provider=_allowed(event.get("provider"), PROVIDERS),
                          error_code=code, diagnostic_source=source,
                          exception_type=_allowed(str(event.get("exception_type", "")).rsplit(".", 1)[-1], EXCEPTION_TYPES),
                          error_message=message, message_state=message_state)
        elif raw:
            result["message_state"] = "oversized" if len(raw) > MAX_ERROR_RECORD else "invalid"
    result.update(reason_code=reason, summary=REASONS[reason][0], suggestion=REASONS[reason][1])
    if status == "failed" and reason == "unknown":
        result["summary"] = "节点执行失败" if result["error_message"] else "未找到可展示的错误消息"
    return result


def cloud_evidence(row):
    state = _allowed(row.get("state"), CLOUD_STATES) or "unknown"
    provider_state = str(row.get("provider_state") or "").lower()
    result = {"node_id": safe_node(row.get("node_id")),
              "provider": _allowed(row.get("provider"), PROVIDERS),
              "state": state, "provider_state": provider_state if provider_state in PROVIDER_STATES else None,
              "diagnostic_source": "scheduler_cloud_calls", "suggestion": None}
    if state in ("submission_unknown", "submitting"):
        result["suggestion"] = "提交状态尚未确认，请先核实云端结果，避免重复提交产生费用。"
    elif state == "failed":
        result["suggestion"] = "此调用失败不代表整个任务最终失败，请结合任务最终状态核对。"
    return result
