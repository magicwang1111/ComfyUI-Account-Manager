import contextvars
import hashlib
import json
import logging
import re
import threading
import time
from contextlib import contextmanager
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


SENSITIVE_HEADERS = {
    "authorization",
    "cookie",
    "proxy-authorization",
    "set-cookie",
    "x-api-key",
    "api-key",
}
SENSITIVE_QUERY_KEYS = {
    "access_key",
    "access_token",
    "api_key",
    "apikey",
    "authorization",
    "key",
    "secret",
    "signature",
    "token",
}

_current_prompt_id = contextvars.ContextVar("account_manager_prompt_id", default=None)
_fallback_prompt_id = None
_fallback_lock = threading.Lock()
_recorder = None
_installed = False
_observer = None
_projection = None
_suspended = contextvars.ContextVar("account_manager_audit_suspended", default=False)


@contextmanager
def suspend_api_audit():
    token = _suspended.set(True)
    try:
        yield
    finally:
        _suspended.reset(token)

MEDIA_CONTENT_TYPES = (
    "image/",
    "video/",
    "audio/",
    "application/octet-stream",
)
MEDIA_KEY_PARTS = (
    "image",
    "video",
    "audio",
    "base64",
    "binary",
    "file_data",
    "first_frame",
    "last_frame",
    "mask",
    "inline_data",
    "inlinedata",
    "b64",
)
LARGE_MEDIA_STRING_BYTES = 64 * 1024


@contextmanager
def attribute_to(prompt_id: str):
    """Attribute requests made in this thread to ``prompt_id`` only.

    Background threads (the cloud poller) otherwise fall back to the job the
    worker is executing, so their requests would be logged under the wrong
    prompt. Unlike set_current_job this leaves that fallback untouched.
    """
    token = _current_prompt_id.set(str(prompt_id or "") or None)
    try:
        yield
    finally:
        _current_prompt_id.reset(token)


def set_current_job(prompt_id: str) -> None:
    global _fallback_prompt_id
    prompt_id = str(prompt_id or "") or None
    _current_prompt_id.set(prompt_id)
    with _fallback_lock:
        _fallback_prompt_id = prompt_id


def clear_current_job(prompt_id: str = None) -> None:
    global _fallback_prompt_id
    current = _current_prompt_id.get()
    if prompt_id is None or current == prompt_id:
        _current_prompt_id.set(None)
    with _fallback_lock:
        if prompt_id is None or _fallback_prompt_id == prompt_id:
            _fallback_prompt_id = None


def current_job() -> str | None:
    prompt_id = _current_prompt_id.get()
    if prompt_id:
        return prompt_id
    with _fallback_lock:
        return _fallback_prompt_id


def _redact_url(url) -> str:
    text = str(url or "")
    try:
        parts = urlsplit(text)
        query = urlencode(
            [
                (key, "[REDACTED]" if key.lower() in SENSITIVE_QUERY_KEYS else value)
                for key, value in parse_qsl(parts.query, keep_blank_values=True)
            ],
            doseq=True,
        )
        return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))
    except ValueError:
        return text


