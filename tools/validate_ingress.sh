#!/usr/bin/env bash
# Disposable user and network namespaces. The child has only loopback.
set -euo pipefail
cd -- "$(dirname -- "$0")/.."
if [[ $(id -u) == 0 ]]; then
  echo 'Run as an unprivileged user.' >&2
  exit 1
fi
for tool in ip unshare setpriv "${AM_NGINX:-nginx}" "${PYTHON:-python3}"; do
  command -v "$tool" >/dev/null || { echo "Missing $tool" >&2; exit 1; }
done
# pytest retention cleanup must never touch another run's live certificates or databases.
lab_tmp=$(mktemp -d /tmp/am-ingress.XXXXXXXXXX)
trap 'rm -rf -- "$lab_tmp"' EXIT
export TMPDIR="$lab_tmp"
unshare --user --map-current-user --net --keep-caps -- bash -eu -c '
  ip link set lo up
  unset AM_INGRESS AM_CREDENTIALS_DIRECTORY NGINX
  export PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
  exec setpriv --no-new-privs --inh-caps=-all --ambient-caps=-all --bounding-set=-all \
    "${PYTHON:-python3}" -m pytest -p pytest_asyncio.plugin --rootdir=tests --confcutdir=tests -q -p no:cacheprovider \
    -o tmp_path_retention_policy=none -o asyncio_default_fixture_loop_scope=function --tb=short tests/ingress_220_linux.py \
    tests/test_ingress_220.py tests/test_https_gateway.py tests/test_monitor_deploy.py "$@"
' am-lab "$@"
