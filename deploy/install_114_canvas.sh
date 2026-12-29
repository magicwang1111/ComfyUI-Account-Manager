#!/bin/bash
# Per-employee isolated CPU canvas. Slot 9 is for synthetic acceptance only.
set -euo pipefail
umask 022
lab=$(pwd -P)
[[ $lab =~ ^/home/ubuntu/work/am-acceptance\.[[:alnum:]]+$ && $EUID == 0 && $1 =~ ^[1-9]$ ]]
slot=$1
base=/opt/am114-canvas
[[ -f $base/ready && ! -L $base && $(stat -c %u:%a "$base") == 0:755 ]]
user=amcanvas$slot
jail=$base/root-$slot
if ! id "$user" >/dev/null 2>&1; then
    useradd --system --user-group --home-dir /nonexistent --shell /usr/sbin/nologin "$user"
fi
[[ $(id -Gn "$user") == "$user" && $(id -u "$user") != 0 ]]
install -d -m 755 "$jail" "$jail"/{etc,home,usr/bin,usr/lib,usr/lib64,root,core,runtime,run,var/lib,proc,dev,sys,tmp,var/tmp}
for name in lib lib64; do
    if [[ ! -e $jail/$name ]]; then ln -s usr/"$name" "$jail/$name"; fi
done
getent passwd "$user" >"$jail/etc/passwd"
getent group "$user" >"$jail/etc/group"
install -m 755 /usr/bin/setfacl "$jail/usr/bin/setfacl"
install -m 644 release/deploy/canvas_114.py "$jail/canvas.py"
cat >/etc/systemd/system/am114-canvas@.service <<EOF
[Unit]
Description=Isolated employee CPU canvas %i
StartLimitIntervalSec=150
StartLimitBurst=3
[Service]
User=amcanvas%i
Group=amcanvas%i
RootDirectory=$base/root-%i
MountAPIVFS=yes
BindReadOnlyPaths=/usr/lib /usr/lib64 /etc/ld.so.cache /etc/mime.types $base/core:/core $base/runtime:/runtime
WorkingDirectory=/core
StateDirectory=am114-canvas-%i
StateDirectoryMode=0700
RuntimeDirectory=am114-canvas-%i
RuntimeDirectoryMode=0700
Environment=HOME=/var/lib/am114-canvas-%i PATH=/runtime/bin:/usr/bin PYTHONPATH=/core CANVAS_GATEWAY_UID=$(id -u am114mon) LANG=C.UTF-8 HF_HUB_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 TRANSFORMERS_OFFLINE=1 PIP_NO_INDEX=1 OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=2 MKL_NUM_THREADS=2
ExecStart=/runtime/bin/python -B -s /canvas.py --cpu --disable-assets --disable-partner-nodes --disable-auto-launch --disable-metadata --offline --input-directory /var/lib/am114-canvas-%i/input --output-directory /var/lib/am114-canvas-%i/output --user-directory /var/lib/am114-canvas-%i/user --temp-directory /tmp --database-url sqlite:////var/lib/am114-canvas-%i/canvas.db
Restart=on-failure
RestartSec=12
PrivateNetwork=yes
IPAddressDeny=any
RestrictAddressFamilies=AF_UNIX
ProtectSystem=strict
ProtectHome=tmpfs
PrivateTmp=yes
PrivateDevices=yes
PrivateIPC=yes
ProtectProc=invisible
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
NoNewPrivileges=yes
CapabilityBoundingSet=
RestrictSUIDSGID=yes
RestrictNamespaces=yes
LockPersonality=yes
UMask=0077
MemoryMax=3G
CPUQuota=200%
TasksMax=100
LimitCORE=0
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl restart "am114-canvas@$slot"
for _ in {1..100}; do
    if runuser -u am114mon -- curl -fs --max-time 3 --unix-socket "/run/am114-canvas-$slot/editor.sock" http://localhost/api/object_info >/dev/null; then
        if [[ $slot != 9 ]]; then systemctl enable "am114-canvas@$slot"; fi
        echo "Canvas $slot ready"
        exit 0
    fi
    systemctl is-active --quiet "am114-canvas@$slot" || break
    sleep 1
done
journalctl --no-pager -u "am114-canvas@$slot" -n 28
exit 1
