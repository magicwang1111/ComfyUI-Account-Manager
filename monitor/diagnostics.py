"""Conservative evidence extraction. Arbitrary source strings never leave this module."""

import ast
import json
import re

TERMINAL = ("completed", "failed", "cancelled", "worker_lost")
ACTIVE = ("queued", "running", "waiting")
STATES = ACTIVE + TERMINAL
MAX_ERROR = 16384
REASONS = {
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
    "cancelled": ("任务已取消，实际操作人未记录", "取消状态不能证明云端调用未产生费用。"),
    "unknown": ("失败，未记录明确原因", "凭任务 ID 核对对应实例与供应商记录；不要盲目重新提交付费任务。"),
    "conflicting": ("多条错误证据，需核对", "核对各节点调用结果；不根据早期错误推断最终结果。"),
}

# Deliberately finite allowlists: a syntactically valid arbitrary node/provider name
# can itself contain a credential. Unknown names are not copied to monitor.sqlite3.
NODE_TYPES = frozenset({
    "KSampler", "KSamplerAdvanced", "CLIPTextEncode", "VAEDecode", "VAEEncode",
    "SaveImage", "LoadImage", "CheckpointLoaderSimple", "APIRecovery",
    "WanVideo", "WanVideoAPI", "WanVideoSampler", "Seedance", "SeedanceVideo",
    "Gemini", "GeminiAPI", "GeminiImage", "GeminiImageGeneration",
    "VHS_VideoCombine", "EmptyLatentImage", "LoraLoader",
    "HappyWan Preview Text To Video", "HappyWan Preview Frame To Video",
    "HappyWan Preview Reference To Video", "Wan 3.0 API Text To Video",
    "Wan 3.0 API Reference To Video", "Wan 3.0 API Frame To Video",
    "ComfyUI-Seedance 2.5 Omni-to-Video",
})
PROVIDERS = frozenset({"ark", "seedance", "wan", "dashscope", "aliyun", "gemini", "google", "fal", "kling", "vidu", "veo", "happywan", "opc", "bailian", "kuaizi", "vapeur", "seedance_ark"})
PROVIDER_STATES = frozenset({"pending", "queued", "running", "processing", "succeeded", "success", "completed", "failed", "error", "cancelled", "canceled", "submitted", "unknown", "done", "finished"})
CLOUD_STATES = frozenset({"staged", "ready", "submitting", "polling", "receiving", "succeeded", "failed", "submission_unknown", "cancel_requested", "cancelled"})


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
    if not isinstance(raw, str) or len(raw) > MAX_ERROR:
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
    return events[:32]


def _classify(event):
    kind = str(event.get("exception_type", ""))[:160].lower()
    message = str(event.get("exception_message", ""))[:4096].lower()
    code = event.get("status_code", event.get("error_code", event.get("code")))
    # Only numeric HTTP codes may be displayed. Pattern recognition is used solely
    # to select static templates, never to echo the matched exception text.
    code = str(code) if isinstance(code, (str, int)) else ""
    if not re.fullmatch(r"[45]\d\d", code):
        found = re.search(r"(?:http(?: status)?|status(?:_code)?|error code|response(?: status)?)\s*[:= ]\s*([45]\d\d)\b", message)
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
    elif code in ("401", "403") or "authenticationerror" in kind or "invalid api key" in message or "unauthorized" in message:
        reason = "api_auth"
    elif "insufficient_quota" in message or "insufficient balance" in message or "quota exhausted" in message:
        reason = "api_quota"
    elif code == "429" or "ratelimiterror" in kind or "rate limit" in message or "too many requests" in message:
        reason = "api_rate_limit"
    elif "timeout" in kind or "timed out" in message or "request timeout" in message:
        reason = "network_timeout"
    elif "generation failed" in message or "cloud generation failed" in message:
        reason = "cloud_failed"
    elif code and int(code) >= 500:
        reason = "service_error"
    else:
        reason = "unknown"
    return reason, code


def diagnose(status, raw=None, wait_round=0):
    result = {"reason_code": None, "summary": "状态待核对", "node_id": None, "node_type": None,
              "provider": None, "error_code": None, "suggestion": None,
              "diagnostic_source": "scheduler_jobs.status"}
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
        events = _events(raw)
        classified = [(event, *_classify(event)) for event in events]
        known = {r for _, r, _ in classified if r != "unknown"}
        if len(known) > 1:
            reason = "conflicting"
        elif classified:
            event, reason, code = next((v for v in classified if v[1] != "unknown"), classified[0])
            result.update(node_id=safe_node(event.get("node_id")),
                          node_type=_allowed(event.get("node_type"), NODE_TYPES),
                          provider=_allowed(event.get("provider"), PROVIDERS),
                          error_code=code, diagnostic_source="scheduler_jobs.error:execution_error")
    result.update(reason_code=reason, summary=REASONS[reason][0], suggestion=REASONS[reason][1])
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
