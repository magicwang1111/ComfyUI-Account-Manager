set -euo pipefail
umask 022
lab=$(pwd -P)
[[ $EUID == 0 && $# -ge 3 && $2 == services ]]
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
declare -A plugins=([mps]=ComfyUI-Super-Resolution [las]=ComfyUI-Super-Resolution [mediakit]=ComfyUI-Super-Resolution [subtitle]=ComfyUI-Subtitle [speech]=ComfyUI-TTS [qimage]=ComfyUI-Qwen-Image-Api [genimage]=ComfyUI-GPT-image [nano]=ComfyUI-Nanobanana [wanvideo]=ComfyUI-Wan3.0-API [ark]=ComfyUI-Seedance [minih]=ComfyUI-MiniMax-H3-API [kvideo]=Comfyui-Kling-Wrapper [horse]=ComfyUI-Happyhorse-Wrapper [prep]=ComfyUI-Video-Preprocess)
client_files=(release/deploy/provider_{client,wire,video,methods,fields,faults}.py)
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
    install -m 644 "${client_files[@]}" release/deploy/provider_{service,runtime,native,native_check,bailian}.py "$jail/"
    install -m 644 release/{deploy/provider_audit,monitor/provider_evidence,utils/api_audit}.py "$jail/"
    if [[ $key == llm || $key == wan ]]; then install -m 644 release/deploy/provider_bailian.py "$jail/"; fi
    if [[ $key == llm || $key == banana ]]; then install -m 644 release/deploy/provider_extra.py "$jail/"; fi
    if [[ $key == llm ]]; then install -m 644 release/deploy/provider_drama.py "$jail/"; fi
    paths=/core:/opt/am-lab-deps:/opt/am-triton
    if [[ $stage == check ]]; then
        credential=$root/mock.json


        install -m 644 "$root/sample.mp4" "$jail/sample.mp4"
        paths=/:$paths
        network=$'PrivateNetwork=yes\nIPAddressDeny=any\nRestrictAddressFamilies=AF_UNIX\nEnvironment=AM114_ACCEPTANCE=1'
    else
        credential=/etc/am114-provider/configs/$plugin/config.local.json
        case $key in
            mps) credential=${credential%/*}/config.tencent.local.json ;;
            mediakit) credential=${credential%/*}/config.mediakit.local.json ;;
            minih) credential=${credential%/*}/local.json ;;
            horse) credential=${credential%/*}/config.114.json ;;
            prep) credential=/etc/am114-provider/configs/ComfyUI-Video-Preprocess/config.json ;;
        esac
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
BindReadOnlyPaths=/etc/fonts /usr/share/fonts /usr/share/fontconfig /usr/lib /usr/lib64 /etc/ld.so.cache /etc/mime.types $canvas/core:/core $canvas/runtime:/runtime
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
    sed -e '/^ExecStart=/,$d' "$units/$unit.service" >"$units/$unit-ready.service"
    cat >>"$units/$unit-ready.service" <<EOF
PrivateNetwork=yes
IPAddressDeny=any
Type=oneshot
ExecStart=/runtime/bin/python -B -s /provider_native_check.py $key
EOF
done
systemctl daemon-reload
for key; do
    unit=$ns-$key
    echo "checking $unit"
    if ! systemctl start "$unit-ready.service"; then
        if [[ $stage == check ]]; then journalctl --no-pager -o cat -u "$unit-ready.service" -n 12; fi
        exit 1
    fi
done
for key; do
    unit=$ns-$key
    if [[ $stage == live ]]; then
        systemctl enable --now "am114-audit@$key.socket" "$unit.socket"
    else
        systemctl start "$unit.socket"
        systemctl restart "$unit.service"
    fi
done
