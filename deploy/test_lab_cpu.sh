#!/bin/bash
set -euo pipefail
lab=$(pwd -P)
[[ $lab =~ ^/home/ubuntu/work/am-acceptance\.[[:alnum:]]+$ ]]
work=/home/ubuntu/work
core=$work/ComfyUI
sudo -n systemd-run --wait --pipe --collect --uid=comfy114 --gid=comfy114 --working-directory="$core" \
    -p PrivateNetwork=yes -p PrivateTmp=yes -p ProtectSystem=strict -p PrivateDevices=true -p NoNewPrivileges=true \
    -p RuntimeMaxSec=150 -p UMask=0077 -p 'InaccessiblePaths=/home/ubuntu/work/quarantine-220 /home/ubuntu/OSS /home/ubuntu/.migration114 /home/ubuntu/.ssh' \
    -p "BindReadOnlyPaths=$lab/nodes:$core/custom_nodes $lab/worker-deps:/opt/am-lab-deps $lab/triton-deps:/opt/am-triton" \
    -p "TemporaryFileSystem=/var/lib/am-lab:mode=700,uid=$(id -u comfy114),gid=$(id -g comfy114)" \
    --setenv=HOME=/tmp --setenv=PIP_NO_INDEX=1 --setenv=HF_HUB_OFFLINE=1 --setenv=OMP_NUM_THREADS=2 \
    --setenv=AM_INGRESS="$core/custom_nodes/ingress.json" --setenv=AM_MONITOR_DIR=/tmp/monitor --setenv=AM_UPLOAD_MONITOR_DIR=/tmp/uploads \
    --setenv=PYTHONPATH=/opt/am-lab-deps:/opt/am-triton "$work/miniconda/envs/comfyui/bin/python" -B -s - \
    --cpu --offline --disable-assets --disable-auto-launch --port 8180 --listen 127.0.0.1 --database-url sqlite:////tmp/cpu.db \
    --temp-directory /tmp/preview --output-directory /tmp/out --input-directory /tmp/in <<'PY'
from pathlib import Path
import sys, uuid
Path('/tmp/user').mkdir()
sys.argv += ['--user-directory','/tmp/user']
import main, nodes, execution, folder_paths
from PIL import Image
loop, server, _ = main.start_comfyui()
assert 'AMBrowserFaceResult' in nodes.NODE_CLASS_MAPPINGS
print('registered',len(nodes.NODE_CLASS_MAPPINGS),flush=True)
graph = {
 '1':dict(class_type='EmptyImage',inputs=dict(width=64,height=48,batch_size=1,color=0xFF0000)),
 '2':dict(class_type='ImagePass',inputs=dict(image=['1',0])),
 '3':dict(class_type='PreviewImage',inputs=dict(images=['2',0])),
}
executor = execution.PromptExecutor(server,execution.CacheType.CLASSIC,dict(lru=0,ram=0,ram_inactive=0))
run=executor.execute(graph,str(uuid.uuid4()),{},['3'])
assert run.success
item=run.history_result['outputs']['3']['images'][0]
with Image.open(Path(folder_paths.get_temp_directory())/item['subfolder']/item['filename']) as im:
    assert im.size==(64,48) and im.getpixel((0,0))==(255,0,0)
print('CPU graph OK',flush=True)
PY
