"""Let a Seedance 2.5 Omni node hand its wait to the poller and free the worker.

Same contract as ``wan_workflow``: the node asks ``replay()`` before it reads
or uploads any reference, then ``submit()`` once its payload is built. Both
return None when the prompt is not managed, which leaves the plugin's
synchronous path untouched.

The node formats its own outputs (cost summary, URL), so this hook answers with
plain data instead of a node result:

- ``{"state": "waiting", "outputs": (blocker, blocker, blocker)}``
- ``{"state": "succeeded", "task_id", "task_info", "video_url", "context"}``

and raises for a failed or unknown call.
"""

import json

from .seedance_adapter import PROVIDERS, SeedanceNotSplittable, _input_refs, result_refs
from .wan_workflow import WanWorkflow, pending_outputs

SEEDANCE_NODE_CLASSES = (
    "ComfyUI-Seedance 2.5 Omni-to-Video",
)


class SeedanceWorkflow(WanWorkflow):
    NODE_CLASSES = SEEDANCE_NODE_CLASSES
    PROVIDERS = PROVIDERS

    def create_asset_once(self, kind, project, create):
        current = self._context() if self.enabled else None
        if current is None:
            return create()
        prompt_id, node_id, index, checkpoint = current
        path = checkpoint.path(node_id).with_suffix(f".{kind}.{index}.asset.json")
        # Reserve before the external write. Only publish its ID atomically.
        try:
            path.touch(exist_ok=False)
        except FileExistsError:
            saved = path.read_text("utf-8")
            if not saved:
                raise ValueError(
                    f"Seedance 资产操作待核对：任务 {prompt_id} 节点 {node_id}[{index}] "
                    f"{kind} 未记录结果，已停止重复创建。"
                )
            record = json.loads(saved)
            if record["project"] != project:
                raise ValueError("Seedance 资产项目已变更，请核对原任务。")
            return record["result"]

        result = create()
        if str(result.get("Id") or "").strip():
            temp = path.with_suffix(".tmp")
            temp.write_text(json.dumps({"project": project, "result": result}), "utf-8")
            temp.replace(path)
        return result

    def submit(self, model, payload, provider, context=None):
        """Hand the call to the provider, then hold the prompt."""
        if not self.enabled:
            return None
        current = self._context()
        if current is None:
            return None
        prompt_id, node_id, list_index, checkpoint = current
        operation_index = self._operation(checkpoint, node_id, list_index, claim=False)

        call = self.ledger.find(prompt_id, node_id, list_index, operation_index)
        if call is not None:
            return self._answer(call, checkpoint)

        if checkpoint.storage is not None and not checkpoint.storage.before_submit(prompt_id):
            checkpoint.waiting = True
            return {"state": "waiting", "outputs": pending_outputs(3)}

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
                model=model,
                payload=payload,
                provider=provider,
                context=context,
            )
        except SeedanceNotSplittable:
            # Refused before anything was staged: the synchronous path is
            # still the only path for this call.
            return None
        return self._answer(call, checkpoint)

    def _answer(self, call, checkpoint):
        self._require_call_owner(call)
        state = call["state"]
        if state == "succeeded":
            refs = result_refs(call)
            if refs is None:
                raise ValueError("云端调用已完成但缺少结果引用。")
            return {
                "state": "succeeded",
                "task_id": refs.get("task_id") or call.get("provider_task_id") or "",
                "task_info": refs.get("task_info") or {},
                "video_url": refs["video_url"],
                "context": _input_refs(call).get("context") or {},
            }
        if state == "failed":
            raise ValueError(call.get("error") or "视频生成失败。")
        if state == "submission_unknown":
            raise ValueError("视频任务提交结果未知，已停止自动重试以免重复扣费；请人工核对后再处理。")
        checkpoint.waiting = True
        return {"state": "waiting", "outputs": pending_outputs(3)}
