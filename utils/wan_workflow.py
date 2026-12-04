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
from contextlib import closing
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

    def before_download(self, size):
        context = self._context()
        if context is not None and context[2].storage is not None:
            context[2].storage.before_write(context[0], size, delivery=True)

    def downloaded(self, size):
        context = self._context()
        if context is not None and context[2].storage is not None:
            context[2].storage.written(context[0], size)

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

    def resume_ready(self):
        """Resume every waiting prompt whose calls have all settled."""
        resumed = 0
        for prompt_id in self.ledger.prompts_ready_to_resume():
            job = self.scheduler.get_job(prompt_id)
            if job and job["status"] == "waiting" and self.scheduler.resume(prompt_id):
                resumed += 1
        if self.scheduler.disk_budget is not None:
            with closing(self.scheduler._connect()) as db:
                waiting = db.execute("SELECT prompt_id FROM scheduler_jobs WHERE status='waiting' "
                                     "AND disk_wait IS NOT NULL").fetchall()
            for row in waiting:
                if self.scheduler.disk_budget.before_submit(row[0]) and self.scheduler.resume(row[0]):
                    resumed += 1
        return resumed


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

    def __init__(self, providers):
        self.providers = [p for p in providers if p is not None]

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
