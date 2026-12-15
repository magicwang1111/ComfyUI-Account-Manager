"""Single-use, process-bound execution proof. Only the controller requests/releases."""
import sqlite3
import time
import uuid
from contextlib import closing

NAME = "AccountManagerWorkerProof"


class WorkerProof:
    OUTPUT_NODE = True
    RETURN_TYPES = ()
    FUNCTION = "prove"
    CATEGORY = "_internal"
    DEPRECATED = True

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"nonce": ("STRING",)}}

    def prove(self, nonce):
        return {"ui": {"proof": [nonce]}, "result": ()}


def request(db, identity, old_epoch, deadline):
    port, pid, epoch = identity
    if not epoch or not old_epoch or epoch == old_epoch:
        raise ValueError("invalid_generation")
    db.execute("""CREATE TABLE IF NOT EXISTS scheduler_worker_probes(
        port INTEGER PRIMARY KEY, pid INTEGER, worker_epoch TEXT, old_epoch TEXT,
        nonce TEXT UNIQUE, expires REAL, state TEXT)""")
    nonce = uuid.uuid4().hex
    db.execute("""INSERT INTO scheduler_worker_probes VALUES(?,?,?,?,?,?,'requested')
        ON CONFLICT(port) DO UPDATE SET pid=excluded.pid, worker_epoch=excluded.worker_epoch,
        old_epoch=excluded.old_epoch, nonce=excluded.nonce, expires=excluded.expires,
        state='requested' WHERE worker_epoch<>excluded.worker_epoch""",
               (*identity, old_epoch, nonce, deadline))
    if db.execute("SELECT changes()").fetchone()[0] != 1:
        raise RuntimeError("duplicate_probe")
    return nonce


def transition(db, identity, nonce, before, after):
    return db.execute("""UPDATE scheduler_worker_probes AS p SET state=?
        WHERE port=? AND pid=? AND worker_epoch=? AND nonce=? AND state=? AND expires>?
        AND NOT EXISTS (SELECT 1 FROM scheduler_draining_workers WHERE port=p.port)
        AND EXISTS (SELECT 1 FROM scheduler_workers w WHERE w.port=p.port AND w.pid=p.pid
          AND w.worker_epoch=p.worker_epoch AND w.quarantine_reason='dead'
          AND w.quarantine_epoch=p.old_epoch AND w.active_prompt_id IS NULL AND w.claim_id IS NULL)""",
                      (after, *identity, nonce, before, time.time())).rowcount == 1


def release(db, identity, nonce):
    if not db.in_transaction or not transition(db, identity, nonce, "succeeded", "released"):
        raise RuntimeError("unverified_probe")
    db.execute("""UPDATE scheduler_workers SET quarantine_reason=NULL, quarantine_epoch=NULL
                  WHERE port=? AND pid=? AND worker_epoch=?""", identity)


def poll(worker, mappings):
    if not worker.isolation_enabled or worker.quarantine_reason != "dead":
        return
    identity = worker.port, worker.pid, worker.registration_epoch
    with closing(worker.store._connect()) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='scheduler_worker_probes'").fetchone():
            return
        row = db.execute("""SELECT nonce,state FROM scheduler_worker_probes
                            WHERE port=? AND pid=? AND worker_epoch=?""", identity).fetchone()
        if not row:
            return
        nonce, state = row
        if state == "released":
            with worker._lock:
                if (not worker._conflict and worker.quarantine_reason == "dead"
                        and db.execute("""SELECT 1 FROM scheduler_workers WHERE port=? AND pid=?
                            AND worker_epoch=? AND quarantine_reason IS NULL""", identity).fetchone()):
                    worker.quarantine_reason = None
                    worker._persisted = False
            return
        if (state != "requested" or mappings.get(NAME) is not WorkerProof
                or worker.snapshot()["thread"] != "alive"
                or not transition(db, identity, nonce, "requested", "claimed")):
            return
    graph = {"1": {"class_type": NAME, "inputs": {"nonce": nonce}}}
    return (0, "am-proof-" + nonce, graph, {}, ["1"], {}), ("am-proof", nonce)


def finish(worker, nonce, result, status):
    valid = (getattr(status, "completed", False) and getattr(status, "status_str", "") == "success"
             and (result or {}).get("outputs", {}).get("1", {}).get("proof") == [nonce]
             and worker.snapshot()["thread"] == "alive")
    with closing(worker.store._connect()) as db:
        return transition(db, (worker.port, worker.pid, worker.registration_epoch),
                          nonce, "claimed", "succeeded" if valid else "failed")
