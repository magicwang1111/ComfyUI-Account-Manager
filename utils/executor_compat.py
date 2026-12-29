"""Account Manager execution bridge for the upstream PromptRun API."""
import traceback
from functools import wraps

import execution
from .checkpoint import create_checkpoint, current_checkpoint, enter_checkpoint, leave_checkpoint


class ManagedExecutor(execution.PromptExecutor):
    def add_message(self, run, event, data, broadcast):
        checkpoint = current_checkpoint()
        if event == 'execution_success' and checkpoint is not None and checkpoint.waiting:
            event = 'execution_waiting'
        super().add_message(run, event, data, broadcast)

    async def execute_async(self, prompt, prompt_id, extra_data=None, execute_outputs=()):
        extra_data = extra_data or {}
        original = self.caches.outputs
        original_all = self.caches.all
        token = enter_checkpoint(None)
        try:
            checkpoint = create_checkpoint(prompt_id, prompt)
            if checkpoint is not None:
                leave_checkpoint(token)
                token = enter_checkpoint(checkpoint)
                self.caches.outputs = checkpoint.wrap_cache(original)
                self.caches.all = [self.caches.outputs, self.caches.objects]
            return await super().execute_async(prompt, prompt_id, extra_data, execute_outputs)
        except Exception as exc:
            if not prompt:
                raise
            run = execution.PromptRun(prompt_id, extra_data.get('client_id'))
            run.success = False
            run.history_result = {'outputs': {}, 'meta': {}}
            self.handle_execution_error(run, prompt, [], [], {
                'node_id': next(iter(execute_outputs), next(iter(prompt))),
                'exception_message': str(exc), 'exception_type': type(exc).__name__,
                'traceback': traceback.format_tb(exc.__traceback__), 'current_inputs': {},
            }, exc)
            return run
        finally:
            self.caches.outputs = original
            self.caches.all = original_all
            leave_checkpoint(token)


def install():
    if execution.PromptExecutor is ManagedExecutor:
        return
    original_output = execution.get_output_data
    intermediate = execution._is_intermediate_output

    @wraps(original_output)
    async def get_output_data(prompt_id, unique_id, obj, input_data_all, execution_block_cb=None, *args, **kwargs):
        checkpoint = current_checkpoint()
        callback = execution_block_cb
        if checkpoint is not None and callback is not None:
            def execution_block_cb(block):
                checkpoint.mark_blocked(unique_id)
                return callback(block)
        return await original_output(prompt_id, unique_id, obj, input_data_all, execution_block_cb, *args, **kwargs)

    def restore_ui(dynprompt, node_id):
        return current_checkpoint() is not None or intermediate(dynprompt, node_id)

    execution.get_output_data = get_output_data
    execution._is_intermediate_output = restore_ui
    execution.PromptExecutor = ManagedExecutor
