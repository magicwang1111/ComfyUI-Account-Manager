#!/bin/bash
# Run from the 114 release workspace. Provider changes and canvas restarts are separate.
# check services llm wan seedance     (offline, dummy configuration, slot 9 only)
# live services llm wan seedance      (one credential per service, idle socket activation)
# live canvas 1 2 3                   (only when the ingress has been drained)
set -euo pipefail
umask 022
lab=$(pwd -P)
[[ $lab =~ ^/home/ubuntu/work/am-acceptance\.[[:alnum:]]+$ && $EUID == 0 && $# -ge 3 ]]
stage=$1; mode=$2; shift 2
base=/opt/am114-business
canvas=/opt/am114-canvas
units=/etc/systemd/system
[[ -f $base/ready && -f $canvas/ready ]]
case $stage in
    check) ns=am114-check; slots=(9); short=c ;;
    live) ns=am114-providers; slots=({1..8}); short=p ;;
    *) exit 2;;
esac
clients=am114-${short}-clients
root=/opt/$ns
[[ ! -L $root ]]
install -d -m 755 "$root"
[[ $(stat -c %u:%a "$root") == 0:755 ]]
if ! getent group "$clients" >/dev/null; then groupadd --system "$clients"; fi
workers=$(for n in "${slots[@]}"; do id -u amcanvas"$n"; done | paste -sd,)
declare -A plugins=([llm]=ComfyUI-LLM [wan]=ComfyUI-Wan3.0-API [seedance]=ComfyUI-Seedance
    [kling]=Comfyui-Kling-Wrapper [gpt]=ComfyUI-GPT-image [banana]=ComfyUI-Nanobanana [dream]=ComfyUI-Seedream)
