#!/bin/bash
# Build only on the managed Mac release workstation. No installation or activation.
set -euo pipefail
[[ $(uname -s) == Darwin && $# -eq 4 ]] || { echo '用法：bash build.sh 新输出目录 签名身份 授权配置.plist 嵌入描述文件' >&2; exit 2; }
src=$(cd "$(dirname "$0")" && pwd)
app="$1/Comfy AM.app"
[[ ! -e "$app" && -n "$2" && "$2" != '-' && -s "$3" && -s "$4" ]] || exit 2
plutil -lint "$src/Info.plist" "$3"
mkdir -p "$app/Contents/MacOS"
cp "$src/Info.plist" "$app/Contents/Info.plist"
cp "$4" "$app/Contents/embedded.provisionprofile"
for arch in arm64 x86_64; do
    xcrun swiftc -swift-version 5 -parse-as-library -O -target "$arch-apple-macos13.0" \
        "$src/ComfyAM.swift" -o "$1/ComfyAM-$arch"
done
xcrun lipo -create "$1/ComfyAM-arm64" "$1/ComfyAM-x86_64" -output "$app/Contents/MacOS/ComfyAM"
codesign --options runtime --sign "$2" --entitlements "$3" "$app"
codesign --verify --strict --verbose=2 "$app"
