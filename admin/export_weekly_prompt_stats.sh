#!/bin/sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

if command -v python3 >/dev/null 2>&1; then
    PYTHON=$(command -v python3)
elif [ -x /root/miniconda3/envs/comfyui/bin/python ]; then
    PYTHON=/root/miniconda3/envs/comfyui/bin/python
elif [ -x /mnt/miniconda/envs/comfyui/bin/python ]; then
    PYTHON=/mnt/miniconda/envs/comfyui/bin/python
else
    echo "Python 3 not found" >&2
    exit 1
fi

exec "$PYTHON" "$SCRIPT_DIR/export_weekly_prompt_stats.py" "$@"
