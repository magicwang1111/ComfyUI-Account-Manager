"""PromptRun checkpoint adapter for a portable, data-only 114 continuation.

The old disk checkpoint's torch archive and machine paths cannot cross UID
boundaries. The provider ledger is authoritative for every billable output.
The cache also preserves completed local branches (including preview/save UI)
when their values can be represented by the bounded wire codec.
"""
if __package__:
    from . import pool_calls as calls
else:
    import pool_calls as calls

MAX_CACHE = 96 << 20


def portable(value):
    if isinstance(value, (tuple, list)):
        return all(map(portable, value))
    if isinstance(value, dict):
        return all(map(portable, value.values()))
    if type(value) is str:
        return not value.startswith(('am114-video-', '/', 'video_'))
    if type(value).__name__ == 'Tensor':
        return value.numel()*value.element_size() <= MAX_CACHE
    return value is None or type(value) in (bool, float, int)


class Checkpoint:
    def __init__(self, plan):
        self.plan = plan
        self.blocked = set()

    def mark_blocked(self, node):
        self.blocked.add(node)

    @property
    def waiting(self):
        return bool(self.plan.pending)

    def wrap_cache(self, original):
        return Cache(self, original)


class Cache:
    def __init__(self, checkpoint, original):
        from execution import CacheEntry
        self.checkpoint = checkpoint
        self.original = original
        self.entries = {}
        self.size = 0
        plan = checkpoint.plan
        for node in plan.cache:
            path = calls.checked(plan.files/(calls.key(node)+'.memo'))
            self.size += path.stat().st_size
            calls.require(self.size <= MAX_CACHE and plan.graph[node]['class_type'] not in calls.rpc.REMOTE)
            with path.open('rb') as src:
                ui, values = calls.rpc.wire.load(src)
            self.entries[node] = CacheEntry(ui=ui, outputs=values)

    def __getattr__(self, name):
        return getattr(self.original, name)

    def get_local(self, node_id):
        return self.entries.get(node_id)

    async def get(self, node_id):
        return self.get_local(node_id)

    def set_local(self, node_id, entry):
        plan = self.checkpoint.plan
        if (node_id in self.entries or node_id not in plan.graph or node_id in self.checkpoint.blocked
                or node_id in plan.pending or self.size >= MAX_CACHE):
            return
        name = plan.graph[node_id]['class_type']
        if name in calls.rpc.REMOTE or name in ('LoadImage','LoadVideo','LoadAudio','VHS_LoadVideo','MediaInput.Files'):
            return  # read immutable originals or recreate private video handles from the ledger
        if not portable((entry.ui, entry.outputs)):
            return
        path = plan.files/(calls.key(node_id)+'.memo')
        try:
            with path.open('xb') as stream:
                calls.rpc.wire.dump((entry.ui, entry.outputs), stream)
                size = stream.tell()
            if size + self.size > MAX_CACHE:
                path.unlink()
                return
        except (TypeError, ValueError, OverflowError):
            # In-process plugin objects and local paths must never cross the boundary.
            path.unlink(missing_ok=True)
            return
        self.size += size
        self.entries[node_id] = entry
        plan.new_cache.add(node_id)

    async def set(self, node_id, entry):
        self.set_local(node_id, entry)
        await self.original.set(node_id, entry)
