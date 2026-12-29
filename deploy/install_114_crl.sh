#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
install -m 700 publish_114_crl.sh /usr/local/sbin/am114-refresh-crl
install -m 644 serve_114_crl.py /usr/local/lib/am114-crl.py
cat >/etc/systemd/system/am114-refresh-crl.service <<'EOF'
[Service]
Type=oneshot
PrivateNetwork=true
ExecStart=/usr/local/sbin/am114-refresh-crl
EOF
cat >/etc/systemd/system/am114-refresh-crl.timer <<'EOF'
[Timer]
OnCalendar=daily
Persistent=true
[Install]
WantedBy=timers.target
EOF
cat >/etc/systemd/system/am114-crl.service <<'EOF'
[Unit]
After=network-online.target
Wants=network-online.target
[Service]
ExecStart=/usr/bin/python3 -I -B /usr/local/lib/am114-crl.py
DynamicUser=true
NoNewPrivileges=true
PrivateTmp=true
PrivateDevices=true
ProtectSystem=strict
ProtectHome=true
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
AmbientCapabilities=CAP_NET_BIND_SERVICE
IPAddressDeny=any
IPAddressAllow=10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 172.100.19.0/24 172.100.61.0/24
TasksMax=80
MemoryMax=96M
Restart=on-failure
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
if [[ ! -s /var/lib/am114-crl/114.crl ]] || ! systemctl is-active --quiet am114-refresh-crl.timer ||
    [[ $(stat -c %Y /var/lib/am114-crl/114.crl) -lt $(date -d yesterday +%s) ]]; then
    systemctl start am114-refresh-crl.service
fi
openssl crl -inform DER -in /var/lib/am114-crl/114.crl -verify -CAfile /etc/comfy114-tls/root.crt -noout -nextupdate
systemctl enable --now am114-refresh-crl.timer
systemctl enable am114-crl.service
systemctl restart am114-crl.service
curl --noproxy '*' -fsS --retry-connrefused --retry-delay 1 --retry 3 http://172.16.4.114/114.crl | cmp - /var/lib/am114-crl/114.crl
for network in 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 172.100.19.0/24 172.100.61.0/24; do
    ufw allow in on eth0 from "$network" to 172.16.4.114 port 80 proto tcp comment '114 signed CRL only'
done
