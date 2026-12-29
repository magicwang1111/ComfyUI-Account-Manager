"""Disk checkpoints for workflows waiting for independent Agent results."""

import base64
import hashlib
import io
import json
import logging
from pathlib import Path
from uuid import uuid4

import numpy as np
import torch

from comfy_api.latest import InputImpl
from comfy_execution.graph import ExecutionBlocker
from execution import CacheEntry


def contains_blocker(value):
    if isinstance(value, ExecutionBlocker):
        return True
    if isinstance(value, dict):
        return any(contains_blocker(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(contains_blocker(item) for item in value)
    return False


def source_options(video):
    # Public trim/crop getters normalize against the decoded video. Persist
    # original values, including negative starts, without opening the source.
    return {'start_time': video._VideoFromFile__start_time,
            'duration': video._VideoFromFile__duration, 'crop': video._VideoFromFile__crop}


def encode(value, tensors):
    if value is None or type(value) in (str, int, float, bool):
        return value
    if isinstance(value, np.generic):
        return encode(value.item(), tensors)
    if isinstance(value, torch.Tensor):
        key = str(len(tensors))
        tensors[key] = value.detach().cpu().contiguous().clone()
        return {'type': 'tensor', 'key': key, 'device': str(value.device)}
    if isinstance(value, np.ndarray):
        return {'type': 'array', 'value': encode(torch.from_numpy(value.copy()), tensors)}
    if isinstance(value, (bytes, bytearray)):
        return {'type': 'bytes', 'value': base64.b64encode(value).decode('ascii')}
    if isinstance(value, Path):
        return {'type': 'path', 'value': str(value)}
    if isinstance(value, InputImpl.VideoFromFile):
        source = value.get_stream_source()
        options = source_options(value)
        if isinstance(source, io.BytesIO):
            return {'type': 'video_bytes', 'value': encode(source.getvalue(), tensors), 'options': options}
        return {'type': 'video', 'value': str(Path(source).resolve()), 'options': options}
    if isinstance(value, (list, tuple)):
        return {'type': 'tuple' if isinstance(value, tuple) else 'list',
                'value': [encode(item, tensors) for item in value]}
    if isinstance(value, dict):
        return {'type': 'dict', 'value': [[encode(key, tensors), encode(item, tensors)]
                                         for key, item in value.items()]}
    raise TypeError(f'独立 Agent 工作流无法保存 {type(value).__name__} 类型的中间结果；任务未重新执行。')


def decode(value, tensors):
    if not isinstance(value, dict):
        return value
    kind = value['type']
    if kind == 'tensor':
        return tensors[value['key']].to(value['device'])
    if kind == 'array':
        return decode(value['value'], tensors).numpy()
    if kind == 'bytes':
        return base64.b64decode(value['value'])
    if kind == 'path':
        return Path(value['value'])
    if kind == 'video_bytes':
        return InputImpl.VideoFromFile(io.BytesIO(decode(value['value'], tensors)), **value['options'])
    if kind == 'video':
        if not Path(value['value']).is_file():
            raise FileNotFoundError(f"已保存的视频文件不存在：{value['value']}")
        return InputImpl.VideoFromFile(value['value'], **value['options'])
    if kind == 'dict':
        return {decode(key, tensors): decode(item, tensors) for key, item in value['value']}
    if kind in ('list', 'tuple'):
        items = [decode(item, tensors) for item in value['value']]
        return tuple(items) if kind == 'tuple' else items
    raise ValueError('Invalid workflow checkpoint value')


class WorkflowCheckpoint:
    def __init__(self, root, prompt_id, *, resuming=False, storage=None, registry=None, lost_reason=None):
        self.prompt_id = prompt_id
        self.storage = storage
        # Records each manifest publication outside the checkpoint directory,
        # so a later run can tell "never written" from "written, then lost".
        self.registry = registry
        self.lost_reason = lost_reason
        self.directory = Path(root) / hashlib.sha256(prompt_id.encode()).hexdigest()
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.waiting = False
        self.blocked_nodes = set()
        self.manifest_path = self.directory / 'manifest.json'
        self.resuming = resuming or self.manifest_path.exists()
        self.nodes = None

    def manifest(self):
        if self.nodes is None:
            if self.manifest_path.exists():
                self.nodes = set(json.loads(self.manifest_path.read_text('utf-8')))
            elif self.resuming:
                raise FileNotFoundError(self.lost_reason or '工作流检查点已丢失；停止恢复，避免重复执行。')
            else:
                self.nodes = set()
        return self.nodes

    def path(self, node_id):
        return self.directory / (hashlib.sha256(str(node_id).encode()).hexdigest() + '.json')

    def mark_blocked(self, node_id):
        self.blocked_nodes.add(node_id)

    def save(self, node_id, entry):
        if node_id in self.blocked_nodes or contains_blocker(entry.outputs):
            return
        tensors = {}
        value = encode({'ui': entry.ui, 'outputs': entry.outputs}, tensors)
        tensor_name = uuid4().hex + '.pt' if tensors else None
        path = self.path(node_id)
        previous = json.loads(path.read_text('utf-8')) if path.exists() else None
        temporary = path.with_suffix('.tmp')
        payload = json.dumps({'node_id': node_id, 'tensors': tensor_name, 'value': value})
        nodes = self.manifest() | {str(node_id)}
        manifest_payload = json.dumps(sorted(nodes))
        manifest_temp = self.manifest_path.with_suffix('.tmp')
        estimate = sum(t.numel() * t.element_size() + 4096 for t in tensors.values())
        estimate += len(payload.encode('utf-8')) + len(manifest_payload.encode('utf-8')) + 65536
        if self.storage is not None:
            self.storage.before_write(self.prompt_id, estimate)
        old_size = sum(p.stat().st_size for p in self.directory.iterdir() if p.is_file())
        published = False
        tensor_path = self.directory / tensor_name if tensor_name else None
        try:
            if tensors:
                torch.save(tensors, tensor_path)
            temporary.write_text(payload, 'utf-8')
            manifest_temp.write_text(manifest_payload, 'utf-8')
            # Finish every allocating write before publishing either pointer.
            temporary.replace(path)
            published = True
            manifest_temp.replace(self.manifest_path)
            self.nodes = nodes
            if self.registry is not None:
                try:
                    self.registry.published(self.prompt_id, len(nodes))
                except Exception:
                    # manifest.json itself is the primary evidence; a missed
                    # record only weakens loss detection for this prompt.
                    logging.getLogger(__name__).exception('Failed to record checkpoint publication')
            if previous and previous['tensors']:
                old_tensor = self.directory / previous['tensors']
                if old_tensor.resolve().parent != self.directory.resolve():
                    raise ValueError('Invalid checkpoint tensor path')
                old_tensor.unlink(missing_ok=True)
        finally:
            temporary.unlink(missing_ok=True)
            manifest_temp.unlink(missing_ok=True)
            if tensor_path is not None and not published:
                tensor_path.unlink(missing_ok=True)
            if self.storage is not None:
                size = sum(p.stat().st_size for p in self.directory.iterdir() if p.is_file())
                self.storage.written(self.prompt_id, size - old_size)

    def load(self, node_id):
        path = self.path(node_id)
        if str(node_id) not in self.manifest():
            return None
        if not path.is_file():
            raise FileNotFoundError(f'工作流检查点引用的节点 {node_id} 结果文件缺失；停止恢复，避免重复执行。')
        data = json.loads(path.read_text('utf-8'))
        tensor_path = self.directory / data['tensors'] if data['tensors'] else None
        if tensor_path is not None and tensor_path.resolve().parent != self.directory.resolve():
            raise ValueError('Invalid checkpoint tensor path')
        if tensor_path is not None and not tensor_path.is_file():
            raise FileNotFoundError(f'工作流检查点引用的节点 {node_id} 张量文件缺失；停止恢复，避免重复执行。')
        tensors = torch.load(tensor_path, weights_only=True, map_location='cpu') if tensor_path else {}
        entry = decode(data['value'], tensors)
        return CacheEntry(ui=entry['ui'], outputs=entry['outputs'])

    def wrap_cache(self, cache):
        return CheckpointCache(cache, self)

    @staticmethod
    def discard(root, prompt_id):
        root = Path(root).resolve()
        directory = root / hashlib.sha256(prompt_id.encode()).hexdigest()
        if not directory.exists():
            return
        if directory.is_symlink() or directory.resolve().parent != root:
            raise ValueError('Invalid workflow checkpoint directory')
        for path in directory.iterdir():
            if path.is_file() and path.suffix in {'.json', '.pt', '.tmp'}:
                path.unlink()
        directory.rmdir()


class CheckpointCache:
    def __init__(self, cache, checkpoint):
        self.cache = cache
        self.checkpoint = checkpoint
        self.seen = set()
        self.blocked = {}

    def __getattr__(self, name):
        return getattr(self.cache, name)

    def get_local(self, node_id):
        if node_id in self.blocked:
            return self.blocked[node_id]
        if node_id in self.seen:
            entry = self.cache.get_local(node_id)
            if entry is not None:
                return entry
        entry = self.checkpoint.load(node_id)
        if entry is not None:
            self.cache.set_local(node_id, entry)
            self.seen.add(node_id)
        return entry

    async def get(self, node_id):
        entry = self.get_local(node_id)
        if entry is None and not self.checkpoint.resuming:
            entry = await self.cache.get(node_id)
            if entry is not None:
                self.checkpoint.save(node_id, entry)
                self.seen.add(node_id)
        return entry

    async def set(self, node_id, entry):
        self.checkpoint.save(node_id, entry)
        if node_id in self.checkpoint.blocked_nodes or contains_blocker(entry.outputs):
            self.blocked[node_id] = entry
        else:
            await self.cache.set(node_id, entry)
            self.seen.add(node_id)

    def set_local(self, node_id, entry):
        self.checkpoint.save(node_id, entry)
        self.cache.set_local(node_id, entry)
        self.seen.add(node_id)

    async def ensure_subcache_for(self, node_id, children_ids):
        raise ValueError('独立 Agent 暂不支持动态展开子图；请使用普通节点连接。')
