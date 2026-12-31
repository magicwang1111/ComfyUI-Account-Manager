#!/bin/sh
# Run the separately classified Linux regressions from a committed tree under a temporary ComfyUI root.
set -eu
[ "$#" -eq 3 ] && [ -x "$1" ] && [ -f "$2/folder_paths.py" ] || exit 2
command -v ffmpeg >/dev/null
command -v ffprobe >/dev/null
rev=$(git rev-parse --verify --end-of-options "$3^{commit}")
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
mkdir -p "$work/custom_nodes/account"
cp "$2/folder_paths.py" "$work/"
git archive --format=tar -o "$work/commit.tar" "$rev"
cd "$work/custom_nodes/account"
tar xf "$work/commit.tar"
unshare --map-current-user --keep-caps -Un sh -ec 'ip link set lo up; exec env -i PATH="$PATH" LANG=C.UTF-8 HOME="$PWD" "$@"' am "$1" -B -m pytest --rootdir=tests --confcutdir=tests --disable-warnings -q -rs --tb=short \
  tests/test_employee_api.py tests/test_employee_client.py tests/test_api_keys.py tests/test_api_applications.py \
  tests/test_device_registration.py tests/test_pool_*.py tests/test_canvas_*.py tests/test_security.py tests/test_security_http.py \
  tests/test_staff_review.py tests/test_provider_receipts.py tests/test_provider_video.py tests/test_provider_delivery.py \
  tests/test_dynamic_concurrency.py tests/test_web_grants.py
