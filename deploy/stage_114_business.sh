#!/bin/bash
# Run as the unprivileged release owner. Only git-archived plugin trees are staged.
set -euo pipefail
umask 077
lab=$(pwd -P)
[[ $EUID != 0 && $lab =~ ^/home/ubuntu/work/am-acceptance\.[[:alnum:]]+$ ]]
base=/opt/am114-business
stage=$(mktemp -d "$lab/business.XXXXXXXX")
mkdir "$stage/plugins" "$stage/bin"
for name in ComfyUI-{GPT-image,LLM,Local-CPU-Compat,MagicWrapper,MediaInput,MiniMax-H3-API,Nanobanana,Qwen-Image-Api,Seedance,Seedream,Subtitle,Super-Resolution,TTS,Video-Preprocess,VideoHelperSuite,Wan3.0-API} Comfyui-Kling-Wrapper comfyui-kjnodes was-node-suite-comfyui; do
    [[ -d nodes/$name && ! -L nodes/$name ]]
    [[ -z $(find "nodes/$name" \( -type l -o -iname '*local.json' -o -iname '*.key' -o -iname '*.pem' -o -iname '*.sqlite*' -o -name .env -o -name users_db.json \) -print -quit) ]]
    tar -C nodes --exclude=tests --exclude=.git --exclude=__pycache__ --exclude='*.pyc' -cf - "$name" |
        tar -C "$stage/plugins" -xf -
done
wheel="$stage/tools.whl"
if [[ -n ${1:-} ]]; then
    cp "$1" "$wheel"
else
    curl --fail --silent --show-error --max-time 150 --connect-timeout 10 'https://files.pythonhosted.org/packages/59/e0/bc323ac2de7630f6d5dd5f0a2e737fd267a6b02eb904faddc9003b9bb3a7/ffmpeg_binaries-1.1.0-py3-none-manylinux1_x86_64.whl' -o "$wheel"
fi
echo "b8a6d67f5895a8a105e25746db3bb3a4d6b76629cde22814f9866fd9af76a399  $wheel" | sha256sum -c -
python3 - "$stage" <<'PY'
import sys, zipfile, pathlib
base=pathlib.Path(sys.argv[1])
with zipfile.ZipFile(base/'tools.whl') as archive:
    for file in ('ffprobe','ffmpeg','GPLv3.txt','readme.txt'):
        (base/'bin'/file).write_bytes(archive.read('ffmpeg/binaries/'+file))
PY
chmod 755 "$stage/bin/ffmpeg" "$stage/bin/ffprobe"
sudo -n test ! -e "$base"
sudo -n install -d -m 755 "$base"
sudo -n cp -R "$stage/plugins" "$stage/bin" "$base/"
sudo -n chmod -R a+rX,go-w "$base/plugins" "$base/bin"
sudo -n touch "$base/ready"
