"""Optional execution checkpoints supplied by the queue owner.

A checkpoint wraps the output cache for one execution and exposes ``waiting``
when a node has deferred its output. Storage and rescheduling belong to the
provider, not the graph executor.
"""

from contextvars import ContextVar


_factory = None
_current = ContextVar("execution_checkpoint", default=None)


def register_checkpoint_factory(factory):
    global _factory
    if _factory is not None and _factory is not factory:
        raise RuntimeError("An execution checkpoint provider is already registered")
    _factory = factory


def create_checkpoint(prompt_id, prompt):
    return _factory(prompt_id, prompt) if _factory is not None else None


def current_checkpoint():
    return _current.get()


def enter_checkpoint(checkpoint):
    return _current.set(checkpoint)


def leave_checkpoint(token):
    _current.reset(token)
