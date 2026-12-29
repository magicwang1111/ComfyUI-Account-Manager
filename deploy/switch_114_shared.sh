#!/bin/bash
# Single cutover from legacy employee slots. Run in the verified 114 release directory.
set -euo pipefail
umask 077
[[ $(pwd -P) =~ ^/home/ubuntu/work/am-acceptance\.[[:alnum:]]+$ && $EUID == 0 && ${1:-} == --apply ]]
app=/opt/am114-monitor/monitor
control=/etc/systemd/system/am114-staff.service.d/95-shared.conf
[[ ! -e $control && ! -L $control ]]
for name in llm wan seedance kling gpt banana dream; do systemctl is-active --quiet "am114-providers-$name.socket"; done
empty() {
    local n
    for n in {1..8}; do
        runuser -u am114mon -- curl -fsS --max-time 4 --unix-socket /run/am114-canvas-$n/editor.sock http://localhost/api/prompt |
           /usr/bin/python3 -c 'import sys,json; sys.exit(json.load(sys.stdin)["exec_info"]["queue_remaining"] != 0)' || return 1
    done
    runuser -u am114mon -- /usr/bin/python3 -I -c "import sqlite3; d=sqlite3.connect('file:/var/lib/am114-monitor/monitor.sqlite3?mode=ro',uri=True); exit(bool(d.execute('select 1 from canvas_pending limit 1').fetchone()))"
}
empty
backup=$(mktemp -d /var/backups/am114-shared.XXXXXXXX)
echo "Backup: $backup"
cp -a "$app"/{staff_114,canvas_114,canvas_business,api,reports}.py "$backup/"
for n in {1..8}; do
    mkdir "$backup/$n"
    cp -a /opt/am114-canvas/root-"$n"/{canvas_114,canvas_media,business_nodes}.py "$backup/$n/"
    [[ ! -e /etc/systemd/system/am114-canvas@$n.service.d/95-providers.conf ]]
done
install -m 640 -g am114mon release/monitor/canvas_accounts.py "$app/"
install -m 700 release/deploy/migrate_114_workspaces.py /opt/am114-providers/
/usr/bin/python3 -IB /opt/am114-providers/migrate_114_workspaces.py
systemctl stop am114-staff
if ! empty; then systemctl start am114-staff; echo 'Queue changed. Try after it drains.'; exit 3; fi
systemctl stop am114-canvas@{1..8}.service
/usr/bin/python3 -IB /opt/am114-providers/migrate_114_workspaces.py --apply
/usr/bin/python3 -IB /opt/am114-providers/migrate_114_workspaces.py
install -m 640 -g am114mon release/monitor/{staff_114,canvas_114,canvas_business,api,reports}.py "$app/"
printf '[Service]\nEnvironment=AM_CANVAS=shared\n' >"$control"
chmod 644 "$control"
bash release/deploy/install_114_providers.sh live canvas {1..8}
systemctl restart am114-monitor
bash release/deploy/provision_114_pool.sh verify {1..8}
systemctl start am114-staff
systemctl is-active am114-staff am114-monitor
