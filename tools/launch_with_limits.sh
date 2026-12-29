#!/usr/bin/env bash
set -euo pipefail
limit="$1"
shift
if [[ ! "$limit" =~ ^[1-9][0-9]*$ ]] || ! ulimit -Sn "$limit"; then
  echo "ERROR: unable to set COMFYUI_NOFILE_LIMIT=$limit; soft=$(ulimit -Sn) hard=$(ulimit -Hn); service not started" >&2
  exit 1
fi
echo "[resource-limits] pid=$$ nofile_soft=$(ulimit -Sn) nofile_hard=$(ulimit -Hn)"
if [[ -n "${ACCOUNT_MANAGER_INSTANCE_PORT:-}" && "${2:-}" == main.py ]]; then
  exec "$1" "$(dirname "$0")/managed_worker.py" launch "$@"
fi
exec "$@"