client_files=(release/deploy/provider_{client,wire,video,methods,fields,faults}.py)
if [[ $mode == canvas ]]; then
    keys=()
    for key in llm wan seedance kling gpt banana dream; do
        if systemctl is-active --quiet "$ns-$key.socket"; then
            [[ -S /run/$ns/$key.sock && $(stat -c %G:%a /run/$ns/$key.sock) == "$clients:660" ]]
            keys+=("$key")
        fi
    done
    ((${#keys[@]}>0))
    enabled=$(IFS=,; echo "${keys[*]}")
    sockets=$(printf '%s ' "${keys[@]/#/$ns-}" | sed 's/ /.socket /g')
    if [[ $stage == live ]]; then ! systemctl is-active --quiet am114-staff || exit 3; fi
    for n; do
        [[ " ${slots[*]} " == *" $n "* && $n =~ ^[1-9]$ ]]
        unit=am114-canvas@$n.service
        jail=$canvas/root-$n
        [[ ! -L $jail && $(stat -c %u:%a "$jail") == 0:755 ]]
        if systemctl is-active --quiet "$unit"; then
            runuser -u am114mon -- curl -fsS --max-time 8 --unix-socket /run/am114-canvas-$n/editor.sock http://localhost/api/prompt |
                python3 -c 'import sys,json; sys.exit(json.load(sys.stdin)["exec_info"]["queue_remaining"] != 0)'
        fi
        install -m 644 "${client_files[@]}" release/deploy/{provider_worker,canvas_114,business_nodes,canvas_media,canvas_workspace,canvas_events}.py "$jail/"
        cat >"$units/$unit.d/95-providers.conf" <<EOF
[Unit]
Wants=$sockets
After=$sockets
[Service]
BindReadOnlyPaths=/run/$ns
SupplementaryGroups=$clients
Environment=AM114_SHARED=1
ExecStart=
ExecStart=/runtime/bin/python -B -s /canvas_114.py --cpu --cache-none --disable-assets --disable-partner-nodes --disable-auto-launch --disable-metadata --offline --input-directory /var/lib/am114-canvas-%i/input --output-directory /var/lib/am114-canvas-%i/output --user-directory /var/lib/am114-canvas-%i/user --temp-directory /tmp --database-url sqlite:////var/lib/am114-canvas-%i/canvas.db --max-upload-size 257
Environment=AM114_PROVIDERS=$enabled AM114_ACCEPTANCE=$([[ $stage == check ]] && echo 1 || echo 0)
EOF
    done
    systemctl daemon-reload
    for n; do systemctl restart --no-block am114-canvas@"$n"; done
    echo "Connected: $enabled"
    exit
fi
[[ $mode == services ]]
if [[ $stage == check ]]; then
    install -m 600 release/tests/provider_mock_config.json "$root/mock.json"
    if [[ ! -f $root/sample.mp4 ]]; then
        "$base/bin/ffmpeg" -nostdin -v error -f lavfi -i testsrc2=s=384x384:r=12:d=2 -f lavfi -i sine=duration=2 -threads 1 -c:v libx264 -pix_fmt yuv420p -c:a aac "$root/sample.mp4"
    fi
fi
if [[ $stage == live ]]; then
    install -d -m 755 /opt/am114-audit
    install -m 644 release/{deploy/provider_audit_writer,monitor/provider_evidence,utils/api_log_dedupe,utils/scheduler_store}.py /opt/am114-audit/
    install -m 644 release/deploy/am114-audit@.{socket,service} "$units/"
fi
for key; do
    [[ $key =~ ^[a-z]+$ && -n ${plugins[$key]:-} ]]
    plugin=${plugins[$key]}; unit=$ns-$key; user=am114-$short-$key
    if [[ $stage == live ]] && systemctl is-active --quiet "$unit.service"; then
        echo "Leave active $unit untouched; drain first" >&2; exit 3
    fi
    if ! id "$user" >/dev/null 2>&1; then
        useradd --system --user-group --home-dir /nonexistent --shell /usr/sbin/nologin "$user"
    fi
    [[ $(id -Gn "$user") == "$user" && $(id -u "$user") != 0 ]]
    jail=$root/root-$key
    [[ ! -L $jail && -d $base/plugins/$plugin && ! -L $base/plugins/$plugin ]]
    [[ -z $(find "$base/plugins/$plugin" \( ! -user root -o -perm /022 -o -type l -o -iname 'config.local.json' -o -iname '.env' \) -print -quit) ]]
    install -d -m 755 "$jail" "$jail"/{etc,home,usr/bin,usr/lib,usr/lib64,root,core,opt,runtime,run,var/lib,proc,dev,sys,tmp,var/tmp,provider/plugin}
    for name in lib lib64; do
        if [[ ! -L $jail/$name ]]; then ln -s usr/"$name" "$jail/$name"; fi
        [[ $(readlink "$jail/$name") == usr/"$name" ]]
    done
    getent passwd "$user" >"$jail/etc/passwd"
    getent group "$user" >"$jail/etc/group"
    install -m 644 "${client_files[@]}" release/deploy/provider_{service,runtime,readiness}.py "$jail/"
    install -m 644 release/{deploy/provider_audit,monitor/provider_evidence,utils/api_audit}.py "$jail/"
    if [[ $key == llm || $key == wan ]]; then install -m 644 release/deploy/provider_bailian.py "$jail/"; fi
    if [[ $key == llm || $key == banana ]]; then install -m 644 release/deploy/provider_extra.py "$jail/"; fi
    if [[ $key == llm ]]; then install -m 644 release/deploy/provider_drama.py "$jail/"; fi
    paths=/core:/opt/am-lab-deps:/opt/am-triton
    if [[ $stage == check ]]; then
        credential=$root/mock.json
        install -d -m 755 "$jail/synthetic"
        install -m 644 release/tests/provider_mock_transport.py "$jail/synthetic/sitecustomize.py"
        install -m 644 "$root/sample.mp4" "$jail/sample.mp4"
        paths=/synthetic:/:$paths
        network=$'PrivateNetwork=yes\nIPAddressDeny=any\nRestrictAddressFamilies=AF_UNIX\nEnvironment=AM114_ACCEPTANCE=1'
    else
        credential=/etc/am114-provider/configs/$plugin/config.local.json
        [[ ! -e $jail/synthetic && ! -e $jail/sample.mp4 ]]
        network=$'RestrictAddressFamilies=AF_UNIX AF_INET\nBindReadOnlyPaths=/etc/ssl/certs/ca-certificates.crt /etc/nsswitch.conf /etc/resolv.conf\nIPAddressDeny=localhost link-local multicast 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10\nIPAddressAllow=127.0.0.53/32'
    fi
    [[ -f $credential && ! -L $credential && $(stat -c %u:%a "$credential") == 0:600 ]]
    cat >"$units/$unit.socket" <<EOF
[Unit]
Description=ComfyUI $key local provider socket ($stage)
[Socket]
ListenStream=/run/$ns/$key.sock
SocketMode=0660
SocketGroup=$clients
DirectoryMode=0755
RemoveOnStop=yes
[Install]
WantedBy=sockets.target
EOF
    cat >"$units/$unit.service" <<EOF
[Unit]
Description=ComfyUI $key API service ($stage)
[Service]
User=$user
Group=$user
RootDirectory=$jail
WorkingDirectory=/
MountAPIVFS=yes
BindReadOnlyPaths=/usr/lib /usr/lib64 /etc/ld.so.cache /etc/mime.types $canvas/core:/core $canvas/runtime:/runtime
BindReadOnlyPaths=$base/plugins/$plugin:/provider/plugin $base/deps/worker-deps:/opt/am-lab-deps $base/deps/triton-deps:/opt/am-triton
BindReadOnlyPaths=$base/bin/ffmpeg:/usr/bin/ffmpeg $base/bin/ffprobe:/usr/bin/ffprobe
LoadCredential=config.local.json:$credential
Environment=SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt PATH=/runtime/bin:/usr/bin PYTHONPATH=$paths LANG=C.UTF-8 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=2 MKL_NUM_THREADS=2 IMAGEIO_FFMPEG_EXE=/usr/bin/ffmpeg
Environment=AM114_WORKERS=$workers
$network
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
MemoryMax=5G
CPUQuota=250%
TasksMax=150
LimitCORE=0
ExecStart=/runtime/bin/python -B -s /provider_service.py $key
EOF
    # Keep the private receipt directory out of derived readiness and trial units.
    if [[ $key == wan || $key == seedance ]]; then
        printf 'StateDirectory=%s\nStateDirectoryMode=0700\n' "$unit" >>"$units/$unit.service"
    fi
    sed -e '/^ExecStart=/,$d' -e '/^Environment=AM114_ACCEPTANCE=/d' "$units/$unit.service" >"$units/$unit-ready.service"
    cat >>"$units/$unit-ready.service" <<EOF
PrivateNetwork=yes
IPAddressDeny=any
Type=oneshot
ExecStart=/runtime/bin/python -B -s /provider_readiness.py $key
EOF
done
systemctl daemon-reload
if [[ $stage == live ]]; then
    probes=()
    for key; do probes+=("$ns-$key-ready.service"); done
    systemctl start "${probes[@]}"
fi
for key; do
    unit=$ns-$key
    if [[ $stage == live ]]; then
        systemctl enable --now "am114-audit@$key.socket"
        systemctl restart "am114-audit@$key.service"
        echo "$unit configuration probe"
        journalctl --no-pager -o cat -u "$unit-ready.service" -n 8 | grep '^registry=' | tail -1 || true
        [[ $(systemctl show "$unit-ready.service" -p Result --value) == success ]]
        systemctl enable --now "$unit.socket"
    else
        systemctl start "$unit.socket"
        systemctl restart "$unit.service"
    fi
    systemctl is-active "$unit.socket"
done
