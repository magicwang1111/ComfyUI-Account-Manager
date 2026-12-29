#!/bin/bash
# Slot-scoped upgrade only. Explicitly select temporary 9 for acceptance.
set -euo pipefail
umask 022
lab=$(pwd -P)
[[ $lab =~ ^/home/ubuntu/work/am-acceptance\.[[:alnum:]]+$ && $EUID == 0 && $1 =~ ^[1-9]$ ]]
slot=$1
base=/opt/am114-business
jail=/opt/am114-canvas/root-$slot
[[ -f $base/ready && -d $jail && ! -L $jail && $(stat -c %u:%a "$jail") == 0:755 ]]
unit=am114-canvas@$slot.service
path=/etc/systemd/system/$unit.d
install -d -m 755 "$path" "$jail/core/custom_nodes" "$jail/core/models" "$jail/opt"
install -m 644 release/deploy/{business_nodes,canvas_114}.py "$jail/"
media=0
if [[ -f release/deploy/canvas_media.py ]]; then
    install -m 644 release/deploy/canvas_media.py "$jail/"
    media=1
fi
cat >"$path/90-business.conf" <<EOF
[Service]
BindReadOnlyPaths=$base/plugins:/core/custom_nodes $lab/worker-deps:/opt/am-lab-deps $lab/triton-deps:/opt/am-triton
BindReadOnlyPaths=$base/bin/ffmpeg:/usr/bin/ffmpeg $base/bin/ffprobe:/usr/bin/ffprobe
TemporaryFileSystem=/core/models:mode=1777
Environment=AM114_BUSINESS=1 AM114_MEDIA=$media PYTHONPATH=/core:/opt/am-lab-deps:/opt/am-triton IMAGEIO_FFMPEG_EXE=/usr/bin/ffmpeg
ExecStart=
ExecStart=/runtime/bin/python -B -s /canvas_114.py --cpu --disable-assets --disable-partner-nodes --disable-auto-launch --disable-metadata --offline --input-directory /var/lib/am114-canvas-%i/input --output-directory /var/lib/am114-canvas-%i/output --user-directory /var/lib/am114-canvas-%i/user --temp-directory /tmp --database-url sqlite:////var/lib/am114-canvas-%i/canvas.db --max-upload-size 257
MemoryMax=5G
TasksMax=175
EOF
systemctl daemon-reload
systemctl restart "$unit"
for _ in {1..120}; do
    if runuser -u am114mon -- curl -fs --max-time 5 --unix-socket "/run/am114-canvas-$slot/editor.sock" http://localhost/am114/nodes | python3 -c 'import json,sys; j=sys.stdin.read(); sys.exit(0 if j and len(json.loads(j)["nodes"])>=100 else 1)'; then
        echo "Business canvas $slot ready"
        exit 0
    fi
    systemctl is-active --quiet "$unit" || break
    sleep 1
done
exit 1
