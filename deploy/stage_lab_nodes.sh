#!/bin/bash
# Run as the checkout owner in a private acceptance directory on 114.
set -euo pipefail
umask 077
work=/home/ubuntu/work
src=$work/ComfyUI/custom_nodes
[[ $(pwd -P) =~ ^/home/ubuntu/work/am-acceptance\.[[:alnum:]]+$ && $EUID != 0 ]]
[[ $(stat -c %a .) == 700 ]]
python3 -c 'import json; cfg=json.load(open("ingress.json")); assert cfg["profile"]=="isolated" and cfg["host"]=="127.0.0.1"'
mkdir nodes
for repo in "$src"/*/.git; do
    dir=${repo%/.git}
    name=${dir##*/}
    rev=$(git -C "$dir" rev-parse HEAD)
    git -C "$dir" archive "$rev" --prefix="$name/" | tar -xf - -C nodes
    echo "$rev $name" >> nodes.manifest
done
mkdir nodes/ComfyUI-Local-CPU-Compat
cp "$src/ComfyUI-Local-CPU-Compat/__init__.py" nodes/ComfyUI-Local-CPU-Compat/
cp "$src/websocket_image_save.py" nodes/
[[ $(wc -l < nodes.manifest) == 23 ]]
[[ -z $(find nodes \( -type l -o -iname '*local.json' -o -iname '*.key' -o -iname '*.pem' -o -iname '*.sqlite*' -o -name .env -o -name users_db.json \) -print -quit) ]]
cp ingress.json nodes/ingress.json
python3 - <<'PY'
import json, pathlib
p = pathlib.Path('nodes/ComfyUI-Account-Manager/config.json')
cfg = json.loads(p.read_text())
for key, file in dict(agent_tasks_db='agent_tasks.sqlite3', users_db='users_db.json', log='lab.log', secret_key_file='secret_key.txt',
                      scheduler_secret_file='scheduler_secret.txt', port_leases_db='leases.sqlite3',
                      scheduler_db='jobs/scheduler.sqlite3', history_db='jobs/history.sqlite3',
                      whitelist='whitelist.txt', blacklist='blacklist.txt').items():
    cfg[key] = '/var/lib/am-lab/' + file
cfg.update(distributed_queue_enabled=True, separate_users=True, manager_admin_only=True)
p.write_text(json.dumps(cfg))
PY
mkdir nodes/ComfyUI-Account-Manager/workflow_checkpoints
for dir in LLM yolo ultralytics; do
    if [[ ! -e $work/ComfyUI/models/$dir ]]; then mkdir -m 755 "$work/ComfyUI/models/$dir"; fi
done
pip=($work/miniconda/envs/comfyui/bin/python -m pip install --only-binary=:all: --no-deps --disable-pip-version-check)
"${pip[@]}" --target worker-deps timm==1.0.32 pycocotools==2.0.10
"${pip[@]}" --target triton-deps triton==3.5.1
chmod -R a+rX nodes worker-deps triton-deps
sudo -n install -d -m 700 -o comfy114 -g comfy114 worker worker/jobs worker/workflow_checkpoints
sudo -n setfacl -m u:ubuntu:--x worker
sudo -n setfacl -m u:ubuntu:rwx,d:u:ubuntu:rwx,d:u:comfy114:rwx worker/jobs
