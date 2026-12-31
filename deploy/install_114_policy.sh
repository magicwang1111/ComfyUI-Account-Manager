#!/bin/bash
# Run from the private 114 release staging directory after the workers are ready.
set -euo pipefail
lab=$(pwd -P)
[[ $lab =~ ^/home/ubuntu/work/am-acceptance\.[[:alnum:]]+$ && $EUID == 0 ]]
[[ -f worker/leases.sqlite3 && -f worker/jobs/scheduler.sqlite3 ]]
app=/opt/am114-policy
user=comfy114
install -d -m 755 "$app" "$app/am_runtime" "$app/am_runtime/utils" "$app/am_runtime/monitor" "$app/monitor"
if [[ ! -d admin-deps/bleach ]]; then
    runuser -u ubuntu -- /home/ubuntu/work/miniconda/envs/comfyui/bin/python -m pip --python /usr/bin/python3 install --disable-pip-version-check --only-binary=:all: --target admin-deps --ignore-installed -q bleach==6.3.0
fi
install -d -m 755 "$app/deps"
cp -R mon-deps/. admin-deps/. "$app/deps/"
chmod -R a+rX,go-w "$app/deps"
install -m 644 release/utils/{direct_gate,direct_diagnostics,port_leases,port_policy,sanitizer,scheduler_store,sqlite_metrics,validate}.py "$app/am_runtime/utils/"
install -m 644 release/monitor/admin_bridge.py "$app/am_runtime/monitor/"
install -m 644 release/monitor/{pool_admission,policy_service,connection_storage,upload_storage}.py "$app/monitor/"
install -m 644 nodes/ComfyUI-Account-Manager/config.json "$app/config.json"
cat >/etc/systemd/system/am114-policy.socket <<'EOF'
[Socket]
ListenStream=/run/am114-policy.sock
SocketUser=am114mon
SocketMode=0600
RemoveOnStop=yes
[Install]
WantedBy=sockets.target
EOF
cat >/etc/systemd/system/am114-policy.service <<EOF
[Unit]
Requires=am114-policy.socket
After=am114-policy.socket
[Service]
WorkingDirectory=$app
User=$user
Group=$user
Environment=PYTHONPATH=$app/deps
ExecStart=/usr/bin/python3 -s -B -m monitor.policy_service
ProtectHome=tmpfs
ProtectSystem=strict
BindPaths=$lab/worker:/var/lib/am-lab
PrivateNetwork=yes
PrivateTmp=yes
NoNewPrivileges=yes
ProtectKernelTunables=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_UNIX
InaccessiblePaths=/var/lib/am114-monitor /etc/am114-monitor /etc/comfy114-tls
CapabilityBoundingSet=
UMask=0077
MemoryMax=400M
EOF
install -D -m 644 release/deploy/114-admission.conf /etc/systemd/system/am114-policy.service.d/114-admission.conf
systemctl daemon-reload
systemctl enable --now am114-policy.socket
systemctl restart am114-policy.service
