"""Host-local worker recovery. Invoked under the shared resource operations lock."""
import json
import os
import select
import signal
import socket
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path

PORTS = range(8180, 8188)


class Blocked(RuntimeError):
    pass


def require(condition, reason):
    if not condition:
        raise Blocked(reason)


def confirm(previous, sample):
    if not sample or sample["status"] != "dead":
        return None, False
    evidence = {key: sample[key] for key in ("pid", "worker_epoch", "lifecycle", "sequence", "at")}
    same = previous and all(previous[key] == evidence[key] for key in ("pid", "worker_epoch", "lifecycle"))
    return evidence, bool(same and 0 < evidence["at"] - previous["at"] <= 25
                          and evidence["sequence"] > previous["sequence"])


def budget(attempts, now):
    recent = [stamp for stamp in attempts if now - stamp < 3600]
    require(len(recent) < 3, "hourly_limit")
    if recent:
        require(now - max(recent) >= 300 * 2 ** (len(recent) - 1), "backoff")
    return recent


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def connect(path, write=False):
    mode = "rw" if write else "ro"
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode,
                                   uri=True, timeout=1, isolation_level=None))


def idle(db, root, identity, old_epoch):
    port, pid, epoch = identity
    row = db.execute("""SELECT last_heartbeat FROM scheduler_workers
        WHERE port=? AND pid=? AND worker_epoch=? AND quarantine_reason='dead'
        AND quarantine_epoch=? AND active_prompt_id IS NULL AND claim_id IS NULL""",
                     (*identity, old_epoch)).fetchone()
    require(row and 0 <= time.time() - row[0] <= 30, "registration_or_heartbeat")
    checks = (
        ("maintenance", "scheduler_draining_workers"),
        ("another_quarantine", "scheduler_workers WHERE port<>? AND quarantine_reason IS NOT NULL"),
        ("scheduler_busy", "scheduler_jobs WHERE coalesce(status,'') NOT IN ('completed','failed','cancelled','worker_lost')"),
        ("cloud_call", "scheduler_cloud_calls WHERE coalesce(state,'') NOT IN ('succeeded','failed','cancelled')"),
        ("api_recovery", "scheduler_api_recovery WHERE coalesce(state,'') NOT IN ('ignored','recovered','failed')"),
        # Empty tasks start as no_artifacts before the private manifest is sent.
        # Only the acknowledged, empty terminal form is safe to ignore.
        ("cloud_upload", """scheduler_cloud_tasks WHERE
            coalesce(cloud_status,'') NOT IN ('cloud_completed','cloud_failed','no_artifacts')
            OR coalesce(manifest_upload_status,'') NOT IN ('uploaded','failed')
            OR (cloud_status='no_artifacts' AND (manifest_upload_status<>'uploaded'
                OR coalesce(artifact_count,-1)<>0 OR completed_at IS NULL))"""),
    )
    for reason, query in checks:
        require(not db.execute("SELECT 1 FROM " + query + " LIMIT 1",
                               (port,) if "?" in query else ()).fetchone(), reason)
    for name, query in (("history", "pending_history"),
                        ("agent_tasks", "agent_tasks WHERE coalesce(state,'') NOT IN ('completed','failed','cancelled')")):
        with connect(root / (name + ".sqlite3")) as aux:
            require(not aux.execute("SELECT 1 FROM " + query + " LIMIT 1").fetchone(), name)
    return row[0]


