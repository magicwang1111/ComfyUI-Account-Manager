#!/bin/sh
# Usage: sh tests/manual/employee_pool.sh /absolute/venv/bin/python /absolute/ComfyUI
set -eu
[ "$#" -eq 2 ] && [ -x "$1" ] && [ -f "$2/execution.py" ] || exit 2
command -v ffmpeg >/dev/null
command -v ffprobe >/dev/null
cd "$(dirname "$0")/../.."
exec unshare -Urn sh -ec '
    ip link set lo up
    temp=$(mktemp -d)
    trap '\''rm -rf -- "$temp"'\'' EXIT
    env -i PATH="$PATH" HOME="$temp" TMPDIR="$temp" LANG=C.UTF-8 OMP_NUM_THREADS=1 "$1" -B tests/manual/employee_pool.py "$2"
' am-trial "$1" "$2"
