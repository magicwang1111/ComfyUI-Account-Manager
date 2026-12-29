#!/bin/bash
# Prepare inactive employee slots behind the existing systemd template. No TCP listeners.
# Run from the reviewed release workspace: sudo bash release/deploy/provision_114_pool.sh prepare 2 3 4 5 6 7 8
# Then start selected idle slots: sudo bash release/deploy/provision_114_pool.sh start 2 3
set -euo pipefail
umask 022
lab=$(pwd -P)
[[ $lab =~ ^/home/ubuntu/work/am-acceptance\.[[:alnum:]]+$ && $EUID == 0 && $# -ge 2 ]]
mode=$1; shift
[[ $mode == prepare || $mode == start || $mode == verify ]]
for slot; do [[ $slot =~ ^[1-8]$ ]]; done
base=/opt/am114-business
canvas=/opt/am114-canvas
deps=$base/deps
[[ -f /etc/systemd/system/am114-canvas@.service && -f $base/ready && -f $canvas/ready ]]
for root in "$base" "$canvas"; do [[ ! -L $root && $(stat -c %u:%a "$root") == 0:755 ]]; done
if [[ $mode == prepare && ! -e $deps ]]; then
    stage=$(mktemp -d "$base/.deps.XXXXXXXX")
    # Copy as the release user, never follow symbolic links, never reuse mutable directories.
    runuser -u ubuntu -- tar --exclude='__pycache__' --exclude='*.pyc' -cf - worker-deps triton-deps |
        tar -C "$stage" --no-same-owner --no-same-permissions -xf -
    [[ -z $(find "$stage" \( ! -type d ! -type f -o -iname '*.key' -o -iname '*.env' -o -iname '*.pem' -o -iname '*.p12' -o -iname '*.sqlite*' \) -print -quit) ]]
    chmod -R a+rX,go-w,a-s "$stage"
    mv -T "$stage" "$deps"
fi
[[ -d $deps/worker-deps && -d $deps/triton-deps ]]
[[ -z $(find "$base" \( ! -user root -o -perm /022 -o -type l \) -print -quit) ]]
for slot; do
    unit=am114-canvas@$slot.service
    path=/etc/systemd/system/$unit.d
    jail=$canvas/root-$slot
    user=amcanvas$slot
    state=/var/lib/am114-canvas-$slot
    if [[ $mode == prepare ]]; then
        [[ $(systemctl show -p ActiveState --value "$unit") == inactive ]]
        if ! id "$user" >/dev/null 2>&1; then
            useradd --system --user-group --home-dir /nonexistent --shell /usr/sbin/nologin "$user"
        fi
        [[ $(id -Gn "$user") == "$user" && $(id -u "$user") != 0 && ! -L $jail && ! -L $state ]]
        install -d -m 755 "$path" "$jail" "$jail"/{etc,home,usr/bin,usr/lib,usr/lib64,root,core/custom_nodes,core/models,opt,runtime,run,var/lib,proc,dev,sys,tmp,var/tmp}
        for name in lib lib64; do
            if [[ ! -L $jail/$name ]]; then ln -s usr/"$name" "$jail/$name"; fi
            [[ $(readlink "$jail/$name") == usr/"$name" ]]
        done
        getent passwd "$user" >"$jail/etc/passwd"
        getent group "$user" >"$jail/etc/group"
        install -m 755 /usr/bin/setfacl "$jail/usr/bin/setfacl"
        install -m 644 release/deploy/{business_nodes,canvas_114,canvas_media}.py "$jail/"
        # Only create the state root. The worker creates its own private subdirectories.
        if [[ ! -e $state ]]; then install -d -o "$user" -g "$user" -m 700 "$state"; fi
        [[ $(stat -c %U:%a "$state") == "$user:700" ]]
        cat >"$path/90-business.conf" <<EOF
[Service]
BindReadOnlyPaths=$base/plugins:/core/custom_nodes $deps/worker-deps:/opt/am-lab-deps $deps/triton-deps:/opt/am-triton
BindReadOnlyPaths=$base/bin/ffmpeg:/usr/bin/ffmpeg $base/bin/ffprobe:/usr/bin/ffprobe
TemporaryFileSystem=/core/models:mode=1777,size=32M
Environment=AM114_BUSINESS=1 AM114_MEDIA=1 PYTHONPATH=/core:/opt/am-lab-deps:/opt/am-triton IMAGEIO_FFMPEG_EXE=/usr/bin/ffmpeg
ExecStart=
ExecStart=/runtime/bin/python -B -s /canvas_114.py --cpu --disable-assets --disable-partner-nodes --disable-auto-launch --disable-metadata --offline --input-directory /var/lib/am114-canvas-%i/input --output-directory /var/lib/am114-canvas-%i/output --user-directory /var/lib/am114-canvas-%i/user --temp-directory /tmp --database-url sqlite:////var/lib/am114-canvas-%i/canvas.db --max-upload-size 257
MemoryMax=2600M
CPUQuota=150%
TasksMax=175
EOF
        echo "prepared $slot"
        continue
    fi
    [[ -f $path/90-business.conf && -f $jail/canvas_media.py ]]
    [[ $(systemctl show -p User --value "$unit") == "$user" && $(systemctl show -p PrivateNetwork --value "$unit") == yes ]]
    [[ $(systemctl show -p RestrictAddressFamilies --value "$unit") == AF_UNIX ]]
    [[ $(systemctl show -p BindReadOnlyPaths --value "$unit") != *'/home/'* ]]
    if [[ $mode == start ]]; then systemctl start "$unit"; fi
    ready=no
    for _ in {1..90}; do
        systemctl is-active --quiet "$unit" || break
        if runuser -u am114mon -- curl -fs --max-time 4 -H 'X-AM-Workspace: 00000000000000000000000000000000' --unix-socket "/run/am114-canvas-$slot/editor.sock" http://localhost/api/object_info |
            python3 -c 'import json,sys; j=sys.stdin.read(); sys.exit(0 if j and len(json.loads(j))==150 else 1)'; then
            ready=yes; break
        fi
        sleep 1
    done
    [[ $ready == yes && $(stat -c %U:%a "$state") == "$user:700" ]]
    pid=$(systemctl show -p MainPID --value "$unit")
    awk '$5 ~ /^\/(core\/custom_nodes|runtime|opt\/am-triton|opt\/am-lab-deps|usr\/bin\/ffmpeg|usr\/bin\/ffprobe)$/ && $6 ~ /^ro,/ {n++} END {exit n!=6}' "/proc/$pid/mountinfo"
    echo "ready $slot memory=$(systemctl show -p MemoryCurrent --value "$unit")"
done
if [[ $mode == prepare ]]; then systemctl daemon-reload; fi
