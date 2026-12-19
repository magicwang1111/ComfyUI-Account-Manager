import time
from collections import defaultdict
from pathlib import Path

from comfy_execution.checkpoint import current_checkpoint
from comfy_execution.utils import get_executing_context

from .agent_tasks import TERMINAL
from .scheduler_store import TERMINAL_STATES
from .workflow_checkpoint import WorkflowCheckpoint


class AgentWorkflow:
    def __init__(self, routes, root):
        self.routes = routes
        self.store = routes.store
        self.scheduler = routes.scheduler
        self.root = Path(root)
        self.last_reconcile = 0
        self.registry = None
        self.active_claim = None

    def checkpoint(self, prompt_id, prompt):
        if not any(node.get('class_type') in ('ComfyUI-LLM Agent SDK', 'ComfyUI-LLM Qwen Agent', 'ComfyUI-LLM Gemini 4 Agent') for node in prompt.values()):
            return None
        job = self.scheduler.get_job(prompt_id)
        if not job or job['status'] != 'running':
            return None
        if self.registry is not None:
            self.registry.begin_run(prompt_id)
        return WorkflowCheckpoint(self.root, prompt_id, resuming=bool(self.store.workflow_tasks(prompt_id)),
                                  storage=self.scheduler.disk_budget, registry=self.registry)

    def context(self):
        context = get_executing_context()
        checkpoint = current_checkpoint()
        if context is None or checkpoint is None or checkpoint.prompt_id != context.prompt_id:
            raise ValueError('请更新 ComfyUI 核心以启用 Agent 工作流暂停与恢复。')
        owner = self.routes.sessions._local_owner(context.prompt_id)
        if not owner:
            raise ValueError('无法取得 Agent 工作流的任务账号。')
        node_key = f'{context.node_id}:{context.list_index or 0}'
        return context.prompt_id, node_key, owner, checkpoint

    def lookup(self):
        prompt_id, node_key, owner, checkpoint = self.context()
        for task in self.store.workflow_tasks(prompt_id):
            if task['owner'] == owner and task['job']['workflow_node_key'] == node_key:
                if task['state'] not in TERMINAL:
                    checkpoint.waiting = True
                return task
        return None

    def submit(self, job):
        prompt_id, node_key, _, checkpoint = self.context()
        if self.active_claim is not None:
            claim = self.active_claim()
            if not claim or claim[0] != prompt_id:
                raise RuntimeError("No active queue claim for this Agent task")
            job['workflow_claim_id'] = claim[1]
        job['workflow_prompt_id'] = prompt_id
        job['workflow_node_key'] = node_key
        task_id = self.routes.create_from_node(prompt_id, node_key, job, staged=True)
        checkpoint.waiting = True
        return self.store.get(task_id)

    def suspend(self, prompt_id, port, **ownership):
        tasks = self.store.workflow_tasks(prompt_id)
        if not tasks:
            return False
        self.scheduler.suspend(prompt_id, port, **ownership)
        # Queue activation follows the durable workflow suspension. Reconciliation
        # repairs a process exit between these two transactions.
        self.store.activate_workflow(prompt_id, self.scheduler.database)
        return True

    def reconcile(self):
        if time.monotonic() - self.last_reconcile < 2:
            return
        self.last_reconcile = time.monotonic()
        groups = defaultdict(list)
        for task in self.store.workflow_tasks():
            groups[task['job']['workflow_prompt_id']].append(task)
        for prompt_id, tasks in groups.items():
            job = self.scheduler.get_job(prompt_id)
            if not job or job['status'] in TERMINAL_STATES:
                for task in tasks:
                    self.store.cancel(task['id'], task['owner'])
                    for child in self.store.children(task['id']):
                        self.scheduler.cancel(child['prompt_id'], owner_id=task['owner'])
                if all(task['state'] in TERMINAL for task in tasks):
                    self.store.finish_workflow(prompt_id)
                continue
            if job['status'] == 'waiting':
                # Activation repairs a process exit between suspend and
                # activate. Whether the prompt resumes is decided by the
                # workflow coordinator, which also asks the other providers.
                if any(task["state"] == "staged" for task in tasks):
                    self.store.activate_workflow(prompt_id, self.scheduler.database)

    def wait_state(self, prompt_id):
        """None if this prompt has no Agent tasks, else 'pending' or 'ready'.

        A task that needs recovery will never finish on its own. Waiting for
        it would park the prompt forever, holding one of its owner's slots, so
        it counts as settled and the failure surfaces in the UI.
        """
        tasks = self.store.workflow_tasks(prompt_id)
        if not tasks:
            return None
        settled = {'completed', 'failed', 'cancelled', 'recovery_required'}
        return 'ready' if all(task['state'] in settled for task in tasks) else 'pending'

    def cancel_staged(self, prompt_id):
        for task in self.store.workflow_tasks(prompt_id):
            if task['state'] == 'staged':
                self.store.cancel(task['id'], task['owner'])
