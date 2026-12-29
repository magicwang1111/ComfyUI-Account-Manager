#!/bin/bash
# Install from the reviewed 114 release. No device CA is installed in the workstation trust store.
set -euo pipefail
umask 077
lab=$(pwd -P)
[[ $lab =~ ^/home/ubuntu/work/am-acceptance\.[[:alnum:]]+$ && $EUID == 0 ]]
[[ $# == 0 || ( $# == 1 && $1 == --open ) ]]
app=/opt/am114-monitor
data=/var/lib/am114-monitor
edge=/opt/am114-enroll
tls=/etc/comfy114-tls
ca=/etc/am114-enroll
[[ -s $data/security-data/security.sqlite3 && -e $data/security-data/initialized && -s $data/users_db.json ]]
[[ -f release/monitor/enroll_114.py && -f /opt/am114-policy/deps/aiohttp/__init__.py ]]
grep -q 'def application(.*local_peer=' release/monitor/device_issuer.py
openssl verify -CAfile "$tls/root.crt" -purpose sslserver -verify_ip 172.16.4.114 "$tls/server.crt"
if [[ ! -e $ca ]]; then
    [[ ! -e /etc/systemd/system/am114-issuer.service ]]
    install -d -m 700 "$ca"
    openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:secp384r1 |
        systemd-creds encrypt --with-key=host --name=client-ca.key - "$ca/client-ca.cred"
    openssl req -new -x509 -sha384 -days 1825 \
        -key <(systemd-creds decrypt --name=client-ca.key "$ca/client-ca.cred" -) \
        -subj '/CN=ComfyUI 114 Employee Device CA' \
        -addext 'basicConstraints=critical,CA:TRUE,pathlen:0' \
        -addext 'keyUsage=critical,keyCertSign,cRLSign' \
        -addext 'extendedKeyUsage=clientAuth' -addext 'subjectKeyIdentifier=hash' -out "$ca/client-ca.crt"
fi
[[ ! -L $ca && $(stat -c %u:%a "$ca") == 0:700 && -s $ca/client-ca.cred && -s $ca/client-ca.crt ]]
openssl verify -CAfile "$ca/client-ca.crt" "$ca/client-ca.crt"
openssl x509 -in "$ca/client-ca.crt" -noout -dates -fingerprint -sha256
if ! id am114edge >/dev/null 2>&1; then
    useradd --system --user-group --home-dir /nonexistent --shell /usr/sbin/nologin am114edge
fi
[[ $(id -Gn am114edge) == am114edge && $(id -u am114edge) != 0 ]]
install -d -m 750 -g am114edge "$edge"
install -m 640 -g am114edge release/monitor/enroll_114.py "$edge/"
install -m 640 -g am114mon release/monitor/{device_issuer,enroll_114}.py "$app/monitor/"
cat >/etc/systemd/system/am114-issuer.socket <<'EOF'
[Socket]
ListenStream=/run/am114-issuer.sock
SocketUser=am114edge
SocketMode=0600
RemoveOnStop=yes
[Install]
WantedBy=sockets.target
EOF
cat >/etc/systemd/system/am114-issuer.service <<EOF
[Unit]
Requires=am114-issuer.socket
After=am114-issuer.socket
[Service]
User=am114mon
Group=am114mon
WorkingDirectory=$app
Environment=PYTHONPATH=$app/deps
LoadCredentialEncrypted=client-ca.key:$ca/client-ca.cred
LoadCredential=client-ca.crt:$ca/client-ca.crt
ExecStart=/usr/bin/python3 -B -s -m monitor.enroll_114 issuer
PrivateNetwork=yes
RestrictAddressFamilies=AF_UNIX
InaccessiblePaths=/etc/am114-monitor /etc/comfy114-tls /etc/am114-enroll -/run/am114-policy.sock
ReadWritePaths=$data/security-data
EOF
cat >/etc/systemd/system/am114-enroll.service <<EOF
[Unit]
Description=ComfyUI 114 employee device enrollment HTTPS
Wants=network-online.target
Requires=am114-issuer.socket
After=network-online.target am114-issuer.socket
[Service]
User=am114edge
Group=am114edge
WorkingDirectory=$edge
Environment=PYTHONPATH=/opt/am114-policy/deps
LoadCredential=server.key:$tls/server.key
LoadCredential=server.crt:$tls/server.crt
ExecStart=/usr/bin/python3 -B -s $edge/enroll_114.py edge
Restart=on-failure
RestartSec=8
InaccessiblePaths=/etc/am114-monitor /etc/comfy114-tls /etc/am114-enroll $data
RestrictAddressFamilies=AF_INET AF_UNIX
IPAddressDeny=any
IPAddressAllow=10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 172.100.19.0/24 172.100.61.0/24
EOF
for unit in /etc/systemd/system/am114-{issuer,enroll}.service; do
    cat >>"$unit" <<'EOF'
ProtectHome=yes
ProtectSystem=strict
ProtectProc=invisible
NoNewPrivileges=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
CapabilityBoundingSet=
UMask=0077
MemoryMax=300M
LimitCORE=0
EOF
done
cat >>/etc/systemd/system/am114-enroll.service <<'EOF'
[Install]
WantedBy=multi-user.target
EOF
chmod 644 /etc/systemd/system/am114-{issuer.service,issuer.socket,enroll.service}
systemctl daemon-reload
systemctl enable --now am114-issuer.socket
systemctl restart am114-issuer.service
systemctl restart am114-enroll.service
for endpoint in request poll; do
    response=$(curl --noproxy '*' --cacert "$tls/root.crt" -sS --retry 5 --retry-connrefused --retry-delay 1 \
        --max-time 5 -H 'Content-Type: application/json' -d '{}' -w '%{http_code}' "https://172.16.4.114:9445/$endpoint")
    [[ $response == '{"error": "invalid_token"}400' ]]
    echo "$endpoint: rejected empty proof"
done
systemctl enable am114-enroll.service
if [[ ${1:-} == --open ]]; then
    LC_ALL=C ufw status | grep -q '^Status: active'
    for source in 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 172.100.19.0/24 172.100.61.0/24; do
        ufw allow in on eth0 proto tcp from "$source" to 172.16.4.114 port 9445 comment '114 device enrollment only'
    done
fi
