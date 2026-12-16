#!/usr/bin/env bash
# Repeated install upgrades only our managed units; keeps local config and history.
set -euo pipefail
action="${1:-check}"
shift || true
apply=0
[[ "${1:-}" == --apply ]] && apply=1
root="${COMFYUI_PLUGIN_ROOT:-/mnt/ComfyUI/custom_nodes/ComfyUI-Account-Manager}"
python="${COMFYUI_PYTHON:-/mnt/miniconda/envs/comfyui/bin/python}"
config="${COMFYUI_OPS_ENV:-/mnt/Comfyui-admin/resource-ops.env}"
unit_dir=/etc/systemd/system
units=(comfyui-daily-maintenance.service comfyui-daily-maintenance.timer comfyui-resource-watchdog.service comfyui-resource-watchdog.timer comfyui-worker-recovery.service comfyui-worker-recovery.timer)
case "$action" in
check)
  systemctl list-timers --all --no-pager comfyui-daily-maintenance.timer comfyui-resource-watchdog.timer comfyui-worker-recovery.timer
  systemd-analyze calendar '*-*-* 00:00:00 Asia/Shanghai'
  "$python" "$root/tools/resource_observer.py" resources
  exit 0;;
render)
  apply=1
  unit_dir="${COMFYUI_RENDER_DIR:?Set COMFYUI_RENDER_DIR to an isolated staging directory}"
  [[ -f "$config" ]] || { echo 'render requires an existing isolated config file' >&2; exit 1; }
  mkdir -p "$unit_dir";;
install|upgrade|uninstall) ;;
*) echo 'Usage: install_resource_ops.sh {install|upgrade|check|uninstall|render} [--apply]' >&2; exit 2;;
esac
if (( ! apply )); then
  printf 'DRY RUN: %s\nroot=%s\npython=%s\nconfig=%s\n' "$action" "$root" "$python" "$config"
  printf 'unit=%s\n' "${units[@]}"
  exit 0
fi
[[ "$action" == render || $EUID -eq 0 ]] || { echo 'root required for installing units' >&2; exit 1; }
if [[ "$action" == uninstall ]]; then
  systemctl disable --now comfyui-daily-maintenance.timer comfyui-resource-watchdog.timer comfyui-worker-recovery.timer
  # Wait for an active maintenance operation to finish; never interrupt it here.
  if systemctl is-active --quiet comfyui-daily-maintenance.service || systemctl is-active --quiet comfyui-resource-watchdog.service || systemctl is-active --quiet comfyui-worker-recovery.service; then
    echo 'An operation is active; rerun uninstall after it finishes' >&2; exit 1
  fi
  for unit in "${units[@]}"; do rm -f -- "/etc/systemd/system/$unit"; done
  systemctl daemon-reload
  echo 'Removed units; retained config, reports and monitor data'
  exit 0
fi
[[ -x "$python" && -f "$root/tools/resource_ops.py" ]] || { echo 'Invalid interpreter or plugin root' >&2; exit 1; }
[[ "$root" != *' '* && "$python" != *' '* && "$config" != *' '* ]] || { echo 'Paths with spaces need manually quoted systemd units' >&2; exit 1; }
if [[ "$action" != render ]]; then
  if { crontab -l 2>/dev/null || true; cat /etc/crontab /etc/cron.d/* 2>/dev/null || true; } | grep -vE '^[[:space:]]*(#|$)' | grep -E '(comfyui_watchdog|manage_comfyui.*restart)' >/dev/null; then
    echo 'Legacy ComfyUI cron detected; disable it before enabling the new timers' >&2; exit 1
  fi
  if pgrep -f '[c]omfyui_watchdog.sh' >/dev/null || systemctl is-active --quiet comfyui-watchdog.service; then
    echo 'Legacy watchdog is active; stop its scheduling before installing new timers' >&2; exit 1
  fi
fi
if [[ "$action" != render ]]; then install -d -m 700 /var/lib/comfyui-resource-ops; fi
if [[ ! -f "$config" ]]; then install -m 600 "$root/tools/resource-ops.env.example" "$config"; fi
set -a
source "$config"
set +a
[[ "$action" == render || -n "${COMFYUI_MAINTENANCE_APPROVED_BY:-}" ]] || { echo 'Set the approved recurring policy owner in resource-ops.env before enabling timers' >&2; exit 1; }
recovery_python="${AM_WORKER_RECOVERY_PYTHON:-/usr/bin/python3}"
[[ "$recovery_python" == /* && -x "$recovery_python" && "$recovery_python" != *' '* ]] || {
  echo 'Invalid recovery Python path' >&2; exit 1;
}
"$recovery_python" -I -B -c 'import os,signal,sqlite3,select; fd=os.pidfd_open(os.getpid()); signal.pidfd_send_signal(fd,0); os.close(fd)'
for mode in daily watchdog worker-recovery; do
  interpreter=$python
  name=comfyui-daily-maintenance
  extra=''
  [[ "$mode" == watchdog ]] && { name=comfyui-resource-watchdog; extra='--ports 8180,8181,8182,8183,8184,8185,8186,8187'; }
  timeout=7h
  if [[ "$mode" == worker-recovery ]]; then
    name=comfyui-worker-recovery
    interpreter=$recovery_python
    extra='--ports 8180,8181,8182,8183,8184,8185,8186,8187'
    timeout=450
  fi
  cat > "$unit_dir/$name.service" <<EOF
[Unit]
Description=ComfyUI safe $mode operation
After=network.target
[Service]
Type=oneshot
EnvironmentFile=$config
ExecStart=$interpreter $root/tools/resource_ops.py $mode --root $root $extra
UMask=0077
Nice=10
IOSchedulingClass=idle
TimeoutStartSec=$timeout
EOF
  if [[ "$mode" == daily ]]; then
    schedule='OnCalendar=*-*-* 00:00:00 Asia/Shanghai'
  elif [[ "$mode" == worker-recovery ]]; then
    schedule=$'OnBootSec=300\nOnUnitInactiveSec=10'
  else
    schedule=$'OnBootSec=180\nOnUnitInactiveSec=60'
  fi
  cat > "$unit_dir/$name.timer" <<EOF
[Unit]
Description=ComfyUI $mode timer
[Timer]
$schedule
Persistent=false
AccuracySec=1s
[Install]
WantedBy=timers.target
EOF
done
systemd-analyze verify "${units[@]/#/$unit_dir/}"
[[ "$action" == render ]] && exit 0
systemctl daemon-reload
# Worker recovery requires separate operator activation, including simulation.
systemctl enable --now comfyui-daily-maintenance.timer comfyui-resource-watchdog.timer
echo 'Installed. Review timer status and structured reports; see operations guide.'
