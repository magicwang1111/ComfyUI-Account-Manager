"""Stop identical polling responses from filling scheduler_api_logs (P1-B).

A video task is queried every few seconds for minutes, and almost every
answer is the same "still running". Storing each one is most of the log
table's growth. This wraps the recorder: a successful GET whose normalised
response equals the last stored answer for the same prompt and URL only
increments that row's ``repeat_count`` and ``last_repeat_at``.

Everything that carries information is still stored as its own row: the
first answer, every change of status or body, every error or non-2xx answer,
and every non-GET request (submissions). Volatile fields such as request ids
and server timestamps are ignored when comparing, so they do not defeat the
de-duplication; they remain in the stored first row.
"""

import hashlib
import json
import threading
from collections import OrderedDict

VOLATILE_KEYS = frozenset({
    "request_id", "requestid", "mr_req_id", "trace_id", "traceid", "x_request_id",
    "timestamp", "current_time", "server_time", "time", "now",
    "updated_at", "update_time", "updatedat",
})


def _strip(value):
    if isinstance(value, dict):
        return {key: _strip(item) for key, item in value.items()
                if str(key).lower().replace("-", "_") not in VOLATILE_KEYS}
    if isinstance(value, list):
        return [_strip(item) for item in value]
    return value


def response_digest(status, body):
    """Digest of what a poll answered, ignoring per-request noise."""
    raw = body if isinstance(body, (bytes, bytearray)) else (str(body).encode("utf-8") if body is not None else b"")
    try:
        normalised = json.dumps(_strip(json.loads(raw)), sort_keys=True, ensure_ascii=False).encode("utf-8")
    except (ValueError, UnicodeDecodeError):
        normalised = bytes(raw)
    return hashlib.sha256(str(status).encode() + b"\0" + normalised).hexdigest()


class DedupingRecorder:
    def __init__(self, store, max_keys=20000):
        self.store = store
        self.max_keys = max(1, int(max_keys))
        self._last = OrderedDict()  # (prompt, url) -> (digest, sequence)
        self._lock = threading.Lock()

    def __call__(self, **record):
        key = (record.get("prompt_id"), record.get("url"))
        status = record.get("response_status")
        repeatable = (
            str(record.get("method") or "").upper() == "GET"
            and record.get("error") is None
            and isinstance(status, int) and 200 <= status < 300
        )
        if not repeatable:
            with self._lock:
                self._last.pop(key, None)  # an error ends the run of identical answers
            return self.store.record_api_call(**record)
        digest = response_digest(status, record.get("response_body"))
        with self._lock:
            previous = self._last.get(key)
            if previous and previous[0] == digest:
                self._last.move_to_end(key)
                sequence = previous[1]
            else:
                sequence = None
        if sequence is not None and self.store.record_api_repeat(sequence, record.get("recorded_at")):
            return sequence
        sequence = self.store.record_api_call(**record)
        with self._lock:
            self._last[key] = (digest, sequence)
            self._last.move_to_end(key)
            while len(self._last) > self.max_keys:
                self._last.popitem(last=False)
        return sequence
