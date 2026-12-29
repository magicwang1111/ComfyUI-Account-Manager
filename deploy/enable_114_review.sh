#!/bin/bash
set -euo pipefail
[[ $EUID == 0 && $(pwd -P) =~ ^/home/ubuntu/work/am-acceptance\.[[:alnum:]]+$ ]]
install -m 640 -o root -g am114mon release/monitor/security/admin.py /opt/am114-monitor/monitor/security/
install -d -m 755 /etc/systemd/system/am114-monitor.service.d
printf '%s\n' '[Service]' 'Environment=AM_DEVICE_REVIEW=114' >/etc/systemd/system/am114-monitor.service.d/20-review.conf
systemctl daemon-reload
systemctl restart am114-monitor
curl --noproxy '*' --cacert /etc/comfy114-tls/root.crt -fsS --retry 12 --retry-connrefused --retry-delay 1 --max-time 5 -o /dev/null https://172.16.4.114:8191/login
