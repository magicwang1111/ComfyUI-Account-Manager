#!/bin/bash
# Stage a fresh read-only core and interpreter, excluding the original instance data and plugins.
set -euo pipefail
umask 022
lab=$(pwd -P)
[[ $lab =~ ^/home/ubuntu/work/am-acceptance\.[[:alnum:]]+$ && $EUID == 0 ]]
work=/home/ubuntu/work
base=/opt/am114-canvas
[[ ! -e $base && ! -L $base ]]
install -d -m 755 "$base" "$base/core" "$base/runtime/bin"
cd "$work/ComfyUI"
tar --exclude=__pycache__ --exclude='*.pyc' --exclude='.git' -cf - \
    alembic.ini alembic_db api_server app blueprints comfy comfy_api comfy_config comfy_execution comfy_extras \
    comfyui_version.py cuda_malloc.py default_workflow.json execution.py folder_paths.py hook_breaker_ac10a0.py \
    latent_preview.py main.py middleware node_helpers.py nodes.py protocol.py requirements.txt server.py utils |
    tar --no-same-owner --no-same-permissions -xf - -C "$base/core"
[[ -z $(find "$base/core" -type l -print -quit) ]]
# folder_paths imports before ComfyUI applies each canvas's private --input-directory.
mkdir "$base/core"/{custom_nodes,models,input}
chmod -R a+rX,go-w "$base/core"
cd "$work/miniconda/envs/comfyui"
install -m 755 bin/python3.11 "$base/runtime/bin/python"
tar --exclude=__pycache__ --exclude='*.pyc' --exclude='*.a' --exclude='*.local.json' --exclude='.env' \
    --exclude='*.key' --exclude='*.p12' --exclude='*.pfx' --exclude='.git' --exclude='*/tests' -cf - lib |
    tar --no-same-owner --no-same-permissions -xf - -C "$base/runtime"
chmod -R a+rX,go-w "$base/runtime"
touch "$base/ready"
