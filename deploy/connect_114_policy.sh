#!/bin/bash
set -euo pipefail
[[ $EUID == 0 && $(pwd -P) =~ ^/home/ubuntu/work/am-acceptance\.[[:alnum:]]+$ ]]
systemctl is-active --quiet am114-policy.socket
install -m 640 -o root -g am114mon release/monitor/{api,local_policy}.py /opt/am114-monitor/monitor/
install -d -m 755 /etc/systemd/system/am114-monitor.service.d
cat >/etc/systemd/system/am114-monitor.service.d/10-policy.conf <<'EOF'
[Unit]
Wants=am114-policy.socket
After=am114-policy.socket
[Service]
Environment=AM_POLICY_SOCKET=/run/am114-policy.sock
EOF
systemctl daemon-reload
systemctl restart am114-monitor
curl --noproxy '*' --cacert /etc/comfy114-tls/root.crt -fsS --retry 5 --retry-connrefused --retry-delay 1 --max-time 5 -o /dev/null https://172.16.4.114:8191/login
