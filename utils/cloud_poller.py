"""Poll handed-off cloud calls so a released worker is not a forgotten task.

This is deliberately thin: the adapter already takes a lease, checks the
provider once, and closes the call. The poller only decides which calls are
due and keeps one bad call from stopping the rest.
"""

import threading
import time


class CloudPoller:
    def __init__(self, ledger, adapter, interval=5.0, batch=50, attribute=None, providers=None):
        self.ledger = ledger
        self.adapter = adapter
        # Only the calls this adapter can query; None keeps every provider.
        self.providers = None if providers is None else tuple(providers)
        # Context manager factory that attributes a call's requests to its
        # prompt in the API log; the poller thread has no prompt of its own.
        self.attribute = attribute
        self.interval = max(1.0, float(interval))
        self.batch = max(1, int(batch))

    def run_once(self, now=None, *, background=False):
        """Poll everything that is due and report what happened."""
        counts = {"due": 0, "finished": 0, "waiting": 0, "errors": 0, "interrupted": 0}
        reconcile = getattr(self.adapter, "reconcile_interrupted", None)
        if reconcile is not None:
            try:
                due = True
                if background and __package__ and getattr(self.ledger, 'database', None):
                    from .shared_scan import scan_due
                    scope = 'reconcile:' + repr(sorted(self.providers) if self.providers is not None else None)
                    due = scan_due(self.ledger.database, scope, min(4, self.interval * .8))
                if due:
                    counts["interrupted"] = len(reconcile())
            except Exception:
                counts["errors"] += 1
        scope = {} if self.providers is None else {"providers": self.providers}
        for call in self.ledger.pollable(now=now, limit=self.batch, **scope):
            counts["due"] += 1
            try:
                if self.attribute is not None:
                    with self.attribute(call["prompt_id"]):
                        row = self.adapter.poll(call["call_id"])
                else:
                    row = self.adapter.poll(call["call_id"])
            except Exception:
                # One broken call must not stall the queue; the lease expires
                # and the next round tries again.
                counts["errors"] += 1
                continue
            state = (row or {}).get("state")
            if state in ("succeeded", "failed"):
                counts["finished"] += 1
            else:
                counts["waiting"] += 1
        return counts

    def serve(self, stop_event=None, on_round=None):
        """Loop until the event is set, yielding after every round."""
        stop = stop_event or threading.Event()
        while not stop.is_set():
            counts = self.run_once(background=True)
            if on_round is not None:
                on_round(counts)
            stop.wait(self.interval)
        return True


def start_thread(ledger, adapter, interval=5.0, name="cloud-poller", on_round=None, attribute=None,
                 providers=None):
    """Run the poller in a daemon thread and return (thread, stop_event)."""
    poller = CloudPoller(ledger, adapter, interval=interval, attribute=attribute, providers=providers)
    stop = threading.Event()
    thread = threading.Thread(
        target=poller.serve,
        kwargs={"stop_event": stop, "on_round": on_round},
        name=name,
        daemon=True,
    )
    thread.start()
    return thread, stop