class Controller:
    def __init__(self, args, ops):
        self.args = args
        self.ops = ops
        self.db = args.root / "scheduler.sqlite3"
        self.path = args.state_dir / "worker-recovery.json"
        self.state = read(self.path) if self.path.exists() else {}

    def save(self):
        self.ops.storage.atomic_json(self.path, self.state)

    def sample(self, port, processes):
        pids = processes.get(port, [])
        if len(pids) != 1:
            return None
        path = self.args.monitor_dir / f"worker-{port}.json"
        try:
            data = read(path)
            status, epoch = self.ops.storage.validate_worker(data, port, pids[0], time.time())
            if epoch and type(data["sequence"]) is int:
                return dict(data, status=status)
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def peers(self, port):
        processes = self.ops.metrics.process_ids()
        for other in PORTS:
            if other == port:
                continue
            sample = self.sample(other, processes)
            require(sample and sample["status"] == "alive" and not sample["quarantine_reason"]
                    and self.ops.rolling.http_health(other, timeout=1)[0], "peer_unhealthy")
            with connect(self.db) as db:
                row = db.execute("""SELECT last_heartbeat FROM scheduler_workers
                    WHERE port=? AND pid=? AND quarantine_reason IS NULL
                    AND (worker_epoch IS NULL OR worker_epoch=?)""",
                                 (other, sample["pid"], sample["worker_epoch"])).fetchone()
                require(row and 0 <= time.time() - row[0] <= 30, "peer_heartbeat")
        self.ops.rolling.check_pressure({"min_mem_available": 6 * 2**30,
                                         "max_load_per_cpu": .85, "max_io_pressure": 30})

    def target(self, identity, lifecycle):
        port, pid, epoch = identity
        sample = self.sample(port, self.ops.metrics.process_ids())
        require(sample and sample["status"] == "dead" and sample["quarantine_reason"] == "dead"
                and sample["pid"] == pid and sample["worker_epoch"] == epoch
                and sample["lifecycle"] == lifecycle and time.time() - sample["started_at"] >= 300
                and sample.get("probe_enabled") is True, "worker_changed_or_unarmed")
        row = self.ops.snapshot(self.args.monitor_dir, port)
        require(row["instance_port"] == port and row["pid"] == pid and row["lifecycle"] == lifecycle
                and 0 <= time.time() - row["at"] <= 30 and row["enabled"] and row["tracking_complete"]
                and all(row["counts"][key] == 0 for key in ("range_request_tasks", "video_request_tasks",
                                                            "audio_request_tasks"))
                and all(row["http_summary"][key] == 0 for key in ("active_http", "streaming_http", "unknown")),
                "transfer_or_snapshot")

    def check(self, identity, lifecycle):
        port, pid, epoch = identity
        config = read(self.args.root / "config.json")
        for name in ("scheduler", "history", "agent_tasks"):
            expected = name + ".sqlite3"
            require(config.get(name + "_db", expected) == expected, "custom_database_path")
        self.peers(port)
        require(self.ops.rolling.http_health(port, timeout=2)[0], "http_unavailable")
        self.target(identity, lifecycle)
        with connect(self.db) as db:
            idle(db, self.args.root, identity, epoch)

    def event(self, port, phase, reason=""):
        state = self.state[str(port)]
        key = [phase, reason, (state.get("sample") or {}).get("worker_epoch")]
        if state.get("event") != key:
            self.ops.record(self.args.report, event="worker_recovery", port=port,
                            phase=phase, reason=reason, worker_epoch=key[2])
            state["event"] = key
            state["refresh"] = 0
        if time.time() - state.get("refresh", 0) >= 120:
            state["refresh"] = time.time()
            self.ops.storage.atomic_json(self.args.monitor_dir / f"recovery-{port}.json",
                                         dict(port=port, phase=phase, reason=reason, at=time.time()))

    def tick(self):
        processes = self.ops.metrics.process_ids()
        candidates = []
        for port in self.args.ports:
            s = self.state.setdefault(str(port), {})
            sample = self.sample(port, processes)
            s["sample"], confirmed = confirm(s.get("sample"), sample)
            if confirmed:
                candidates.append((port, sample))
            elif (s.get("event") or [None])[0] == "blocked" and (
                    not sample or sample.get("quarantine_reason")):
                self.event(port, "blocked", s["event"][1])
            else:
                self.event(port, "confirming" if s["sample"] else (sample or {}).get("status", "unknown"))
        self.save()
        for port, sample in candidates:
            identity = port, sample["pid"], sample["worker_epoch"]
            try:
                require(len(candidates) == 1, "multiple_failures")
                attempts = budget(self.state[str(port)].get("attempts", []), time.time())
                self.check(identity, sample["lifecycle"])
                self.act(identity, sample["lifecycle"], attempts)
            except Blocked as error:
                self.event(port, "blocked", str(error))
            except Exception as error:
                self.event(port, "blocked", type(error).__name__)
            self.save()

    @staticmethod
    def available(port):
        # A failed TCP connection alone does not establish that bind will work.
        try:
            with socket.socket() as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(("0.0.0.0", port))
                return True
        except OSError:
            return False

    def act(self, identity, lifecycle, attempts):
        port, pid, epoch = identity
        if self.args.dry_run or os.getenv("AM_WORKER_RECOVERY") != "1":
            self.event(port, "would_restart")
            return
        require(str(port) in os.getenv("AM_WORKER_RECOVERY_PORTS", "").split(",")
                and os.getenv("AM_WORKER_RECOVERY_APPROVED_BY", "").strip(), "approval_required")
        require(self.args.manager.resolve(strict=True) == Path("/mnt/Comfyui-admin/manage_comfyui.sh"),
                "manager_path")
        self.probe = self.ops.load("worker_probe", self.ops.ROOT / "utils/recovery_probe.py")
        self.deadline = time.monotonic() + 360
        self.stop(identity, lifecycle, attempts)
        self.peers(port)
        with connect(self.db) as db:
            # Old heartbeat may now be stale. Check ownership and pauses again.
            require(db.execute("""SELECT 1 FROM scheduler_workers WHERE port=? AND pid=?
                    AND worker_epoch=? AND quarantine_reason='dead' AND quarantine_epoch=?
                    AND active_prompt_id IS NULL AND claim_id IS NULL""", (*identity, epoch)).fetchone()
                    and not db.execute("SELECT 1 FROM scheduler_draining_workers").fetchone(),
                    "registration_or_pause")
        require(not self.ops.metrics.process_ids().get(port) and not self.ops.port_open(port) and self.available(port),
                "port_occupied")
        require(time.monotonic() < self.deadline - 45, "startup_timeout")
        self.event(port, "starting_replacement")
        result = subprocess.run(["bash", str(self.args.manager), "start", str(port)],
                                timeout=45, check=False)
        require(result.returncode == 0, "start_failed")
        self.verify(identity)
        self.event(port, "verified")

    def stop(self, identity, lifecycle, attempts):
        port, pid, epoch = identity
        require(callable(getattr(os, "pidfd_open", None))
                and callable(getattr(signal, "pidfd_send_signal", None)), "pidfd_unavailable")
        fd = os.pidfd_open(pid)
        try:
            poller = select.poll()
            poller.register(fd, select.POLLIN)
            proc = Path("/proc") / str(pid)
            argv = (proc / "cmdline").read_bytes().decode().split("\0")
            require(argv.count("main.py") == 1 and argv.count("--port") == 1
                    and argv[argv.index("--port") + 1] == str(port)
                    and (proc / "cwd" / "main.py").samefile(self.args.root.resolve().parents[1] / "main.py"),
                    "unexpected_process")
            with connect(self.db, True) as db:
                db.execute("BEGIN IMMEDIATE")
                self.target(identity, lifecycle)
                idle(db, self.args.root, identity, epoch)
                require(not poller.poll(0), "process_exited")
                self.state[str(port)]["attempts"] = attempts + [time.time()]
                self.event(port, "stopping")
                self.save()
                signal.pidfd_send_signal(fd, signal.SIGTERM)
                db.commit()
            require(poller.poll(30000), "stop_timeout")
        finally:
            os.close(fd)

    def verify(self, old):
        port, old_pid, old_epoch = old
        identity = nonce = first = None
        while time.monotonic() < self.deadline:
            time.sleep(2)
            processes = self.ops.metrics.process_ids()
            require(len(processes.get(port, [])) <= 1, "duplicate_process")
            sample = self.sample(port, processes)
            if not sample or sample["status"] == "starting":
                require(identity is None, "lost_replacement")
                continue
            current = port, sample["pid"], sample["worker_epoch"]
            require(current[1] != old_pid and current[2] != old_epoch
                    and (identity is None or current == identity)
                    and sample["status"] == "alive" and sample["quarantine_reason"] == "dead"
                    and sample.get("probe_enabled") is True, "unexpected_replacement")
            identity = current
            if not self.ops.rolling.http_health(port, timeout=2)[0]:
                continue
            with connect(self.db) as db:
                heartbeat = idle(db, self.args.root, identity, old_epoch)
                if first is None:
                    first = heartbeat
                    continue
                if heartbeat <= first:
                    continue
                if nonce:
                    row = db.execute("SELECT state FROM scheduler_worker_probes WHERE nonce=?", (nonce,)).fetchone()
                    require(row and row[0] in ("requested", "claimed", "succeeded"), "probe_failed")
                    if row[0] != "succeeded":
                        continue
            if nonce:
                self.peers(port)
                fresh = self.sample(port, self.ops.metrics.process_ids())
                require(fresh and fresh["status"] == "alive" and fresh["pid"] == identity[1]
                        and fresh["worker_epoch"] == identity[2] and fresh["quarantine_reason"] == "dead"
                        and self.ops.rolling.http_health(port, timeout=2)[0], "replacement_changed")
            require(time.monotonic() < self.deadline, "verification_timeout")
            with connect(self.db, True) as db:
                db.execute("BEGIN IMMEDIATE")
                idle(db, self.args.root, identity, old_epoch)
                if nonce:
                    self.probe.release(db, identity, nonce)
                    db.commit()
                    return
                nonce = self.probe.request(db, identity, old_epoch,
                                           time.time() + self.deadline - time.monotonic())
                db.commit()
                self.event(port, "probing")
        raise Blocked("verification_timeout")
