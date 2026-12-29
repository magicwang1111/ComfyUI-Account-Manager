#!/bin/bash
# Initial installation. Login is the only public page. No account or password is seeded.
set -euo pipefail
umask 077
lab=$(pwd -P)
[[ $lab =~ ^/home/ubuntu/work/am-acceptance\.[[:alnum:]]+$ && $EUID == 0 ]]
app=/opt/am114-monitor
data=/var/lib/am114-monitor
jobs=$lab/worker/jobs
tls=/etc/comfy114-tls
[[ -d mon-deps && ! -L mon-deps && -f release/tools/first_admin.py ]]
[[ ! -e $app && ! -e $data && ! -e /etc/systemd/system/am114-monitor.service ]]
openssl verify -CAfile "$tls/root.crt" -purpose sslserver -verify_ip 172.16.4.114 "$tls/server.crt"
useradd --system --user-group --home-dir "$data" --shell /usr/sbin/nologin am114mon
install -d -m 750 -g am114mon "$app" "$app/tools" "$app/utils" /etc/am114-monitor
install -d -m 700 -o am114mon -g am114mon "$data"
cp -R release/monitor "$app/"
mkdir "$app/account-manager-web"
cp release/account-manager-web/administration.{html,js,css} "$app/account-manager-web/"
cp -R mon-deps "$app/deps"
cp release/tools/{first_admin,mfa_console}.py "$app/tools/"
cp release/utils/{users_db,validate}.py "$app/utils/"
chown -R root:am114mon "$app"
chmod -R u=rwX,g=rX,o= "$app"
printf '{}' > "$data/users_db.json"
chown am114mon:am114mon "$data/users_db.json"
openssl rand -base64 32 | tr '+/' '-_' > /etc/am114-monitor/totp.key
chown root:am114mon /etc/am114-monitor/totp.key
chmod 640 /etc/am114-monitor/totp.key
cat >/usr/local/sbin/am114-admin <<'CONSOLE'
#!/bin/bash
set -eu
cd /opt/am114-monitor
exec runuser -u am114mon -- env -i PATH=/usr/bin:/bin LANG=C.UTF-8 AM_CREDENTIALS_DIRECTORY=/etc/am114-monitor PYTHONPATH=/opt/am114-monitor/deps /usr/bin/python3 -B -s -m tools.first_admin
CONSOLE
chmod 700 /usr/local/sbin/am114-admin
(cd "$app" && runuser -u am114mon -- env -i PATH=/usr/bin:/bin LANG=C.UTF-8 AM_CREDENTIALS_DIRECTORY=/etc/am114-monitor PYTHONPATH="$app/deps" /usr/bin/python3 -B -s -m tools.mfa_console init-isolated --users "$data/users_db.json")
setfacl -m u:am114mon:rx "$jobs"
for f in "$jobs"/{scheduler,history}.sqlite3{,-wal,-shm}; do
    [[ -f $f && ! -L $f && $(stat -c %U "$f") == comfy114 ]]
    setfacl -P -m u:am114mon:r-- "$f"
done
cat >/etc/systemd/system/am114-monitor.service <<EOF
[Unit]
Description=ComfyUI 114 HTTPS account monitor
After=network-online.target
Wants=network-online.target
[Service]
User=am114mon
Group=am114mon
WorkingDirectory=$app
Environment=PYTHONPATH=$app/deps AM_CREDENTIALS_DIRECTORY=/etc/am114-monitor
LoadCredential=server.key:$tls/server.key
LoadCredential=server.crt:$tls/server.crt
ProtectHome=tmpfs
BindReadOnlyPaths=$jobs:/opt/am114-jobs
ExecStart=/usr/bin/python3 -B -s -m monitor --host 172.16.4.114 --port 8191 --scheduler /opt/am114-jobs/scheduler.sqlite3 --history /opt/am114-jobs/history.sqlite3 --users $data/users_db.json --database $data/monitor.sqlite3 --session-hours 2 --tls-cert %d/server.crt --tls-key %d/server.key
Restart=on-failure
RestartSec=8
NoNewPrivileges=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectSystem=strict
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
CapabilityBoundingSet=
UMask=0077
ReadWritePaths=$data
RestrictAddressFamilies=AF_INET AF_UNIX
IPAddressDeny=any
IPAddressAllow=172.16.4.0/24 172.100.19.36/32
[Install]
WantedBy=multi-user.target
EOF
chmod 644 /etc/systemd/system/am114-monitor.service
systemctl daemon-reload
systemctl start am114-monitor
curl --noproxy '*' --cacert "$tls/root.crt" -fsS --retry 5 --retry-connrefused --retry-delay 1 --max-time 5 -o /dev/null https://172.16.4.114:8191/login
