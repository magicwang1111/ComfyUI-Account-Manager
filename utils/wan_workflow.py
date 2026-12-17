"""Let a Wan node hand its wait to the poller and free the worker.

This follows the suspend/resume path the Agent node already uses: the node marks
the checkpoint as waiting and returns a blocker, ComfyUI reports
``execution_waiting``, the queue suspends the prompt and the worker is released.
When the poller sees the provider finish, the prompt is resumed and the node
re-executes — this time finding the settled call instead of paying again.

The node is asked twice, in this order:

1. ``replay()`` before it reads or uploads any media. A finished call answers
   here, so a resume never re-uploads reference images.
2. ``submit()`` once the request and its media exist.

Both return ``None`` when the prompt is not managed, leaving the node's original
synchronous behaviour untouched.
"""

import hashlib
import json
import time
from pathlib import Path

from comfy_execution.checkpoint import current_checkpoint
from comfy_execution.graph import ExecutionBlocker
from comfy_execution.utils import get_executing_context

from .workflow_checkpoint import WorkflowCheckpoint
from .wan_adapter import TASK_ID_PROVIDERS, WanNotSplittable
from .checkpoint_registry import DEFAULT_SIDE_EFFECT_PATTERNS, LOST, NEVER_PUBLISHED, upstream_side_effects

WAN_NODE_CLASSES = (
    "HappyWan Preview Text To Video",
    "HappyWan Preview Frame To Video",
    "HappyWan Preview Reference To Video",
    "Wan 3.0 API Text To Video",
    "Wan 3.0 API Reference To Video",
    "Wan 3.0 API Frame To Video",
)

DOWNLOAD_WAIT_SECONDS = 30
TERMINAL = ("succeeded", "failed", "cancelled")
PENDING = ("staged", "submitting", "polling", "receiving")
SETTLED = TERMINAL + ("submission_unknown",)


def resume_waiting(scheduler, providers):
    """The single place that decides whether a waiting prompt resumes.

    Every provider reports on the current wait of each suspended prompt:
    None (not involved), 'pending' or 'ready'. The prompt resumes only when
    no provider is pending, at least one is involved or a disk wait has
    cleared, and only once per wait round: ``scheduler.resume`` moves
    waiting -> queued for the round it was judged in, so a late check from a
    previous round, or two instances checking at once, enqueue it once.

    Policy for a failed branch: the prompt waits until every call of the
    round has settled, then resumes once and the failed node reports its
    error. Other accepted calls keep being polled and keep their results.
    """
    resumed = 0
    budget = getattr(scheduler, "disk_budget", None)
    for job in scheduler.waiting_jobs():
        prompt_id = job["prompt_id"]
        states = []
        for provider in providers:
            report = getattr(provider, "wait_state", None)
            if report is not None:
                states.append(report(prompt_id))
        if "pending" in states:
            continue
        if job.get("disk_wait"):
            if budget is None or not budget.before_submit(prompt_id):
                continue
        elif "ready" not in states:
            continue  # no provider owns this wait
        if scheduler.resume(prompt_id, expected_round=job.get("wait_round")):
            resumed += 1
    return resumed


def pending_outputs(count=3):
    return tuple(ExecutionBlocker(None) for _ in range(count))


def _refs(call):
    raw = call.get("result_refs")
    if not raw:
        return None
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict) or not value.get("video_url"):
        return None
    return value


