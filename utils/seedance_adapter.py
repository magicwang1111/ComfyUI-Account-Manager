"""Submit a Seedance video task and collect it without holding a worker.

The Seedance plugin already separates the steps: ``submit_video_generation()``
returns a task id, ``fetch_video_status()`` reads its state once and
``extract_result_video_url()`` picks the URL. Only ``wait_for_video_completion``
sleeps inside the worker. This module drives the same plugin functions from
outside the worker and records every step in the cloud call ledger, like
``wan_adapter`` does for Wan.

Only the Ark provider is split. LAS and every node other than 2.5 Omni keep the
plugin's synchronous path.
"""

import hashlib
import importlib
import json
import os
import sys
import time
import types

PLUGIN_DIR = os.getenv(
    "ACCOUNT_MANAGER_SEEDANCE_PLUGIN_DIR",
    "/mnt/ComfyUI/custom_nodes/ComfyUI-Seedance",
)

# Ledger provider name. The plugin's "ark" is qualified so a Seedance call can
# never be picked up by another provider's poller.
ARK = "seedance_ark"
PROVIDERS = (ARK,)

# How long a call waits before re-checking whether its account is back.
ACCOUNT_MISMATCH_RETRY_SECONDS = 300
# Ark keeps tasks for 7 days; a call open longer than this is closed as failed
# so its prompt is not parked forever. The provider may still have billed it.
DEFAULT_MAX_OPEN_SECONDS = 48 * 3600
# HTTP statuses on a POST that prove the provider did not create a task.
REJECTED_STATUSES = range(400, 500)
UNCERTAIN_STATUSES = (408,)
# HTTP statuses on a status query that are worth asking again later.
TRANSIENT_QUERY_STATUSES = (408, 429)


class SeedanceAdapterError(RuntimeError):
    pass


class SeedanceNotSplittable(SeedanceAdapterError):
    """Raised before anything is staged; the node may run its original path."""


class SeedanceSubmissionError(SeedanceAdapterError):
    """Raised after the call was staged: never fall back to the sync path."""

    phase = ""


class SeedanceSubmissionNotSent(SeedanceSubmissionError):
    """Failed before the paid request left this machine."""


class SeedanceSubmissionRejected(SeedanceSubmissionError):
    """The provider answered and definitely refused the task."""


class SeedanceSubmissionUnknown(SeedanceSubmissionError):
    """The request may have reached the provider; never resend it automatically."""


class _Plugin:
    """The plugin's ``py`` package, loaded under a private name.

    The plugin's top-level ``__init__.py`` registers server routes, so only the
    ``py`` directory is mounted. ``nodes`` is imported for its configuration
    resolvers, which read the same ``config.local.json`` the nodes use.
    """

    def __init__(self, name):
        self.name = name

    def module(self, submodule):
        return importlib.import_module(f"{self.name}.{submodule}")

    @property
    def nodes(self):
        return self.module("nodes")

    @property
    def video(self):
        return self.module("api.video")

    @property
    def client(self):
        return self.module("api.client")


def _load(plugin_dir=None):
    directory = os.path.abspath(plugin_dir or PLUGIN_DIR)
    source = os.path.join(directory, "py")
    if not os.path.isfile(os.path.join(source, "api", "video.py")):
        raise SeedanceNotSplittable(f"Seedance 插件目录不存在：{directory}")
    name = "account_manager_seedance_plugin"
    if name not in sys.modules:
        package = types.ModuleType(name)
        package.__path__ = [source]
        sys.modules[name] = package
    plugin = _Plugin(name)
    try:
        plugin.nodes._load_json_config()
    except Exception as error:  # pragma: no cover - depends on the deployment
        raise SeedanceAdapterError(f"无法加载 Seedance 插件 {directory}：{error}") from error
    return plugin


def _httpx():
    import httpx

    return httpx


