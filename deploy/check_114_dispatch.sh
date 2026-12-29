#!/bin/bash
# Run with bash deploy/check_114_dispatch.sh from a reviewed source tree on 114.
# No production credentials or slot assignments. Only the temporary worker 9 receives jobs.
set -euo pipefail
cd "$(dirname "$0")/.."
[[ -f monitor/canvas_114.py && -f monitor/canvas_policy.py && -f deploy/check_114_canvas.py ]]
# Send a minimal source snapshot through stdin. No checkout access inside the sandbox.
mode=${1:---dispatch}
[[ $mode == --dispatch || $mode == --business ]]
tar -cf - monitor/{canvas_114,canvas_policy,canvas_media,canvas_business,canvas_extensions}.py \
    monitor/static/business/migrate.js deploy/{business_nodes,check_114_canvas}.py |
    sudo -n systemd-run --wait --collect --pipe --uid=am114mon --gid=am114mon \
        -p PrivateTmp=yes -p PrivateNetwork=yes -p ProtectSystem=strict -p ProtectHome=yes \
        -p NoNewPrivileges=yes -p RuntimeMaxSec=90 -p UMask=0077 \
        -p 'InaccessiblePaths=/var/lib/am114-monitor /etc/am114-monitor -/var/lib/am114-slots -/run/am114-canvas-1' \
        --setenv=PYTHONPATH=/opt/am114-monitor/deps /usr/bin/python3 -B -s -c '
import os, pathlib, runpy, sys, tarfile, tempfile
with tempfile.TemporaryDirectory() as root:
    os.chdir(root)
    sys.path.insert(0, root)
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as files:
        files.extractall(filter="data")
    pathlib.Path("monitor/__init__.py").touch()
    runpy.run_path("deploy/check_114_canvas.py", run_name="__main__")
' "$mode"