class WanWorkflow:
    # Node types this workflow hook manages, and the ledger providers its calls
    # are recorded under. Subclasses for other providers override both.
    NODE_CLASSES = WAN_NODE_CLASSES
    PROVIDERS = TASK_ID_PROVIDERS

    def __init__(self, routes, root, ledger=None, adapter=None, enabled=True, registry=None,
                 side_effect_patterns=DEFAULT_SIDE_EFFECT_PATTERNS, managed_classes=None):
        self.routes = routes
        self.scheduler = routes.scheduler
        self.sessions = routes.sessions
        # The ledger is passed in: the routes object owns Agent tasks, not this.
        self.ledger = ledger if ledger is not None else getattr(routes, "cloud_calls", None)
        self.adapter = adapter
        self.root = Path(root)
        self.registry = registry
        self.side_effect_patterns = tuple(side_effect_patterns or ())
        # Every node type whose paid call is answered from the ledger on
        # resume, across providers. Upstream side effects are checked against
        # all of them, whichever provider created the checkpoint.
        self.managed_classes = tuple(managed_classes or self.NODE_CLASSES)
        self.enabled = bool(enabled and self.ledger is not None and adapter is not None)

    # -- checkpoint wiring ------------------------------------------------

    def checkpoint(self, prompt_id, prompt):
        if not self.enabled:
            return None
        if not any(
            isinstance(node, dict) and node.get("class_type") in self.NODE_CLASSES
            for node in prompt.values()
        ):
            return None
        job = self.scheduler.get_job(prompt_id)
        if not job or job["status"] != "running":
            return None

        directory = Path(self.root) / hashlib.sha256(prompt_id.encode()).hexdigest()
        has_manifest = (directory / "manifest.json").exists()
        resuming, lost_reason = self._resume_decision(prompt_id, prompt, has_manifest)
        if self.registry is not None:
            self.registry.begin_run(prompt_id)
        checkpoint = WorkflowCheckpoint(
            self.root, prompt_id, resuming=resuming, registry=self.registry, lost_reason=lost_reason,
        )
        checkpoint.storage = self.scheduler.disk_budget
        return checkpoint

    def _resume_decision(self, prompt_id, prompt, has_manifest):
        """Return (resuming, lost_reason) for this execution of the prompt.

        - manifest present: restore from it.
        - manifest was published before but is gone: lost. Stop instead of
          re-running upstream nodes that may have side effects.
        - never published: a first run, or a resume whose upstream nodes all
          came from the in-process cache. Re-running upstream is allowed —
          the paid Wan call is answered from the ledger — unless the upstream
          contains a node whose re-execution repeats an external side effect
          (asset creation, upload, voice creation).

        A resuming checkpoint without a manifest raises ``lost_reason`` on the
        first restore, which fails the prompt before any node runs again.
        """
        if has_manifest:
            return True, None
        state = self.registry.classify(prompt_id, False) if self.registry is not None else NEVER_PUBLISHED
        if state == LOST:
            reason = "工作流检查点清单曾发布但已丢失；已付费调用保留在台账中，停止自动重放上游节点。"
            self.registry.mark_lost(prompt_id, reason)
            return True, reason
        if not self.ledger.by_prompt(prompt_id):
            return False, None  # first run: nothing to replay
        wan_nodes = [
            node_id for node_id, node in prompt.items()
            if isinstance(node, dict) and node.get("class_type") in self.managed_classes
        ]
        risky = upstream_side_effects(prompt, wan_nodes, self.side_effect_patterns)
        if risky:
            names = "、".join(f"{node_id}（{class_type}）" for node_id, class_type in risky)
            reason = (f"工作流检查点从未生成，上游含有副作用节点 {names}；"
                      "为避免重复创建或上传，停止自动重放，已付费调用保留在台账中。")
            if self.registry is not None:
                self.registry.mark_lost(prompt_id, reason)
            return True, reason
        return False, None

    def _context(self):
        context = get_executing_context()
        checkpoint = current_checkpoint()
        if context is None or checkpoint is None or checkpoint.prompt_id != context.prompt_id:
            return None
        list_index = int(getattr(context, "list_index", None) or 0)
        return context.prompt_id, str(context.node_id), list_index, checkpoint

    @staticmethod
    def _operation(checkpoint, node_id, list_index, claim):
        """Number the paid calls one node item makes within one execution.

        A node may call the provider more than once per list item, so the node
        id alone does not identify a call. The checkpoint object lives for one
        execution of the prompt, so counting on it restarts at 0 on every
        resume and replays the same numbers in the same order.

        ``replay()`` allocates the next number and leaves it pending; the
        ``submit()`` that follows for the same request uses that number
        instead of allocating another.
        """
        counters = getattr(checkpoint, "_wan_operations", None)
        if counters is None:
            counters = {}
            setattr(checkpoint, "_wan_operations", counters)
        pending = getattr(checkpoint, "_wan_pending", None)
        if pending is None:
            pending = {}
            setattr(checkpoint, "_wan_pending", pending)
        key = (node_id, list_index)
        if not claim and key in pending:
            return pending.pop(key)
        index = counters.get(key, -1) + 1
        counters[key] = index
        if claim:
            pending[key] = index
        return index

    # -- node entry -------------------------------------------------------

    def replay(self):
        """Answer before any media is read: finished result, or 'wait'.

        Returns None when there is nothing to replay, so the node continues and
        builds its request normally.
        """
        if not self.enabled:
            return None
        context = self._context()
        if context is None:
            return None
        prompt_id, node_id, list_index, checkpoint = context
        operation_index = self._operation(checkpoint, node_id, list_index, claim=True)
        call = self.ledger.find(prompt_id, node_id, list_index, operation_index)
        if call is None:
            return None
        self._operation(checkpoint, node_id, list_index, claim=False)
        return self._answer(call, checkpoint)

    def submit(self, request, media=None, prompt_required=False, provider=None):
        """Hand the call to the provider, then hold the prompt."""
        if not self.enabled:
            return None
        context = self._context()
        if context is None:
            return None
        prompt_id, node_id, list_index, checkpoint = context
        operation_index = self._operation(checkpoint, node_id, list_index, claim=False)

        call = self.ledger.find(prompt_id, node_id, list_index, operation_index)
        if call is not None:
            return self._answer(call, checkpoint)

        if checkpoint.storage is not None and not checkpoint.storage.before_submit(prompt_id):
            checkpoint.waiting = True
            return self.adapter.result_pending()

        owner = self.sessions._local_owner(prompt_id)
        if not owner:
            raise ValueError("无法取得当前视频任务所属账号。")
        try:
            call = self.adapter.submit(
                prompt_id=prompt_id,
                owner_id=owner,
                node_id=node_id,
                list_index=list_index,
                operation_index=operation_index,
                request=request,
                media=media or (),
                prompt_required=prompt_required,
                provider=provider,
            )
        except WanNotSplittable:
            # Refused before anything was staged: the node's original
            # synchronous path is still the only path for this call.
            return None
        return self._answer(call, checkpoint)

    def _require_call_owner(self, call):
        owner = self.sessions._local_owner(call["prompt_id"])
        if not owner or owner != call["owner_id"]:
            raise PermissionError("Cloud call does not belong to this execution")

    def _answer(self, call, checkpoint):
        """Return a VideoResult the node can unpack, or a waiting one."""
        self._require_call_owner(call)
        state = call["state"]
        if state == "succeeded":
            refs = _refs(call)
            if refs is None:
                raise ValueError("云端调用已完成但缺少结果引用。")
            self.adapter.cleanup_media(_media_keys(call))
            return self.adapter.result_ok(refs)
        if state == "failed":
            raise ValueError(call.get("error") or "视频生成失败。")
        if state == "submission_unknown":
            raise ValueError(
                "视频任务提交结果未知，已停止自动重试以免重复扣费；请人工核对后再处理。"
            )
        checkpoint.waiting = True
        return self.adapter.result_pending()

    # -- queue side -------------------------------------------------------

    def _delivery_call(self, url):
        context = self._context() if self.enabled else None
        if not context:
            return None
        digest = hashlib.sha256(url.encode()).hexdigest()
        for call in self._calls(context[0]):
            refs = _refs(call)
            if call["state"] == "succeeded" and refs and (
                    refs["video_url"] == url or refs.get("original_url_hash") == digest):
                self._require_call_owner(call)
                return call, refs, context[3]
        return None

    def refresh_video_url(self, url):
        matched = self._delivery_call(url)
        if not matched:
            return None
        call, refs, _ = matched
        if refs["video_url"] != url:
            return refs["video_url"]  # checkpoint contains the pre-refresh URL
        try:
            fresh = self.adapter.refresh_video_url(call)
        except Exception as exc:
            # Provider errors may contain credentials or a signed URL.
            raise RuntimeError(f"查询原视频任务失败（{type(exc).__name__}），未重复生成。") from None
        if not fresh or fresh == url:
            return None
        original = refs.get("original_url_hash") or hashlib.sha256(url.encode()).hexdigest()
        if self.ledger.update_video_delivery(call, video_url=fresh, original_url_hash=original):
            return fresh
        return None

    def defer_video_download(self, url):
        matched = self._delivery_call(url)
        if not matched:
            return None
        call, refs, checkpoint = matched
        if "download_retry_at" in refs:
            return None  # only one extra round, including across restarts
        if not self.ledger.update_video_delivery(call, download_retry_at=time.time() + DOWNLOAD_WAIT_SECONDS):
            return None
        checkpoint.waiting = True
        return pending_outputs(1)

    def _storage(self):
        context = self._context()
        if context is None:
            return None, None
        prompt_id, _, _, checkpoint = context
        return prompt_id, checkpoint.storage

    def before_download(self, size):
        prompt_id, storage = self._storage()
        if storage is not None:
            storage.before_write(prompt_id, size, delivery=True)

    def downloaded(self, size):
        prompt_id, storage = self._storage()
        if storage is not None:
            storage.written(prompt_id, size)

    def _calls(self, prompt_id):
        """This provider's calls for the prompt; other providers report their own."""
        providers = set(self.PROVIDERS)
        return [call for call in self.ledger.by_prompt(prompt_id) if call.get("provider") in providers]

    def has_prompt(self, prompt_id):
        return bool(self.enabled and self._calls(prompt_id))

    def suspend(self, prompt_id, port, **ownership):
        job = self.scheduler.get_job(prompt_id)
        if not self.has_prompt(prompt_id) and not (job and job.get('disk_wait')):
            return False
        self.scheduler.suspend(prompt_id, port, **ownership)
        return True

    def cancel_staged(self, prompt_id):
        if not self.enabled:
            return 0
        cancelled = 0
        for call in self._calls(prompt_id):
            state, phase = call["state"], call.get("submit_phase")
            try:
                if state == "staged" or (state == "submitting" and phase == "preparing"):
                    self.ledger.finish(call["call_id"], False, error="prompt 已失败")
                    cancelled += 1
                elif state == "submitting":
                    # The paid request may already be with the provider.
                    self.ledger.record_submission_unknown(
                        call["call_id"], "prompt 失败时付费请求可能已发出，任务号未登记"
                    )
            except ValueError:
                pass
        return cancelled

    def wait_state(self, prompt_id):
        """None if this prompt has no Wan calls, else 'pending' or 'ready'.

        Calls from earlier rounds are settled already, so they never hold a
        later round back. An unknown submission is settled: nothing will move
        it automatically, and the resumed node reports it to the user.
        """
        if not self.enabled:
            return None
        calls = self._calls(prompt_id)
        if not calls:
            return None
        now = time.time()
        if any((_refs(call) or {}).get("download_retry_at", 0) > now for call in calls):
            return "pending"
        return "ready" if all(call["state"] in SETTLED for call in calls) else "pending"

    def resume_ready(self):
        """Resume waiting prompts this provider alone is responsible for."""
        return resume_waiting(self.scheduler, [self])


