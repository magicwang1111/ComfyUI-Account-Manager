"""Read-only local compatibility and recovery review. Never submit, stop or start work."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3


def protocol(root):
    files = {}
    for name, markers in {
        "main.py": ("target=prompt_worker", "q.get(", "q.task_done("),
        "execution.py": ("execution_waiting", "create_checkpoint"),
        "comfy_execution/checkpoint.py": ("def current_checkpoint(",),
    }.items():
        path = root / name
        try:
            data = path.read_bytes()
        except OSError:
            files[name] = {"missing": True}
            continue
        files[name] = {"sha256": hashlib.sha256(data).hexdigest(),
                       "missing_markers": [text for text in markers if text.encode() not in data]}
    return files


def review(scheduler, history, agents):
    """Counts only. Files can change between snapshots, so results cannot authorize a restart."""
    result = {}
    checks = (
        (scheduler, {
            "running": "SELECT count(*) FROM scheduler_jobs WHERE status='running'",
            "lost": "SELECT count(*) FROM scheduler_jobs WHERE status='worker_lost'",
            "late_results": "SELECT count(*) FROM scheduler_late_results",
            "quarantined": "SELECT count(*) FROM scheduler_workers WHERE quarantine_reason IS NOT NULL",
            "maintenance": "SELECT count(*) FROM scheduler_draining_workers",
            "unsettled_calls": "SELECT count(*) FROM scheduler_cloud_calls "
                               "WHERE state NOT IN ('succeeded','failed','cancelled')",
            "unknown_submissions": "SELECT count(*) FROM scheduler_cloud_calls WHERE state='submission_unknown'",
        }),
        (history, {"pending_history": "SELECT count(*) FROM pending_history"}),
        (agents, {"unsettled_agents": "SELECT count(*) FROM agent_tasks "
                                      "WHERE state NOT IN ('completed','failed','cancelled')"}),
    )
    for path, queries in checks:
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                db.execute("PRAGMA query_only=ON")
                db.execute("BEGIN")
                for label, query in queries.items():
                    try:
                        result[label] = db.execute(query).fetchone()[0]
                    except sqlite3.Error:
                        result[label] = None
        except sqlite3.Error:
            result.update(dict.fromkeys(queries))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--comfy-root", type=Path, required=True)
    parser.add_argument("--scheduler", type=Path)
    parser.add_argument("--history", type=Path)
    parser.add_argument("--agents", type=Path)
    args = parser.parse_args()
    files = protocol(args.comfy_root)
    output = {"protocol": files, "restart_authorized": False}
    failed = any(row.get("missing") or row.get("missing_markers") for row in files.values())
    databases = (args.scheduler, args.history, args.agents)
    if any(databases):
        if not all(databases):
            parser.error("provide all three database paths or omit all three")
        counts = review(*databases)
        output["counts"] = counts
        failed |= any(value != 0 for value in counts.values())
    print(json.dumps(output, indent=2))
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
