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
from .wan_adapter import WanNotSplittable
from .checkpoint_registry import DEFAULT_SIDE_EFFECT_PATTERNS, LOST, NEVER_PUBLISHED, upstream_side_effects

WAN_NODE_CLASSES = (
    "Wan 3.0 API Text To Video",
    "Wan 3.0 API Reference To Video",
    "Wan 3.0 API Frame To Video",
)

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
    def __init__(self, routes, root, ledger=None, adapter=None, enabled=True, registry=None,
                 side_effect_patterns=DEFAULT_SIDE_EFFECT_PATTERNS):
        self.routes = routes
        self.scheduler = routes.scheduler
        self.sessions = routes.sessions
        # The ledger is passed in: the routes object owns Agent tasks, not this.
        self.ledger = ledger if ledger is not None else getattr(routes, "cloud_calls", None)
        self.adapter = adapter
        self.root = Path(root)
        self.registry = registry
        self.side_effect_patterns = tuple(side_effect_patterns or ())
        self.enabled = bool(enabled and self.ledger is not None and adapter is not None)

    # -- checkpoint wiring ------------------------------------------------

    def checkpoint(self, prompt_id, prompt):
        if not self.enabled:
            return None
        if not any(
            isinstance(node, dict) and node.get("class_type") in WAN_NODE_CLASSES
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
            if isinstance(node, dict) and node.get("class_type") in WAN_NODE_CLASSES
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

    def submit(self, request, media=None, prompt_required=False):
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
            )
        except WanNotSplittable:
            # Refused before anything was staged: the node's original
            # synchronous path is still the only path for this call.
            return None
        return self._answer(call, checkpoint)

    def _answer(self, call, checkpoint):
        """Return a VideoResult the node can unpack, or a waiting one."""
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

    def has_prompt(self, prompt_id):
        return bool(self.enabled and self.ledger.by_prompt(prompt_id))

    def suspend(self, prompt_id, port):
        job = self.scheduler.get_job(prompt_id)
        if not self.has_prompt(prompt_id) and not (job and job.get('disk_wait')):
            return False
        self.scheduler.suspend(prompt_id, port)
        return True

    def cancel_staged(self, prompt_id):
        if not self.enabled:
            return 0
        cancelled = 0
        for call in self.ledger.by_prompt(prompt_id):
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
        calls = self.ledger.by_prompt(prompt_id)
        if not calls:
            return None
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


class WorkflowDispatcher:
    """One checkpoint factory that lets each provider claim its own prompts.

    Access control holds a single object and calls checkpoint / suspend /
    cancel_staged / reconcile on it, so this stands in for AgentWorkflow rather
    than sitting beside it. Anything a provider does not implement is a no-op.
    """

    def __init__(self, providers, resume_interval=2.0):
        self.providers = [p for p in providers if p is not None]
        self.resume_interval = float(resume_interval)
        self._last_resume = float("-inf")

    def checkpoint(self, prompt_id, prompt):
        for provider in self.providers:
            checkpoint = provider.checkpoint(prompt_id, prompt)
            if checkpoint is not None:
                return checkpoint
        return None

    def suspend(self, prompt_id, port):
        for provider in self.providers:
            if provider.suspend(prompt_id, port):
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
