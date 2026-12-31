#!/bin/bash
# Release build only. Does not install, change user profiles or upload anything.
set -euo pipefail
[[ $(uname -s) == Darwin ]] || exit 2
src=$(cd "$(dirname "$0")" && pwd)
client=$(dirname "$src")
if [[ $# == 2 && $1 == archive ]]; then
    out=$(cd "$2" && pwd)
    app="$out/Comfy AM.app"
    zip="$out/comfy-am-mac.zip"
    [[ ! -e "$zip" && -x "$app/Contents/MacOS/comfy-am" ]] || exit 2
    codesign --verify --strict --deep --verbose=2 "$app"
    xcrun stapler validate "$app"
    spctl --assess --type execute --verbose=2 "$app"
    ditto -c -k --keepParent "$app" "$zip"
    unzip -tq "$zip"
    shasum -a 256 "$zip"
    exit 0
fi
[[ $# == 4 && ! -e "$1" && -n "$2" && "$2" != '-' && -s "$3" && -s "$4" ]] || {
    echo '用法：bash build.sh 新输出目录 签名身份 授权配置.plist 嵌入描述文件' >&2; exit 2;
}
[[ -s "$client/REVISION" && -s "$client/employee-preview.json" ]] || { echo '请从已核验的客户端发布源码包构建' >&2; exit 2; }
plutil -lint "$src/Info.plist" "$3"
mkdir -p "$1"
out=$(cd "$1" && pwd)
app="$out/Comfy AM.app"
bin="$app/Contents/MacOS"
res="$app/Contents/Resources"
mkdir -p "$bin" "$res/skills/comfy-am" "$res/comfy_am"
cp "$src/Info.plist" "$app/Contents/Info.plist"
cp "$4" "$app/Contents/embedded.provisionprofile"
cp "$client/REVISION" "$client/employee-preview.json" "$res/"
cp "$client/skills/comfy-am/SKILL.md" "$res/skills/comfy-am/"
cp "$client/comfy_am/"*.py "$res/comfy_am/"
# Only the native agent receives the Keychain entitlement. Embed the existing CLI and runtime.
printf '%s\n' 'from comfy_am.cli import main' 'raise SystemExit(main())' > "$out/entry.py"
python3 -I -m PyInstaller --onefile --name comfy-am --target-arch universal2 --codesign-identity "$2" \
    --paths "$client" --distpath "$bin" --specpath "$out" --workpath "$out/work" "$out/entry.py"
for arch in arm64 x86_64; do
    xcrun swiftc -swift-version 5 -parse-as-library -O -target "$arch-apple-macos13.0" \
        "$src/ComfyAM.swift" -o "$out/ComfyAM-$arch"
done
xcrun lipo -create "$out/ComfyAM-arm64" "$out/ComfyAM-x86_64" -output "$bin/ComfyAM"
xcrun lipo "$bin/comfy-am" -verify_arch arm64 x86_64
codesign --timestamp --options runtime --sign "$2" --entitlements "$3" "$app"
codesign --verify --deep --strict --verbose=2 "$app"
"$bin/comfy-am" --version