def _media_keys(call):
    try:
        refs = json.loads(call.get("input_refs") or "{}")
    except (TypeError, ValueError):
        return []
    keys = refs.get("oss_keys") or []
    return keys if isinstance(keys, list) else []


class RefusedCheckpoint(WorkflowCheckpoint):
    """A checkpoint whose every read raises, so the prompt fails before any node runs.

    Unlike a lost checkpoint, this refuses even when a manifest exists: the
    files are fine, but this instance cannot answer the prompt's paid calls.
    """

    def __init__(self, root, prompt_id, reason):
        super().__init__(root, prompt_id, resuming=True, lost_reason=reason)
        self.reason = reason

    def manifest(self):
        raise RuntimeError(self.reason)

    def save(self, node_id, entry):
        raise RuntimeError(self.reason)


class WorkflowDispatcher:
    """One checkpoint factory that lets each provider claim its own prompts.

    Access control holds a single object and calls checkpoint / suspend /
    cancel_staged / reconcile on it, so this stands in for AgentWorkflow rather
    than sitting beside it. Anything a provider does not implement is a no-op.
    """

    def __init__(self, providers, resume_interval=2.0, ledger=None):
        self.providers = [p for p in providers if p is not None]
        self.resume_interval = float(resume_interval)
        self._last_resume = float("-inf")
        # Ledger provider names this instance can answer for. A prompt whose
        # paid calls belong to any other provider must not run here.
        self.ledger = ledger if ledger is not None else next(
            (getattr(p, "ledger", None) for p in self.providers if getattr(p, "ledger", None) is not None), None)
        self.answerable = set()
        for provider in self.providers:
            names = getattr(type(provider), "PROVIDERS", ())
            if getattr(provider, "enabled", False) is True and isinstance(names, tuple):
                self.answerable.update(names)

    def _refuse_unmanaged(self, prompt_id):
        """Stop a prompt whose paid calls this instance cannot answer from the ledger.

        The scheduler may hand a resumed prompt to any instance. One without
        that provider's hook would run the node's synchronous path and pay a
        second time for a call the ledger already holds, so the prompt fails
        here, before any node runs, and is left for an instance that can
        answer it.
        """
        if self.ledger is None:
            return
        owned = {call.get("provider") for call in self.ledger.by_prompt(prompt_id)}
        missing = sorted(name for name in owned - self.answerable if name)
        if missing:
            raise RuntimeError(
                f"本实例未启用 {'、'.join(missing)} 的异步调度，不能恢复已提交的付费调用；"
                "已停止执行以免重复扣费，请在所有实例启用相同开关。")

    def checkpoint(self, prompt_id, prompt):
        try:
            self._refuse_unmanaged(prompt_id)
        except RuntimeError as refusal:
            # A checkpoint that cannot restore anything: the first cache read
            # raises the reason, so the prompt fails through the executor's
            # normal error path before any node runs.
            root = next((getattr(p, "root", None) for p in self.providers if getattr(p, "root", None)), None)
            if root is None:
                raise
            return RefusedCheckpoint(root, prompt_id, str(refusal))
        for provider in self.providers:
            checkpoint = provider.checkpoint(prompt_id, prompt)
            if checkpoint is not None:
                return checkpoint
        return None

    def suspend(self, prompt_id, port, **ownership):
        for provider in self.providers:
            if provider.suspend(prompt_id, port, **ownership):
                return True
        return False

    def cancel_staged(self, prompt_id):
        for provider in self.providers:
            cancel = getattr(provider, "cancel_staged", None)
            if cancel is not None:
                cancel(prompt_id)

    def reconcile(self):
        for provider in self.providers:
            reconcile = getattr(provider, "reconcile", None)
            if reconcile is not None:
                reconcile()
        self.resume_ready()

    def resume_ready(self):
        """Resume prompts whose current wait no provider still holds.

        Called from the claim loop and from the cloud poller; throttled so the
        claim loop does not scan the queue on every attempt.
        """
        now = time.monotonic()
        if now - self._last_resume < self.resume_interval:
            return 0
        self._last_resume = now
        schedulers = [getattr(p, "scheduler", None) for p in self.providers]
        scheduler = next((s for s in schedulers if s is not None), None)
        if scheduler is None:
            return 0
        return resume_waiting(scheduler, self.providers)
