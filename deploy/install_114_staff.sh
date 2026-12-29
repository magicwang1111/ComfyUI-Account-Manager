#!/bin/bash
set -euo pipefail
[[ $EUID == 0 && $(pwd -P) =~ ^/home/ubuntu/work/am-acceptance\.[[:alnum:]]+$ ]]
app=/opt/am114-monitor
data=/var/lib/am114-monitor
tls=/etc/comfy114-tls
[[ -s $data/security-data/security.sqlite3 && -s /etc/am114-enroll/client-ca.crt ]]
install -m 640 -g am114mon release/monitor/security/identity.py "$app/monitor/security/"
install -m 640 -g am114mon release/monitor/staff_114.py "$app/monitor/"
install -m 640 -g am114mon release/monitor/static/{staff.html,login.js} "$app/monitor/static/"
for file in passkey.html css/styles.css assets/1.png; do
    install -D -m 640 -g am114mon "release/account-manager-web/$file" "$app/account-manager-web/$file"
done
front=/opt/am114-canvas/runtime/lib/python3.11/site-packages/comfyui_frontend_package/static
[[ -f $front/index.html && -f $front/assets/index-D8i_58Jp.js && -S /run/am114-canvas-1/editor.sock ]]
install -d -m 755 /opt/am114-frontend
cp -R "$front/." /opt/am114-frontend/
chmod -R a+rX,go-w /opt/am114-frontend
install -d -m 700 -o am114mon -g am114mon /var/lib/am114-slots
install -m 640 -g am114mon release/monitor/{canvas_policy,canvas_114}.py "$app/monitor/"
cat >/etc/systemd/system/am114-staff.service <<EOF
[Unit]
Description=ComfyUI device-bound employee sign-in
After=network-online.target
Wants=network-online.target
[Service]
User=am114mon
Group=am114mon
WorkingDirectory=$app
Environment=AM_CANVAS=pilot PYTHONPATH=$app/deps AM_CREDENTIALS_DIRECTORY=/etc/am114-monitor
LoadCredential=server.key:$tls/server.key
LoadCredential=server.crt:$tls/server.crt
LoadCredential=client-ca.crt:/etc/am114-enroll/client-ca.crt
ExecStart=/usr/bin/python3 -B -s -m monitor.staff_114
Restart=on-failure
RestartSec=5
ProtectHome=tmpfs
ProtectSystem=strict
PrivateDevices=yes
PrivateTmp=yes
NoNewPrivileges=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
ProtectProc=invisible
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
AmbientCapabilities=CAP_NET_BIND_SERVICE
ReadWritePaths=$data /var/lib/am114-slots
InaccessiblePaths=/etc/comfy114-tls /etc/am114-enroll -/run/am114-policy.sock -/run/am114-issuer.sock
RestrictAddressFamilies=AF_INET AF_UNIX
IPAddressDeny=any
IPAddressAllow=10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 172.100.19.0/24 172.100.61.0/24
UMask=0077
MemoryMax=1G
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable am114-staff
systemctl restart am114-staff
code=$(curl --noproxy '*' --cacert "$tls/root.crt" -sS --retry 15 --retry-connrefused --retry-delay 1 --max-time 4 -o /dev/null -w '%{http_code}' https://172.16.4.114/)
[[ $code == 403 ]]
for network in 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 172.100.19.0/24 172.100.61.0/24; do
    ufw allow in on eth0 from "$network" to 172.16.4.114 port 443 proto tcp comment '114 staff mTLS'
done
