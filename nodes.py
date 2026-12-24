import os

from .utils.browser_face_result import BrowserFaceResult

NODE_CLASS_MAPPINGS = {'AMBrowserFaceResult': BrowserFaceResult}
if os.getenv("AM_WORKER_PROBE") == "1":
    from .utils.recovery_probe import NAME, WorkerProof
    NODE_CLASS_MAPPINGS[NAME] = WorkerProof