class SeedanceAdapter:
    """Submit Seedance tasks and poll them from the ledger."""

    def __init__(self, ledger, plugin_dir=None, lease_owner="seedance-poller",
                 max_open_seconds=DEFAULT_MAX_OPEN_SECONDS):
        self.ledger = ledger
        self.plugin_dir = plugin_dir or PLUGIN_DIR
        self.lease_owner = lease_owner
        self.max_open_seconds = float(max_open_seconds)
        self._package = _load(self.plugin_dir)

    # -- provider plumbing ------------------------------------------------

    def _config(self):
        return self._package.nodes._load_json_config()

    def provider(self):
        return self._package.nodes._resolve_api_provider(self._config())

    def _client(self):
        return self._package.nodes._create_runtime_client()

    def _poll_interval(self):
        return float(self._package.nodes._resolve_poll_interval(self._config()))

    def _account_ref(self):
        """A stable, non-secret reference to the account a call is billed to."""
        nodes = self._package.nodes
        config = self._config()
        identity = "|".join((ARK, str(nodes._resolve_base_url(config)), str(nodes._resolve_api_key(config))))
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _fingerprint(model, payload):
        encoded = json.dumps({"model": str(model), "payload": payload}, sort_keys=True,
                             ensure_ascii=False, default=str).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    # -- submit -----------------------------------------------------------

    def submit(self, prompt_id, owner_id, node_id, list_index, operation_index, model, payload,
               provider, context=None, adapter_version="1"):
        """Hand the task to Ark and return the ledger row.

        The intent is written before the POST and the task id right after it.
        A submission whose outcome was not learned is recorded as unknown and
        never retried here.
        """
        if provider != "ark":
            raise SeedanceNotSplittable(f"Seedance 供应商 {provider} 暂不支持异步拆分")
        call = self.ledger.stage(
            prompt_id=prompt_id,
            owner_id=owner_id,
            node_id=str(node_id),
            list_index=list_index,
            operation_index=operation_index,
            provider=ARK,
            adapter_version=adapter_version,
            request_fingerprint=self._fingerprint(model, payload),
            input_refs={
                "model": str(model),
                "account_ref": self._account_ref(),
                # What the node needs to rebuild its cost summary on replay.
                "context": dict(context or {}),
            },
        )
        if call["state"] != "staged":
            return call

        call_id = call["call_id"]
        started = self.ledger.begin_submission(call_id, self.lease_owner)
        lease = (self.lease_owner, started["generation"])
        video = self._package.video
        try:
            client = self._client()
        except Exception as error:
            self._fail(call_id, error, SeedanceSubmissionNotSent, "preparing", lease)

        try:
            # Refuses if another process took the call over meanwhile.
            self.ledger.mark_posting(call_id, self.lease_owner, lease[1])
            try:
                submission = video.submit_video_generation(client, model, payload, provider="ark")
            except Exception as error:
                kind = self._classify(error)
                if kind is SeedanceSubmissionUnknown:
                    self._unknown(call_id, error, "posting", lease)
                self._fail(call_id, error, kind, "posting", lease)
            try:
                task_id = video.extract_task_id(client, submission)
            except Exception as error:
                # The POST was answered 200; the provider may well have a task.
                self._unknown(call_id, error, "posted", lease)
        finally:
            client.close()
        try:
            return self.ledger.record_submitted(call_id, task_id, lease=lease)
        except Exception as error:
            detail = f"任务号 {task_id} 已返回但登记失败：{type(error).__name__}: {error}"
            try:
                self.ledger.record_submission_unknown(call_id, detail, lease=lease)
            except Exception:
                pass
            failure = SeedanceSubmissionUnknown(f"视频任务已提交但未能登记，已停止自动重试：{detail}")
            failure.phase = "posted"
            raise failure from error

    def _classify(self, error):
        """Decide what a failed POST proves about the provider.

        - a connection that never opened: not sent;
        - a 4xx answer other than 408: a definite refusal;
        - a plain ValueError: the plugin's validation, raised before the POST;
        - anything else (timeouts, dropped connections, 5xx, bad JSON):
          unknown, because the provider may have created the task.

        httpx does not retry requests on its own (transport retries default
        to 0), so one call here is at most one POST.
        """
        httpx = _httpx()
        cause = error.__cause__
        if isinstance(cause, (httpx.ConnectError, httpx.ConnectTimeout)):
            return SeedanceSubmissionNotSent
        api_error = getattr(self._package.client, "VideoAPIError", None)
        if isinstance(api_error, type) and isinstance(error, api_error):
            status = int(getattr(error, "status_code", 0) or 0)
            if status in REJECTED_STATUSES and status not in UNCERTAIN_STATUSES:
                return SeedanceSubmissionRejected
            return SeedanceSubmissionUnknown
        if type(error) is ValueError:
            return SeedanceSubmissionNotSent
        return SeedanceSubmissionUnknown

    def _unknown(self, call_id, error, phase, lease):
        detail = f"{type(error).__name__}: {error}"
        try:
            self.ledger.record_submission_unknown(call_id, detail, lease=lease)
        except ValueError:
            pass  # already settled by whoever took the lease over
        failure = SeedanceSubmissionUnknown(f"视频任务提交结果未知，已停止自动重试以免重复扣费：{detail}")
        failure.phase = phase
        raise failure from error

    def _fail(self, call_id, error, kind, phase, lease):
        detail = f"{type(error).__name__}: {error}"
        try:
            self.ledger.finish(call_id, False, error=detail, lease=lease)
        except ValueError:
            pass
        failure = kind(detail)
        failure.phase = phase
        raise failure from error

    def reconcile_interrupted(self):
        """Settle Seedance submissions left behind by a dead process."""
        return self.ledger.reconcile_interrupted(providers=PROVIDERS)

    def cleanup_media(self, object_keys):
        """Seedance references are asset URIs or plugin uploads; nothing to delete."""
        return 0

    # -- poll -------------------------------------------------------------

    def poll(self, call_id):
        """Read the provider once and close the call when it is finished."""
        call = self.ledger.get(call_id)
        if not call:
            raise KeyError(call_id)
        if call["provider"] not in PROVIDERS:
            raise SeedanceAdapterError(f"调用 {call_id} 不属于 Seedance")
        if call["state"] not in ("polling", "receiving"):
            return call
        claimed = self.ledger.take_lease(call_id, self.lease_owner, "polling")
        if claimed is None:
            return call
        lease = (self.lease_owner, claimed["generation"])
        try:
            return self._poll_held(claimed, lease)
        except self.ledger.StaleLease:
            # Another poller took over while this one waited on the provider.
            return self.ledger.get(call_id)

    def _poll_held(self, call, lease):
        call_id = call["call_id"]
        recorded = _input_refs(call).get("account_ref")
        if recorded and recorded != self._account_ref():
            # Querying with other credentials would read "not found" as a
            # failure; keep it open until the original account is back.
            return self.ledger.record_poll(
                call_id, time.time() + ACCOUNT_MISMATCH_RETRY_SECONDS,
                provider_state=call.get("provider_state") or "",
                error="供应商账号配置已变更，待恢复提交时的账号配置后继续查询", lease=lease,
            )

        video = self._package.video
        task_id = call["provider_task_id"]
        client = self._client()
        try:
            task_info = video.fetch_video_status(client, task_id)
        except Exception as error:
            if self._transient_query(error):
                return self._again(call, lease, call.get("provider_state") or "",
                                   f"{type(error).__name__}: {error}")
            return self.ledger.finish(call_id, False, error=f"{type(error).__name__}: {error}", lease=lease)
        finally:
            client.close()

        status = str((task_info or {}).get("status", "")).strip().lower()
        if status == video.COMPLETED_VIDEO_STATUS:
            try:
                video_url = video.extract_result_video_url(None, task_id, task_info)
            except Exception as error:
                return self.ledger.finish(call_id, False, error=f"{type(error).__name__}: {error}", lease=lease, provider_state=status)
            return self.ledger.finish(call_id, True, result_refs={
                "video_url": video_url,
                "task_id": task_id,
                "task_info": task_info,
            }, lease=lease, provider_state=status)
        if status in video.FAILURE_VIDEO_STATUSES:
            return self.ledger.finish(call_id, False, error=f"{status}: {video.describe_task_error(task_info)}",
                                      lease=lease, provider_state=status)
        error = "" if status in video.ACTIVE_VIDEO_STATUSES else f"未知的任务状态：{status or '空'}"
        return self._again(call, lease, status, error)

    def _again(self, call, lease, provider_state, error):
        """Schedule another query, or give up once the call has been open too long."""
        if time.time() - float(call["created_at"]) > self.max_open_seconds:
            reason = (f"任务超过 {int(self.max_open_seconds // 3600)} 小时未结束，已停止查询；"
                      f"供应商仍可能计费，最后状态：{provider_state or '未知'}")
            return self.ledger.finish(call["call_id"], False, error=reason, lease=lease, provider_state=provider_state)
        return self.ledger.record_poll(call["call_id"], self._next_poll(call),
                                       provider_state=provider_state, error=error, lease=lease)

    def _transient_query(self, error):
        api_error = getattr(self._package.client, "VideoAPIError", None)
        if isinstance(api_error, type) and isinstance(error, api_error):
            status = int(getattr(error, "status_code", 0) or 0)
            return status in TRANSIENT_QUERY_STATUSES or status >= 500
        # Timeouts, dropped connections and unreadable bodies: ask again.
        return isinstance(error, (TimeoutError, ConnectionError, OSError, ValueError))

    def _next_poll(self, call):
        attempts = int(call.get("poll_attempts") or 0)
        interval = self._poll_interval()
        return time.time() + min(interval * 2 ** min(attempts, 3), 60.0)


def _input_refs(call):
    try:
        refs = json.loads(call.get("input_refs") or "{}")
    except (TypeError, ValueError):
        return {}
    return refs if isinstance(refs, dict) else {}


def result_refs(call):
    raw = call.get("result_refs")
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict) or not value.get("video_url"):
        return None
    return value
