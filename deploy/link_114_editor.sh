#!/bin/bash
set -euo pipefail
[[ $EUID == 0 && $(pwd -P) =~ ^/home/ubuntu/work/am-acceptance\.[[:alnum:]]+$ && ${1:-} =~ ^[a-zA-Z][a-zA-Z0-9_]{2,31}$ ]]
base=/opt/am114-monitor/monitor
install -m 640 -g am114mon release/monitor/editor_identity.py "$base/"
install -m 640 -g am114mon release/monitor/security/{admin,enrollment,identity,passkey_http}.py "$base/security/"
for unit in staff issuer monitor; do
    drop=/etc/systemd/system/am114-$unit.service.d
    install -d -m 755 "$drop"
    printf '[Service]\nEnvironment=AM_114_EDITOR_ADMIN=%s\n' "$1" >"$drop/30-editor.conf"
done
systemctl daemon-reload
systemctl restart am114-issuer am114-monitor
bash release/deploy/install_114_staff.sh
systemctl is-active am114-issuer am114-monitor am114-staff