def _headers(value) -> str:
    if not value:
        return "{}"
    items = value.items() if hasattr(value, "items") else value
    return json.dumps(
        {
            str(key): "[REDACTED]" if str(key).lower() in SENSITIVE_HEADERS else str(item)
            for key, item in items
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _body(value) -> bytes | None:
    if value is None or value is False:
        return None
    if isinstance(value, bytes):
        return value
    if isinstance(value, bytearray):
        return bytes(value)
    if isinstance(value, memoryview):
        return value.tobytes()
    if isinstance(value, str):
        return value.encode("utf-8")
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode(
        "utf-8"
    )


def _content_type(headers) -> str:
    if not headers:
        return ""
    try:
        value = headers.get("content-type") or headers.get("Content-Type")
    except AttributeError:
        value = None
        for key, item in headers:
            if str(key).lower() == "content-type":
                value = item
                break
    return str(value or "").split(";", 1)[0].strip().lower()


def _body_reference(raw: bytes, content_type: str, reason: str) -> bytes:
    return json.dumps(
        {
            "$account_manager_body_ref": {
                "stored": False,
                "reason": reason,
                "content_type": content_type or None,
                "content_bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def _media_string_reference(value: str, reason: str) -> dict:
    raw = value.encode("utf-8")
    return {
        "$account_manager_media_ref": {
            "stored": False,
            "reason": reason,
            "encoded_bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
        }
    }


_BASE64_TEXT = re.compile(r"[A-Za-z0-9+/=_\-\s]+")


def _looks_base64(value: str) -> bool:
    # Check the whole string: a long prose field could start like base64.
    return bool(_BASE64_TEXT.fullmatch(value))


def _strip_embedded_media(value, key: str = ""):
    """Replace embedded media with a size and digest reference.

    ``key`` is the path of keys leading here, so a field named ``data`` inside
    ``inline_data`` (Gemini) or ``b64_json`` (image APIs) is recognised. Any
    large string that is entirely base64 is treated as media too, whatever
    its key: those bodies were most of the log table's size.
    """
    if isinstance(value, dict):
        return {
            item_key: _strip_embedded_media(item, f"{key}.{str(item_key).lower()}")
            for item_key, item in value.items()
        }
    if isinstance(value, list):
        return [_strip_embedded_media(item, key) for item in value]
    if not isinstance(value, str):
        return value

    lowered = value[:64].lower()
    if lowered.startswith(("data:image/", "data:video/", "data:audio/")):
        return _media_string_reference(value, "embedded_media_data_uri")
    if len(value) >= LARGE_MEDIA_STRING_BYTES:
        if any(part in key for part in MEDIA_KEY_PARTS):
            return _media_string_reference(value, "embedded_media_field")
        if _looks_base64(value):
            return _media_string_reference(value, "embedded_base64")
    return value


def _audit_body(value, headers=None) -> bytes | None:
    raw = _body(value)
    if raw is None:
        return None
    content_type = _content_type(headers)
    if content_type.startswith(MEDIA_CONTENT_TYPES):
        return _body_reference(raw, content_type, "binary_media_body")
    if content_type == "multipart/form-data":
        return _body_reference(raw, content_type, "multipart_body")
    if content_type == "application/json" or (
        not content_type and raw.lstrip().startswith((b"{", b"["))
    ):
        try:
            parsed = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return raw
        stripped = _strip_embedded_media(parsed)
        return json.dumps(
            stripped, ensure_ascii=False, separators=(",", ":"), default=str
        ).encode("utf-8")
    return raw


def _record(client, request, response=None, error: BaseException = None, *, stream=False) -> None:
    if _suspended.get():
        return
    prompt_id = current_job()
    if not prompt_id or _recorder is None:
        return
    if _observer and response is not None and not stream:
        try:
            _observer(prompt_id, request, response)
        except Exception:
            # Audit and execution must continue even if a checkpoint cannot be saved.
            logging.getLogger("ComfyUI-Account-Manager").error("API recovery checkpoint could not be saved")
    try:
        if _projection is not None:
            # Isolated providers must never serialize raw request data, even on errors.
            _recorder(prompt_id=prompt_id, recorded_at=time.time(), client=client,
                      **_projection(request, response, error, stream))
            return
        response_body = None
        # Reading .content consumes the raw stream used by COS and other downloaders.
        if response is not None and not stream:
            try:
                response_body = _audit_body(response.content, response.headers)
            except Exception:
                response_body = _audit_body(
                    getattr(response, "_content", None),
                    getattr(response, "headers", None),
                )
        _recorder(
            prompt_id=prompt_id,
            recorded_at=time.time(),
            client=client,
            method=str(getattr(request, "method", "") or ""),
            url=_redact_url(getattr(request, "url", "")),
            request_headers=_headers(getattr(request, "headers", None)),
            request_body=_audit_body(
                getattr(request, "body", None) or getattr(request, "content", None),
                getattr(request, "headers", None),
            ),
            response_status=(getattr(response, "status_code", None) if response is not None else None),
            response_headers=_headers(getattr(response, "headers", None)),
            response_body=response_body,
            error=str(error) if error is not None else None,
        )
    except Exception:
        return


def _fallback_request(method, url, kwargs):
    class Request:
        pass

    request = Request()
    request.method = method
    request.url = url
    request.headers = kwargs.get("headers")
    request.body = kwargs.get("json", kwargs.get("data"))
    return request


def install_api_audit(recorder, observer=None, *, projection=None) -> None:
    global _installed, _recorder, _observer, _projection
    _projection = projection
    _recorder = recorder
    _observer = observer
    if _installed:
        return

    try:
        import requests

        original = requests.sessions.Session.request

        def requests_request(session, method, url, **kwargs):
            try:
                response = original(session, method, url, **kwargs)
            except Exception as error:
                _record("requests", _fallback_request(method, url, kwargs), error=error)
                raise
            stream = kwargs.get("stream")
            if stream is None:
                stream = session.stream
            _record("requests", response.request, response, stream=stream)
            return response

        requests.sessions.Session.request = requests_request
    except ImportError:
        pass

    try:
        import httpx

        original_sync = httpx.Client.request
        original_async = httpx.AsyncClient.request

        def httpx_request(client, method, url, *args, **kwargs):
            try:
                response = original_sync(client, method, url, *args, **kwargs)
            except Exception as error:
                _record("httpx", _fallback_request(method, url, kwargs), error=error)
                raise
            _record("httpx", response.request, response)
            return response

        async def httpx_async_request(client, method, url, *args, **kwargs):
            try:
                response = await original_async(client, method, url, *args, **kwargs)
            except Exception as error:
                _record("httpx-async", _fallback_request(method, url, kwargs), error=error)
                raise
            _record("httpx-async", response.request, response)
            return response

        if projection is None:
            httpx.Client.request = httpx_request
            httpx.AsyncClient.request = httpx_async_request
        else:
            # SDKs also call send directly. Hook one layer only, including streaming.
            send = httpx.Client.send
            send_async = httpx.AsyncClient.send

            def sync_send(client, request, **kwargs):
                try:
                    response = send(client, request, **kwargs)
                except Exception as exc:
                    _record("httpx", request, error=exc)
                    raise
                _record("httpx", request, response, stream=kwargs.get("stream", False))
                return response

            async def async_send(client, request, **kwargs):
                try:
                    response = await send_async(client, request, **kwargs)
                except Exception as exc:
                    _record("httpx-async", request, error=exc)
                    raise
                _record("httpx-async", request, response, stream=kwargs.get("stream", False))
                return response

            httpx.Client.send = sync_send
            httpx.AsyncClient.send = async_send
    except ImportError:
        pass

    _installed = True
