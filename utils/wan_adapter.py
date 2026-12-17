"""Split a Wan video node into submit and collect so the worker is freed.

The provider plugins already separate the three steps that matter:
``create_video()`` returns a task id, ``describe_task()`` reads its state, and
``video_result()`` extracts the URL. The node blocks only because
``wait_for_task()`` sleeps in a loop inside the worker.

This module drives those same client methods from outside the worker and
records every step in the cloud call ledger, so a released worker is never the
same thing as a forgotten paid request.
"""

import hashlib
import importlib
import json
import os
import sys
import time
import types

PLUGIN_DIR = os.getenv(
    "ACCOUNT_MANAGER_WAN_PLUGIN_DIR",
    "/mnt/ComfyUI/custom_nodes/ComfyUI-Wan3.0-API",
)

# Provider name -> (module, client attribute, config loader, result parser)
PROVIDERS = {
    "happywan": ("happywan", "HappyWanClient", "load_bailian_config", "video_result"),
    "opc": ("opc", "OpcClient", "load_opc_config", "video_result"),
    "bailian": ("bailian", "BailianClient", "load_bailian_config", "video_result"),
    "kuaizi": ("kuaizi", "KuaiziClient", "load_kuaizi_config", "video_result"),
    "vapeur": ("vapeur", "VapeurClient", "load_vapeur_config", "video_result"),
}

# Providers that return a task id and can therefore be split at all.
TASK_ID_PROVIDERS = tuple(PROVIDERS)

# A media-free submission has no signed URLs for the provider to fetch later,
# so releasing the worker cannot race an expiring upload.
TEXT_ONLY = "text_only"
WITH_MEDIA = "with_media"


# How long a call waits before re-checking whether its account is back.
ACCOUNT_MISMATCH_RETRY_SECONDS = 300


class WanAdapterError(RuntimeError):
    pass


class WanNotSplittable(WanAdapterError):
    """This request cannot be split safely and must run the original path.

    Raised only before anything is staged, so the node may still run its
    original synchronous code.
    """


class WanSubmissionError(WanAdapterError):
    """A managed submission did not produce a task id.

    Every subclass is raised after the call was staged, so the node must never
    fall back to its synchronous path: that would be a second paid request.
    """

    phase = ""


class WanSubmissionNotSent(WanSubmissionError):
    """Failed before the paid request left this machine (upload, validation)."""


class WanSubmissionRejected(WanSubmissionError):
    """The provider answered and definitely refused the task."""


class WanSubmissionUnknown(WanSubmissionError):
    """The request may have reached the provider; never resend it automatically."""


# Provider name -> (base error class, uncertain-submission class) in its module.
# Matching on concrete classes, not on substrings of their names, keeps an
# unrelated exception from being mistaken for a definite refusal.
SUBMISSION_ERRORS = {
    "opc": ("OpcError", "OpcSubmissionUncertain"),
    "bailian": ("BailianError", "BailianSubmissionUncertain"),
    "kuaizi": ("KuaiziError", "KuaiziSubmissionUncertain"),
    "vapeur": ("VapeurError", "VapeurSubmissionUncertain"),
}


class _Plugin:
    """A ComfyUI custom node loaded without running its __init__.py.

    The directory name (``ComfyUI-Wan3.0-API``) is not a valid module name and
    its ``__init__.py`` pulls in ComfyUI itself, so register a package
    namespace that only exposes the submodules we need.
    """

    def __init__(self, directory, name):
        self.directory = directory
        self.name = name

    def module(self, submodule):
        return importlib.import_module(f"{self.name}.{submodule}")

    @property
    def config(self):
        return self.module("config")

    @property
    def models(self):
        return self.module("models")

    @property
    def nodes(self):
        return self.module("nodes")


