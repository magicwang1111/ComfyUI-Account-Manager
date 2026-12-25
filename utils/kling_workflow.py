"""Durable handoff of official Kling video requests to the shared cloud poller."""
import hashlib
import json
import time
import uuid

from .wan_workflow import WanWorkflow, pending_outputs


NODE_CLASSES = tuple('Comfyui-Kling-Wrapper ' + name for name in (
    'Image2Video', 'Text2Video', 'Multi Images To Video', 'Multi Modal Video Edit',
    'Video Extender', 'Motion Control', 'Avatar', 'Effects', 'Lip Sync',
    'Kling 4.0 Text2Video', 'Kling 4.0 Image2Video', 'Kling 4.0 OmniVideo',
    'Kling 4.5 Text2Video', 'Kling 4.5 Image2Video', 'Kling 4.5 Reference2Video',
))
PROVIDERS = ('kling',)


def plugin():
    # Resolve lazily: custom nodes may finish loading after Account Manager.
    from nodes import NODE_CLASS_MAPPINGS
    return NODE_CLASS_MAPPINGS[NODE_CLASSES[0]].cloud_api


class KlingAdapter:
    def __init__(self, ledger):
        self.ledger = ledger
        self.owner = 'kling-' + uuid.uuid4().hex

    def reconcile_interrupted(self):
        return self.ledger.reconcile_interrupted(providers=PROVIDERS)

    def submit(self, prompt, owner, node, index, operation, client, path, payload):
        digest = hashlib.sha256(json.dumps([path, payload], sort_keys=True, default=str).encode()).hexdigest()
        refs = {'path': path, 'account_ref': plugin().account_ref(client),
                'resolution': (payload.get('settings') or {}).get('resolution')}
        call = self.ledger.stage(prompt, owner, node, index, operation, 'kling', '1', digest, refs)
        if call['state'] != 'staged':
            return call
        key = call['call_id']
        lease = (self.owner, self.ledger.begin_submission(key, self.owner)['generation'])
        self.ledger.mark_posting(key, *lease)
        task = ''
        try:
            response = client.request('POST', path, json=payload, single_attempt=True)
            data = response.get('data') or {}
            task = str(data.get('task_id') or data.get('id') or '').strip()
            if response.get('code') not in (None, 0, '0') or not task:
                raise ValueError('Kling did not confirm a task ID')
            return self.ledger.record_submitted(key, task, lease=lease)
        except Exception as exc:
            code = getattr(exc, 'status_code', None)
            if not task and isinstance(code, int) and 400 <= code < 500 and code != 408:
                return self.ledger.finish(key, False, error=f'Kling rejected submission (HTTP {code})', lease=lease)
            detail = f'Kling submission uncertain ({type(exc).__name__}), task={task or "unknown"}. Do not resubmit.'
            self.ledger.record_submission_unknown(key, detail, lease=lease)
            raise RuntimeError(detail) from exc

    def poll(self, call_id):
        row = self.ledger.get(call_id)
        if row['provider'] not in PROVIDERS or row['state'] not in ('polling', 'receiving'):
            return row
        call = self.ledger.take_lease(call_id, self.owner, 'polling')
        if call is None:
            return row
        lease = (self.owner, call['generation'])
        refs = json.loads(call['input_refs'])
        if time.time() - call['created_at'] > 48 * 3600:
            return self.ledger.finish(call_id, False, error='Kling query timeout. Check the original task ID.', lease=lease)
        try:
            api = plugin()
            with api.runtime_client() as client:
                if api.account_ref(client) != refs['account_ref']:
                    return self.ledger.record_poll(call_id, time.time() + 300, error='Kling account changed', lease=lease)
                state, outputs, error = api.query_once(client, refs['path'], call['provider_task_id'], refs['resolution'])
        except self.ledger.StaleLease:
            return self.ledger.get(call_id)
        except Exception as exc:
            return self.ledger.record_poll(call_id, time.time() + 30, error=type(exc).__name__, lease=lease)
        if error:
            return self.ledger.finish(call_id, False, error=error, provider_state=state, lease=lease)
        if outputs:
            values = outputs['result'] if isinstance(outputs, dict) else outputs
            return self.ledger.finish(call_id, True, result_refs={'outputs': outputs, 'video_url': values[0]},
                                      provider_state=state, lease=lease)
        return self.ledger.record_poll(call_id, time.time() + 5, provider_state=state, lease=lease)


class KlingWorkflow(WanWorkflow):
    NODE_CLASSES = NODE_CLASSES
    PROVIDERS = PROVIDERS

    def submit(self, client, path, payload):
        current = self._context() if self.enabled else None
        if not current:
            return None
        prompt, node, index, checkpoint = current
        op = self._operation(checkpoint, node, index, claim=False)
        call = self.ledger.find(prompt, node, index, op)
        if call is not None:
            return self._answer(call, checkpoint)
        # During rolling upgrades old workers cannot replay new calls.
        if (self.root.parent / '.pause-kling-handoff').exists():
            return None
        if checkpoint.storage is not None and not checkpoint.storage.before_submit(prompt):
            return self._wait(checkpoint, path)
        owner = self.sessions._local_owner(prompt)
        if not owner:
            raise PermissionError('Missing Kling task owner')
        return self._answer(self.adapter.submit(prompt, owner, node, index, op, client, path, payload), checkpoint)

    @staticmethod
    def _wait(checkpoint, path):
        checkpoint.waiting = True
        return pending_outputs(6 if path.endswith('/kling-4.5-preview') else 2)

    def _answer(self, call, checkpoint):
        self._require_call_owner(call)
        if call['provider'] not in PROVIDERS:
            raise ValueError('Provider changed after submission')
        if call['state'] == 'succeeded':
            outputs = json.loads(call['result_refs'])['outputs']
            if isinstance(outputs, dict):
                outputs['result'] = tuple(outputs['result'])
                return outputs
            return tuple(outputs)
        if call['state'] in ('failed', 'submission_unknown', 'cancelled'):
            raise ValueError(call.get('error') or 'Kling task stopped. Check the original task before retrying.')
        return self._wait(checkpoint, json.loads(call['input_refs'])['path'])
