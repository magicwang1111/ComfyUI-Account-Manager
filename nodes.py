import os

NODE_CLASS_MAPPINGS = {}
if os.getenv("AM_WORKER_PROBE") == "1":
    from .utils.recovery_probe import NAME, WorkerProof
    NODE_CLASS_MAPPINGS[NAME] = WorkerProof