def _load(plugin_dir=None):
    directory = os.path.abspath(plugin_dir or PLUGIN_DIR)
    if not os.path.isdir(directory):
        raise WanNotSplittable(f"Wan 插件目录不存在：{directory}")
    name = "account_manager_wan_plugin"
    if name not in sys.modules:
        package = types.ModuleType(name)
        package.__path__ = [directory]
        sys.modules[name] = package
    plugin = _Plugin(directory, name)
    try:
        plugin.config.load_json_config()
    except Exception as error:  # pragma: no cover - depends on the deployment
        raise WanAdapterError(f"无法加载 Wan 插件 {directory}：{error}") from error
    return plugin


class WanAdapter:
    """Submit a Wan task and collect its result without blocking a worker."""

    def __init__(self, ledger, plugin_dir=None, lease_owner="wan-poller"):
        self.ledger = ledger
        self.plugin_dir = plugin_dir or PLUGIN_DIR
        self.lease_owner = lease_owner
        self._package = _load(self.plugin_dir)

    # -- provider plumbing ------------------------------------------------

    def provider(self):
        config = self._package.config.load_json_config()
        return self._package.config.load_provider(config)

    def _module(self, provider):
        if provider not in PROVIDERS:
            raise WanNotSplittable(f"供应商 {provider} 不支持任务号型拆分")
        name = PROVIDERS[provider][0]
        return self._package.module(name)

    def _client(self, provider):
        _, client_name, loader, _ = PROVIDERS[provider]
        config = self._package.config.load_json_config()
        api_config = getattr(self._package.config, loader)(config)
        return getattr(self._module(provider), client_name)(api_config), api_config

    def _validate(self, provider, request, media_count):
        """Refuse anything whose upload would expire while we are not waiting.

        The plugin only asserts this for the synchronous path: it requires the
        signed URL to outlive max_wait_seconds + 600. When the worker is
        released we may return much later, so a request that carries media is
        only split when the signature outlives the whole time we allow a call
        to stay open.
        """
        if media_count == 0:
            return
        config = self._package.config.load_json_config()
        oss = self._package.config.load_oss_config(config)
        _, _, loader, _ = PROVIDERS[provider]
        api_config = getattr(self._package.config, loader)(config)
        needed = max(int(api_config.max_wait_seconds), 3600) + 600
        if int(oss.signed_url_expires) < needed:
            raise WanNotSplittable(
                f"素材签名有效期 {oss.signed_url_expires}s 覆盖不了异步等待需要的 {needed}s"
            )

    def split_mode(self, media_count):
        return TEXT_ONLY if media_count == 0 else WITH_MEDIA

    # -- node-facing results ---------------------------------------------

    def result_pending(self):
        """A VideoResult whose fields are blockers, so the node signals 'waiting'.

        The nodes do ``result.video_url, ... = _generate(...)`` and return that
        tuple; core turns each ExecutionBlocker into a blocked output.
        """
        from comfy_execution.graph import ExecutionBlocker

        models = self._package.models
        blocked = ExecutionBlocker(None)
        return models.VideoResult(
            video_url=blocked,
            video_id=blocked,
            task_id=blocked,
            request_id="",
            status="WAITING",
            raw={},
        )

    def result_ok(self, refs):
        models = self._package.models
        return models.VideoResult(
            video_url=refs["video_url"],
            video_id=refs.get("video_id", ""),
            task_id=refs.get("task_id", ""),
            request_id=refs.get("request_id", ""),
            status=refs.get("status", "SUCCEEDED"),
            raw={"last_frame_url": refs["last_frame_url"]} if "last_frame_url" in refs else {},
        )

    def _upload_media(self, request, media):
        """Upload reference media and return the object keys the provider will fetch.

        The keys are recorded so the collect step can delete them once the
        provider has finished; nothing may be cleaned up before that, because
        the provider pulls the signed URLs after we have released the worker.
        """
        oss = self._package.config.load_oss_config(self._package.config.load_json_config())
        uploaded_keys = []
        oss_client = self._package.module("oss_client")
        keys_module = self._package.nodes
        with oss_client.OssClient(oss) as client:
            for blob, category, usage in media:
                object_key = keys_module._object_key(oss.prefix, request.session_id, blob.extension)
                try:
                    result = client.upload(object_key, blob, timeout=120)
                except Exception as error:
                    raise WanAdapterError(f"OSS 素材上传失败：{error}") from error
                uploaded_keys.append(result.object_key)
                request.file_infos.append(keys_module._file_info(result.url, category, usage))
        return uploaded_keys

    def cleanup_media(self, object_keys):
        """Delete uploaded reference media after the call is finished."""
        if not object_keys:
            return 0
        oss = self._package.config.load_oss_config(self._package.config.load_json_config())
        removed = 0
        try:
            with self._package.module("oss_client").OssClient(oss) as client:
                for key in object_keys:
                    try:
                        client.delete(key)
                        removed += 1
                    except Exception:
                        pass
        except Exception:
            return removed
        return removed

    # -- submit -----------------------------------------------------------

    def submit(
        self,
        prompt_id,
        owner_id,
        node_id,
        list_index,
        operation_index,
        request,
        media=(),
        adapter_version="1",
        prompt_required=False,
        provider=None,
    ):
        """Hand the task to the provider and return the ledger row.

        The intent is written before the request leaves, and the provider id is
        stored immediately after. A submission whose outcome we never learned
        is recorded as unknown, never retried here.
        """
        provider = provider or self.provider()
        if provider not in PROVIDERS:
            raise WanNotSplittable(f"供应商 {provider} 不支持任务号型拆分")
        media = list(media or [])
        self._validate(provider, request, len(media))

        fingerprint = self._fingerprint(request, media, provider)
        account_ref = self._account_ref(provider)
        call = self.ledger.stage(
            prompt_id=prompt_id,
            owner_id=owner_id,
            node_id=str(node_id),
            list_index=list_index,
            operation_index=operation_index,
            provider=provider,
            adapter_version=adapter_version,
            request_fingerprint=fingerprint,
            input_refs={
                "mode": self.split_mode(len(media)),
                "media": len(media),
                "oss_keys": [],
                "account_ref": account_ref,
            },
        )
        if call["state"] != "staged":
            return call

        call_id = call["call_id"]
        started = self.ledger.begin_submission(call_id, self.lease_owner)
        lease = (self.lease_owner, started["generation"])
        object_keys = []
        try:
            if media:
                # Upload after the intent is written, so a crash mid-upload is
                # still attributable to a known call rather than orphaned files.
                object_keys = self._upload_media(request, media)
                if object_keys:
                    self.ledger.record_media(call_id, object_keys)
            client_context = self._client(provider)[0]
        except Exception as error:
            # Nothing has been sent to the provider yet.
            self._fail_cleanly(call_id, error, object_keys, WanSubmissionNotSent, "preparing", lease)

        # Refuses if another process took the call over meanwhile.
        self.ledger.mark_posting(call_id, self.lease_owner, lease[1])
        try:
            with client_context as client:
                submission = client.create_video(request, prompt_required=prompt_required)
            task_id = str(getattr(submission, "task_id", "") or "").strip()
            if not task_id:
                raise RuntimeError("供应商返回的提交结果缺少任务号")
        except Exception as error:
            kind = self._classify(provider, error)
            if kind is WanSubmissionUnknown:
                detail = f"{type(error).__name__}: {error}"
                try:
                    self.ledger.record_submission_unknown(call_id, detail, lease=lease)
                except ValueError:
                    pass  # already settled by whoever took the lease over
                # Uploaded media stays: the provider may still fetch it.
                failure = WanSubmissionUnknown(
                    f"视频任务提交结果未知，已停止自动重试以免重复扣费：{detail}"
                )
                failure.phase = "posting"
                raise failure from error
            self._fail_cleanly(call_id, error, object_keys, kind, "posting", lease)
        try:
            return self.ledger.record_submitted(call_id, task_id, lease=lease, request_id=submission.request_id)
        except Exception as error:
            # The provider has the task; keep its id as reconciliation evidence.
            detail = f"任务号 {task_id} 已返回但登记失败：{type(error).__name__}: {error}"
            try:
                self.ledger.record_submission_unknown(call_id, detail, lease=lease)
            except Exception:
                pass
            failure = WanSubmissionUnknown(f"视频任务已提交但未能登记，已停止自动重试：{detail}")
            failure.phase = "posted"
            raise failure from error

    def _classify(self, provider, error):
        """Decide what a create_video() failure proves about the provider.

        - the provider's uncertain-submission error: unknown;
        - the provider's own error otherwise: an answered, definite refusal;
        - a plain ValueError: the plugin's request validation, raised before
          the POST;
        - anything else: unknown, because it may have happened after the POST.
        """
        if provider == "happywan":
            provider = "bailian"
        names = SUBMISSION_ERRORS.get(provider)
        module = self._module(provider) if names else None
        base = getattr(module, names[0], None) if module else None
        uncertain = getattr(module, names[1], None) if module else None
        if isinstance(uncertain, type) and isinstance(error, uncertain):
            return WanSubmissionUnknown
        if isinstance(base, type) and isinstance(error, base):
            return WanSubmissionRejected
        if type(error) is ValueError:
            return WanSubmissionNotSent
        return WanSubmissionUnknown

    def _fail_cleanly(self, call_id, error, object_keys, kind, phase, lease=None):
        detail = f"{type(error).__name__}: {error}"
        try:
            self.ledger.finish(call_id, False, error=detail, lease=lease)
        except ValueError:
            # Taken over: the new holder decides about the media.
            object_keys = []
        # A definite failure means the provider never kept the media.
        self.cleanup_media(object_keys)
        failure = kind(detail)
        failure.phase = phase
        raise failure from error

    def reconcile_interrupted(self):
        """Settle submissions left behind by a dead process; clean safe uploads."""
        settled = self.ledger.reconcile_interrupted(providers=TASK_ID_PROVIDERS)
        for call in settled:
            if call and call["state"] == "failed":
                self.cleanup_media(_oss_keys(call))
        return settled

    # -- poll -------------------------------------------------------------

    def poll(self, call_id):
        """Read the provider once and close the call when it is finished."""
        call = self.ledger.get(call_id)
        if not call:
            raise KeyError(call_id)
        if call["state"] not in ("polling", "receiving"):
            return call
        claimed = self.ledger.take_lease(call_id, self.lease_owner, "polling")
        if claimed is None:
            return call
        lease = (self.lease_owner, claimed["generation"])
        try:
            return self._poll_held(claimed, lease)
        except ValueError as error:
            # Another poller took over while this one was waiting on the
            # provider; its answer wins and ours is dropped.
            if not isinstance(error, self._stale_lease):
                raise
            return self.ledger.get(call_id)

    @property
    def _stale_lease(self):
        return getattr(self.ledger, "StaleLease", None) or ()

    def refresh_video_url(self, call):
        """Query only the existing task using its original provider and account."""
        provider = call["provider"]
        task_id = call.get("provider_task_id")
        inputs = _input_refs(call)
        if (call["state"] != "succeeded" or not task_id or not inputs.get("account_ref")
                or inputs["account_ref"] != self._account_ref(provider)):
            return None
        with self._client(provider)[0] as client:
            detail = client.describe_task(task_id)
            if client.check_task(detail, task_id) != "SUCCEEDED":
                return None
        submission = self._package.models.TaskSubmission(task_id, inputs.get("request_id", ""))
        result = getattr(self._module(provider), PROVIDERS[provider][3])(detail, submission)
        if result.task_id == task_id and result.video_url.startswith("https://"):
            return result.video_url
        return None

    def _poll_held(self, call, lease):
        call_id = call["call_id"]

        provider = call["provider"]
        recorded = _input_refs(call).get("account_ref")
        if recorded and recorded != self._account_ref(provider):
            # The task belongs to the account it was submitted with. Querying
            # it with other credentials would read "not found" as a failure;
            # keep it open until the original account configuration is back.
            return self.ledger.record_poll(
                call_id,
                time.time() + ACCOUNT_MISMATCH_RETRY_SECONDS,
                provider_state=call.get("provider_state") or "",
                error="供应商账号配置已变更，待恢复提交时的账号配置后继续查询",
                lease=lease,
            )
        module = self._module(provider)
        _, _, _, parser_name = PROVIDERS[provider]
        parser = getattr(module, parser_name)
        task_id = call["provider_task_id"]
        try:
            with self._client(provider)[0] as client:
                detail = client.describe_task(task_id)
                status = client.check_task(detail, task_id)
        except Exception as error:
            transient = "Transient" in type(error).__name__ or "Uncertain" in type(error).__name__
            if transient:
                return self.ledger.record_poll(
                    call_id,
                    self._next_poll(call),
                    provider_state=call.get("provider_state") or "",
                    error=f"{type(error).__name__}: {error}",
                    lease=lease,
                )
            return self.ledger.finish(call_id, False, error=f"{type(error).__name__}: {error}", lease=lease)

        if status != "SUCCEEDED":
            return self.ledger.record_poll(call_id, self._next_poll(call), provider_state=status, lease=lease)

        submission = self._package.models.TaskSubmission(task_id, _input_refs(call).get("request_id", ""))
        try:
            result = parser(detail, submission)
        except Exception as error:
            return self.ledger.finish(call_id, False, error=f"{type(error).__name__}: {error}", lease=lease)
        refs = {
            "video_url": result.video_url,
            "video_id": result.video_id,
            "task_id": result.task_id,
            "request_id": result.request_id,
        }
        if provider == "happywan":
            refs["last_frame_url"] = result.last_frame_url
        return self.ledger.finish(call_id, True, result_refs=refs, lease=lease, provider_state=status)

    # -- helpers ----------------------------------------------------------

    def _next_poll(self, call):
        attempts = int(call.get("poll_attempts") or 0)
        base = self._package.config.load_json_config()
        _, _, loader, _ = PROVIDERS[call["provider"]]
        config = getattr(self._package.config, loader)(base)
        interval = float(config.poll_interval)
        return time.time() + min(interval * 2 ** min(attempts, 5), 60.0)

    def _account_ref(self, provider):
        """A stable, non-secret reference to the account a call is billed to."""
        _, _, loader, _ = PROVIDERS[provider]
        config = getattr(self._package.config, loader)(self._package.config.load_json_config())
        identity = "|".join((
            provider,
            str(getattr(config, "base_url", "") or ""),
            str(getattr(config, "api_key", "") or ""),
        ))
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _fingerprint(request, media, provider):
        payload = {
            "prompt": request.prompt,
            "resolution": request.resolution,
            "duration": request.duration,
            "media": len(media),
            # Same count with different images is a different paid request.
            "media_digests": [
                [
                    hashlib.sha256(bytes(getattr(blob, "data", b"") or b"")).hexdigest(),
                    str(category),
                    str(usage),
                ]
                for blob, category, usage in media
            ],
            "file_infos": list(getattr(request, "file_infos", None) or []),
        }
        if provider == "happywan":
            payload.update(model=getattr(request, "model", "happywan-preview"), ratio=request.ratio, audio=request.audio,
                           reference_task_type=request.reference_task_type, return_last_frame=request.return_last_frame)
        else:
            payload.update(model=request.model_version, ratio=request.aspect_ratio, negative=request.negative_prompt,
                           enhance=request.enhance_prompt, seed=request.seed, super_resolution=request.super_resolution,
                           audio=request.audio_generation)
        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


def _input_refs(call):
    try:
        refs = json.loads(call.get("input_refs") or "{}")
    except (TypeError, ValueError):
        return {}
    return refs if isinstance(refs, dict) else {}


def _oss_keys(call):
    keys = _input_refs(call).get("oss_keys") or []
    return keys if isinstance(keys, list) else []
