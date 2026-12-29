#!/bin/bash
# Refresh a configured shared pool only. Run from the 114 acceptance directory.
# Default preflight leaves services untouched. --apply checks again after closing ingress.
set -euo pipefail
umask 077
[[ $EUID == 0 && $(pwd -P) =~ ^/home/ubuntu/work/am-acceptance\.[[:alnum:]]+$ ]]
[[ $# == 0 || ( $# == 1 && $1 == --apply ) ]]
exec 9>/run/am114-pool-update.lock
flock -n 9
if [[ -f /etc/systemd/system/am114-dispatch.service ]] || systemctl is-active --quiet am114-dispatch.service; then
    echo 'This host uses the 8180-8187 pool. Refusing to start legacy canvas units.' >&2
    exit 3
fi
keys=(wan llm seedance kling gpt banana dream)
app=/opt/am114-monitor/monitor
units=/etc/systemd/system
services=()
files=("$app/canvas_tracking.py")
for key in "${keys[@]}"; do
    unit=am114-providers-$key
    systemctl is-active --quiet "$unit.socket"
    services+=("$unit.service")
    files+=("$units/$unit.service" "$units/$unit-ready.service" "$units/$unit.socket" /opt/am114-providers/root-"$key"/provider_*.py)
done
for n in {1..8}; do
    files+=("$units/am114-canvas@$n.service.d/95-providers.conf" /opt/am114-canvas/root-"$n"/*.py)
done
systemctl is-active --quiet am114-staff
grep -Fxq 'Environment=AM_CANVAS=shared' "$units/am114-staff.service.d/95-shared.conf"
for file in "${files[@]}"; do [[ -f $file && ! -L $file && $(stat -c %u "$file") == 0 ]]; done
idle() {
    local n unit state
    for n in {1..8}; do
        runuser -u am114mon -- curl -fsS --max-time 5 --unix-socket /run/am114-canvas-$n/editor.sock http://localhost/api/prompt |
            python3 -I -c 'import json,sys; sys.exit(json.load(sys.stdin)["exec_info"]["queue_remaining"] != 0)' || return 1
    done
    for unit in "${services[@]}"; do
        state=$(systemctl show "$unit" -p ActiveState --value) || return 1
        [[ $state == inactive || ( $state == active && $(systemctl show "$unit" -p TasksCurrent --value) == 1 ) ]] || return 1
    done
    runuser -u am114mon -- python3 -I -c '
import sqlite3,sys
d=sqlite3.connect("file:/var/lib/am114-monitor/monitor.sqlite3?mode=ro",uri=True)
sys.exit(bool(d.execute("select 1 from canvas_pending limit 1").fetchone()))'
}
idle || { echo 'Busy. No changes made.'; exit 3; }
echo 'Employee queues, provider processes and monitor reconciler are idle.'
if [[ $# == 0 ]]; then exit 0; fi
backup=$(mktemp /var/backups/am114-pool.XXXXXXXX.tar)
tar -C / -cf "$backup" "${files[@]#/}"
tar -C / -df "$backup"
echo "Rollback files: $backup"
changed=no
resume() {
    local rc=$?
    trap - EXIT
    if [[ $rc != 0 && $changed == yes ]]; then
        echo 'Restoring the previous services before reopening ingress.' >&2
        systemctl stop "${services[@]}"
        tar -C / -xpf "$backup"
        systemctl daemon-reload
        systemctl restart am114-canvas@{1..8}.service
        bash release/deploy/provision_114_pool.sh verify {1..8}
    fi
    systemctl start am114-staff
    exit "$rc"
}
trap resume EXIT
systemctl stop am114-staff
idle || { echo 'Queue changed. Deferring refresh.'; exit 3; }
changed=yes
systemctl stop "${services[@]}"
bash release/deploy/install_114_providers.sh live services "${keys[@]}"
install -m640 -g am114mon release/monitor/canvas_tracking.py "$app/"
bash release/deploy/install_114_providers.sh live canvas {1..8}
systemctl start "${services[@]}"
[[ $(systemctl show am114-providers-wan -p StateDirectory --value) == am114-providers-wan ]]
[[ $(stat -c %U:%a /var/lib/am114-providers-wan) == am114-p-wan:700 ]]
bash release/deploy/provision_114_pool.sh verify {1..8}
for unit in "${services[@]}"; do systemctl is-active --quiet "$unit"; done
# Never roll workers back under an open gateway, even if the subsequent TLS check fails.
changed=no
systemctl start am114-staff
code=$(curl --noproxy '*' --cacert /etc/comfy114-tls/root.crt --retry 12 --retry-connrefused --retry-delay 1 \
            --max-time 4 -o /dev/null -sS -w '%{http_code}' https://172.16.4.114/)
[[ $code == 403 ]]
trap - EXIT
echo 'Eight canvases ready. Staff gateway requires device authentication.'
