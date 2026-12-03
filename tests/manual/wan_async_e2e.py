"""Submit one real prompt as a real user and watch the worker being released.

Runs against the pilot instance only. It reuses the payload a real job already
used, so the graph shape is production-shaped, then watches scheduler_jobs and
scheduler_cloud_calls until the prompt resumes and finishes.

    python3 tests/manual/wan_async_e2e.py <port> [duration]
"""

import json
import os
import sqlite3
import sys
import time
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
WAN_ROOT = "/mnt/ComfyUI"
PLUGIN = os.path.join(WAN_ROOT, "custom_nodes", "ComfyUI-Account-Manager")
DB = os.path.join(PLUGIN, "scheduler.sqlite3")
USERNAME = "yenan"
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8187
DURATION = int(sys.argv[2]) if len(sys.argv) > 2 else 5

sys.path.insert(0, os.path.join(REPO, "utils"))
sys.path.insert(0, WAN_ROOT)


def db():
    connection = sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=15)
    connection.row_factory = sqlite3.Row
    return connection


def template_payload():
    """Copy a real graph whose media still exists on disk.

    Older payloads reference inputs that have since been cleaned up, and the
    prompt endpoint rejects those before anything runs.
    """
    available = set()
    for root, _, files in os.walk(os.path.join(WAN_ROOT, "input")):
        for name in files:
            available.add(name)

    with db() as connection:
        rows = connection.execute(
            "select payload from scheduler_jobs where payload like ? "
            "order by sequence desc limit 60",
            ("%Wan 3.0 API Reference To Video%",),
        ).fetchall()

    for row in rows:
        payload = json.loads(row["payload"])
        graph = payload[2]
        wanted = []
        for node in graph.values():
            kind = node.get("class_type")
            if kind == "LoadImage":
                wanted.append(node["inputs"].get("image", ""))
            elif kind == "LoadVideo":
                wanted.append(node["inputs"].get("file", ""))
        if wanted and all(os.path.basename(name) in available for name in wanted):
            return payload

    raise SystemExit("no real Wan payload has all of its media still on disk")


def yenan_token():
    """Mint the same kind of token the login endpoint issues.

    Reads the key and users file directly: importing the plugin's packages here
    would drag in ComfyUI itself.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "am_config", os.path.join(PLUGIN, "utils", "config.py")
    )
    config = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(config)

    with open(os.path.join(PLUGIN, "users_db.json"), encoding="utf-8") as handle:
        data = json.load(handle)
    users = data.get("users", data)
    for user_id, user in users.items():
        if isinstance(user, dict) and user.get("username") == USERNAME:
            break
    else:
        raise SystemExit("user %s not found" % USERNAME)

    import jwt
    from datetime import datetime, timedelta, timezone

    return user_id, jwt.encode(
        {
            "id": user_id,
            "username": user["username"],
            "exp": datetime.now(timezone.utc) + timedelta(minutes=30),
        },
        config.SECRET_KEY,
        algorithm="HS256",
    )


def submit(payload, token):
    """POST the graph the way the UI does: a prompt object, not a queue item."""
    queue_item = payload
    graph = queue_item[2]
    extra_data = queue_item[3] if len(queue_item) > 3 and isinstance(queue_item[3], dict) else {}
    body = {"prompt": graph}
    if extra_data.get("client_id"):
        body["client_id"] = extra_data["client_id"]
    request = urllib.request.Request(
        "http://127.0.0.1:%d/prompt" % PORT,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + token},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", "replace")
        raise SystemExit("submit failed HTTP %s: %s" % (error.code, body[:600]))


def snapshot(prompt_id):
    with db() as connection:
        job = connection.execute(
            "select status, worker_port, started_at, finished_at, error "
            "from scheduler_jobs where prompt_id = ?",
            (prompt_id,),
        ).fetchone()
        calls = connection.execute(
            "select node_id, state, provider_state, provider_task_id, poll_attempts "
            "from scheduler_cloud_calls where prompt_id = ? order by node_id",
            (prompt_id,),
        ).fetchall()
        worker = connection.execute(
            "select port, active_prompt_id from scheduler_workers where last_heartbeat > ? "
            "order by port", (time.time() - 60,)
        ).fetchall()
    return job, calls, worker


def main():
    payload = template_payload()
    graph = payload[2]
    wan_nodes = [nid for nid, node in graph.items()
                 if node.get("class_type") == "Wan 3.0 API Reference To Video"]
    if not wan_nodes:
        raise SystemExit("the template has no Wan node")
    for nid in wan_nodes:
        graph[nid]["inputs"]["duration"] = DURATION
        graph[nid]["inputs"]["resolution"] = "480P"

    user_id, token = yenan_token()
    print("user                  :", USERNAME, user_id[:8])
    print("pilot port            :", PORT)
    print("wan nodes in graph    :", wan_nodes, "-> duration", DURATION)

    result = submit(payload, token)
    prompt_id = result.get("prompt_id")
    print("prompt_id             :", prompt_id)
    if not prompt_id:
        raise SystemExit("no prompt_id returned: %s" % result)

    started = time.time()
    saw_waiting = False
    freed_at = None
    last = None
    print("\n  t(s)  job-status  worker  cloud-call")
    while time.time() - started < 1800:
        job, calls, workers = snapshot(prompt_id)
        if job is None:
            time.sleep(1)
            continue
        busy = [w["port"] for w in workers if w["active_prompt_id"]]
        states = ",".join("%s=%s/%s" % (c["node_id"], c["state"], c["provider_state"] or "-")
                          for c in calls)
        line = (round(time.time() - started), job["status"], job["worker_port"], states)
        if line != last:
            print("  %5d  %-10s  %-6s  %s" % (
                line[0], line[1], line[2] if line[2] else "-", line[3] or "-"))
            last = line

        if job["status"] == "waiting" and not saw_waiting:
            saw_waiting = True
            freed_at = round(time.time() - started, 1)
            print("\n  >>> WORKER RELEASED at t=%ss: job is waiting, port=%s"
                  % (freed_at, job["worker_port"]))
            print("  >>> busy workers now: %s (8187 in list: %s)"
                  % (busy, PORT in busy))

        if job["status"] in ("completed", "failed", "cancelled", "worker_lost"):
            total = round(time.time() - started, 1)
            print("\n  final status: %s at t=%ss" % (job["status"], total))
            if job["error"]:
                print("  error:", str(job["error"])[:400])
            if saw_waiting and freed_at is not None:
                print("  worker held for : %ss" % freed_at)
                print("  total task time : %ss" % total)
                print("  ratio           : %.1f%%" % (freed_at / total * 100))
            print("\nRESULT:", "PASS" if job["status"] == "completed" and saw_waiting else "FAIL")
            return 0 if job["status"] == "completed" and saw_waiting else 1
        time.sleep(2)

    print("timed out")
    return 1


if __name__ == "__main__":
    sys.exit(main())
