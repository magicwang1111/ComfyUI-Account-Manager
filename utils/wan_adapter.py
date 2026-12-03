"""Split a Wan video node into submit and collect so the worker is freed.

The provider plugins already separate the three steps that matter:
``create_video()`` returns a task id, ``describe_task()`` reads its state, and
``video_result()`` extracts the URL. The node blocks only because
``wait_for_task()`` sleeps in a loop inside the worker.

This module drives those same client methods from outside the worker and
records every step in the cloud call ledger, so a released worker is never the
same thing as a forgotten paid request.
"""

import importlib
import os
import sys
import types

PLUGIN_DIR = os.getenv(
    "ACCOUNT_MANAGER_WAN_PLUGIN_DIR",
    "/mnt/ComfyUI/custom_nodes/ComfyUI-Wan3.0-API",
)

# Provider name -> (module, client attribute, config loader, result parser)
PROVIDERS = {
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


class WanAdapterError(RuntimeError):
    pass


class WanNotSplittable(WanAdapterError):
    """This request cannot be split safely and must run the original path."""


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
    ):
        """Hand the task to the provider and return the ledger row.

        The intent is written before the request leaves, and the provider id is
        stored immediately after. A submission whose outcome we never learned
        is recorded as unknown, never retried here.
        """
        provider = self.provider()
        if provider not in PROVIDERS:
            raise WanNotSplittable(f"供应商 {provider} 不支持任务号型拆分")
        media = list(media or [])
        self._validate(provider, request, len(media))
        if media:
            # Uploading is the plugin's job and it needs the OSS client; keep
            # this path out of the first version rather than half-support it.
            raise WanNotSplittable("带素材的提交暂未拆分，先走原节点")

        fingerprint = self._fingerprint(request, media)
        call = self.ledger.stage(
            prompt_id=prompt_id,
            owner_id=owner_id,
            node_id=str(node_id),
            list_index=list_index,
            operation_index=operation_index,
            provider=provider,
            adapter_version=adapter_version,
            request_fingerprint=fingerprint,
            input_refs={"mode": self.split_mode(len(media)), "media": len(media)},
        )
        if call["state"] != "staged":
            return call

        self.ledger.begin_submission(call["call_id"], self.lease_owner)
        module = self._module(provider)
        try:
            with self._client(provider)[0] as client:
                submission = client.create_video(request, prompt_required=True)
        except Exception as error:
            # The request may have reached the provider; only an explicit
            # pre-flight refusal is safe to treat as a clean failure. An
            # uncertain submission is recorded and then re-raised, so the
            # caller cannot mistake it for a normal one.
            name = type(error).__name__
            if "Uncertain" in name:
                self.ledger.record_submission_unknown(call["call_id"], f"{name}: {error}")
                raise
            try:
                self.ledger.finish(call["call_id"], False, error=f"{name}: {error}")
            except ValueError:
                pass
            raise
        del module
        return self.ledger.record_submitted(call["call_id"], submission.task_id)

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

        provider = call["provider"]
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
                )
            return self.ledger.finish(call_id, False, error=f"{type(error).__name__}: {error}")

        if status != "SUCCEEDED":
            return self.ledger.record_poll(call_id, self._next_poll(call), provider_state=status)

        submission = self._package.models.TaskSubmission(task_id, call.get("provider_task_id") or "")
        try:
            result = parser(detail, submission)
        except Exception as error:
            return self.ledger.finish(call_id, False, error=f"{type(error).__name__}: {error}")
        return self.ledger.finish(
            call_id,
            True,
            result_refs={
                "video_url": result.video_url,
                "video_id": result.video_id,
                "task_id": result.task_id,
                "request_id": result.request_id,
            },
        )

    # -- helpers ----------------------------------------------------------

    def _next_poll(self, call):
        import time

        attempts = int(call.get("poll_attempts") or 0)
        base = self._package.config.load_json_config()
        _, _, loader, _ = PROVIDERS[call["provider"]]
        config = getattr(self._package.config, loader)(base)
        interval = float(config.poll_interval)
        return time.time() + min(interval * 2 ** min(attempts, 5), 60.0)

    @staticmethod
    def _fingerprint(request, media):
        import hashlib
        import json

        payload = {
            "model": request.model_version,
            "prompt": request.prompt,
            "resolution": request.resolution,
            "ratio": request.aspect_ratio,
            "duration": request.duration,
            "negative": request.negative_prompt,
            "enhance": request.enhance_prompt,
            "seed": request.seed,
            "super_resolution": request.super_resolution,
            "audio": request.audio_generation,
            "media": len(media),
        }
        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()
