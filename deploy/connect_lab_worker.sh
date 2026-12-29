#!/bin/bash
# Runtime-only overrides. Never replace the installed fallback unit.
set -euo pipefail
lab=$(pwd -P)
[[ $lab =~ ^/home/ubuntu/work/am-acceptance\.[[:alnum:]]+$ && -f nodes/ingress.json ]]
port=${1:?need instance port}
[[ $port =~ ^818[0-7]$ ]]
unit=comfyui@$port.service
base=/home/ubuntu/work/ComfyUI
path=/run/systemd/system/$unit.d
[[ ! -e $path/80-lab.conf ]]
curl -fsS --max-time 6 "http://127.0.0.1:$port/queue" | python3 -c 'import sys,json; q=json.load(sys.stdin); sys.exit(q["queue_running"]!=[] or q["queue_pending"]!=[])'
cmd=$(sed -n 's/ --disable-all-custom-nodes$//p' /etc/systemd/system/comfyui@.service)
[[ $cmd == ExecStart=*'--listen 127.0.0.1 '* && $cmd != *$'\n'* ]]
sudo -n install -d -m 755 "$path"
sudo -n tee "$path/80-lab.conf" >/dev/null <<EOF
[Service]
Environment=AM_MONITOR_DIR=/var/lib/am-lab/jobs/resource-monitor AM_UPLOAD_MONITOR_DIR=/var/lib/am-lab/jobs/upload-monitor PYTHONPATH=/opt/am-lab-deps:/opt/am-triton AM_INGRESS=$base/custom_nodes/ingress.json PIP_NO_INDEX=1 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
BindReadOnlyPaths=$lab/nodes:$base/custom_nodes
BindPaths=$lab/worker:/var/lib/am-lab
BindReadOnlyPaths=$lab/worker-deps:/opt/am-lab-deps $lab/triton-deps:/opt/am-triton
BindPaths=$lab/worker/workflow_checkpoints:$base/custom_nodes/ComfyUI-Account-Manager/workflow_checkpoints
ExecStart=
$cmd
EOF
sudo -n systemctl daemon-reload
sudo -n systemctl restart "$unit"
for i in {1..90}; do
    if curl -fs --max-time 3 "http://127.0.0.1:$port/am/ready" | grep -Eq '"ready": *true'; then
        id=$(systemctl show -p InvocationID --value "$unit")
        boot=$(sudo -n journalctl "_SYSTEMD_INVOCATION_ID=$id" -o cat)
        [[ $(grep -c 'seconds: .*/custom_nodes/' <<<"$boot") -ge 25 ]]
        if grep -Ei 'IMPORT FAILED|error loading|cannot import|Traceback' <<<"$boot" >/dev/null; then exit 1; fi
        [[ $(curl -s --max-time 5 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$port/api/prompt") == 403 ]]
        echo "$port ready"
        exit 0
    fi
    sleep 1
done
echo "Check $unit journal before continuing" >&2
exit 1
