"""One real, paid Agent + Wan acceptance run. Submits exactly once.

    python tools/real_acceptance.py submit --user <username> --port 8180 --out run.json
    python tools/real_acceptance.py watch run.json

``submit`` refuses if run.json already exists, so a retry cannot pay twice.
``watch`` only reads the scheduler, ledger, Agent store and history and
records what happened in each round; it never submits or resubmits.

The prompt is the cheapest shape that still exercises a mixed resume:
an Agent node with a one-line instruction, low thinking and three turns,
whose text feeds a Wan text-to-video at 480P, 5 seconds, model 3.0 (not
Prime), audio off, then the Wan download node.
"""

import argparse
import json
import sqlite3
import sys
import time
import urllib.request
import uuid
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

AGENT_INSTRUCTION = (
    "一句话需求：故事题材：职场日常\n剧情设定：现实向\n人物关系：同事\n"
    "时长：5秒（与下游视频节点一致）\n画幅：16:9\n成片语言：中文\n"
    "【素材说明】图1：服装商品图（上衣）。\n"
    "请创作 1 条完整的 AI 视频提示词，控制在 300 字以内，直接输出可复制的提示词正文，不要输出素材清单或额外说明。"
)

# A product photo already on the server, in the acceptance account's input folder.
PRODUCT_IMAGE = "B250246350DY_松烁沙1.png"  # resolved inside the user's own input folder


def build_prompt():
    return {
        "4": {"class_type": "LoadImage", "inputs": {"image": PRODUCT_IMAGE}},
        "5": {"class_type": "ImageResizeKJv2", "inputs": {
            "width": 512, "height": 512, "upscale_method": "lanczos", "keep_proportion": "pad",
            "pad_color": "255, 255, 255", "crop_position": "center", "divisible_by": 8, "device": "cpu",
            "image": ["4", 0]}},
        "1": {"class_type": "ComfyUI-LLM Agent SDK", "inputs": {
            "prompt": AGENT_INSTRUCTION, "agent_model": "gpt-6-astra", "skill_override": "短剧原创剧本",
            "image_model": "gpt-image-2", "thinking_level": "low", "output_dir": "ComfyUI-LLM-Agent",
            "max_agent_turns": 6, "publish_to_oss": False, "input_path": "",
            "reference_images.image0": ["5", 0]}},
        "2": {"class_type": "Wan 3.0 API Text To Video", "inputs": {
            "model_version": "3.0", "prompt": ["1", 1], "resolution": "480P", "aspect_ratio": "16:9",
            "duration": 5, "negative_prompt": "", "enhance_prompt": "Disabled", "seed": -1,
            "super_resolution": "Disabled", "audio_generation": "Disabled"}},
        "3": {"class_type": "Wan 3.0 API Preview Video", "inputs": {"video_url": ["2", 0]}},
    }


def token_for(username):
    import os

    import jwt

    config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    secret = os.getenv(config.get("secret_key_env", "SECRET_KEY")) or \
        (ROOT / config.get("secret_key_file", "secret_key.txt")).read_text(encoding="utf-8").strip()

    users = json.loads((ROOT / "users_db.json").read_text(encoding="utf-8"))
    user_id = next(uid for uid, record in users.items() if isinstance(record, dict) and record.get("username") == username)
    expire = int(time.time()) + 3600
    return user_id, jwt.encode({"id": user_id, "username": username, "exp": expire}, secret, algorithm="HS256")


def submit(args):
    out = Path(args.out)
    if out.exists():
        raise SystemExit(f"{out} exists: this run was already submitted; refusing to pay again")
    user_id, token = token_for(args.user)
    client_id = f"acceptance-{uuid.uuid4().hex[:8]}"
    body = json.dumps({"prompt": build_prompt(), "client_id": client_id}).encode()
    # Write the intent first: if the POST outcome is unknown, the file still blocks a second submit.
    out.write_text(json.dumps({"state": "submitting", "user": args.user, "user_id": user_id,
                               "client_id": client_id, "submitted_at": time.time()}, ensure_ascii=False))
    request = urllib.request.Request(f"http://127.0.0.1:{args.port}/prompt", data=body, method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=60) as response:
        answer = json.loads(response.read())
    record = json.loads(out.read_text(encoding="utf-8"))
    record.update(state="submitted", prompt_id=answer.get("prompt_id"), answer=answer)
    out.write_text(json.dumps(record, ensure_ascii=False, indent=1))
    print(json.dumps(record, ensure_ascii=False))


def snapshot(prompt_id):
    data = {"at": time.time()}
    with closing(sqlite3.connect(f"file:{ROOT / 'scheduler.sqlite3'}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        job = db.execute("SELECT status, worker_port, wait_round, started_at, finished_at, "
                         "substr(error, -600) AS error FROM scheduler_jobs WHERE prompt_id=?", (prompt_id,)).fetchone()
        data["job"] = dict(job) if job else None
        data["calls"] = [dict(row) for row in db.execute(
            "SELECT node_id, list_index, operation_index, state, submit_phase, provider_task_id, poll_attempts, "
            "generation, result_refs FROM scheduler_cloud_calls WHERE prompt_id=?", (prompt_id,))]
    with closing(sqlite3.connect(f"file:{ROOT / 'agent_tasks.sqlite3'}?mode=ro", uri=True)) as db:
        data["agent_tasks"] = [{"state": row[0], "cost": row[1], "text": (row[2] or "")[:200]} for row in db.execute(
            "SELECT state, json_extract(result,'$.cost'), json_extract(result,'$.text') FROM agent_tasks "
            "WHERE json_extract(job,'$.workflow_prompt_id')=?", (prompt_id,))]
    return data


def watch(args):
    path = Path(args.record)
    record = json.loads(path.read_text(encoding="utf-8"))
    prompt_id = record["prompt_id"]
    deadline = time.time() + args.timeout
    rounds = []
    last = None
    while time.time() < deadline:
        current = snapshot(prompt_id)
        key = json.dumps({"job": current["job"] and {k: current["job"][k] for k in ("status", "wait_round")},
                          "calls": [(c["state"], c["provider_task_id"]) for c in current["calls"]],
                          "agents": [a["state"] for a in current["agent_tasks"]]})
        if key != last:
            rounds.append(current)
            print(json.dumps(current, ensure_ascii=False, default=str)[:900], flush=True)
            last = key
        if current["job"] and current["job"]["status"] in ("completed", "failed", "cancelled", "worker_lost"):
            break
        time.sleep(5)
    record["observed"] = rounds
    record["final"] = rounds[-1] if rounds else None
    path.write_text(json.dumps(record, ensure_ascii=False, indent=1, default=str))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("submit")
    one.add_argument("--user", required=True)
    one.add_argument("--port", type=int, default=8180)
    one.add_argument("--out", required=True)
    two = sub.add_parser("watch")
    two.add_argument("record")
    two.add_argument("--timeout", type=int, default=1800)
    args = parser.parse_args()
    submit(args) if args.command == "submit" else watch(args)


if __name__ == "__main__":
    main()
