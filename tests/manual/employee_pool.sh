#!/bin/sh
# Optional third parameter is a trusted, reviewed stable commit for the executor matrix.
set -eu
[ "$#" -ge 2 ] && [ "$#" -le 3 ] && [ -x "$1" ] && [ -f "$2/execution.py" ] || exit 2
command -v ffmpeg >/dev/null
command -v ffprobe >/dev/null
cd "$(dirname "$0")/../.."
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
if [ "$#" -eq 3 ]; then
    stable=$(git rev-parse --verify --end-of-options "$3^{commit}")
    git archive --format=tar -o "$work/base.tar" "$stable" deploy monitor utils/scheduler_store.py
    tar -C "$work" -xf "$work/base.tar"
    echo "stable=$stable"
    if [ ! -f "$work/monitor/employee_http.py" ]; then
        unshare -Urn sh -ec 'ip link set lo up; exec env -i PATH="$PATH" HOME="$2" LANG=C.UTF-8 "$1" -I -B tests/manual/employee_upgrade.py "$2"' am-upgrade "$1" "$work"
    fi
fi
run_trial() {
    unshare -Urn sh -ec '
        ip link set lo up
        temp=$(mktemp -d)
        trap '\''rm -rf -- "$temp"'\'' EXIT
        py=$1
        shift
        env -i PATH="$PATH" HOME="$temp" TMPDIR="$temp" LANG=C.UTF-8 OMP_NUM_THREADS=1 "$py" -B tests/manual/employee_pool.py "$@"
    ' am-trial "$@"
}
run_trial "$1" "$2" "$work"
run_trial "$1" "$2" "$work" --protected
if [ "$#" -eq 3 ]; then
    run_trial "$1" "$2" "$work" 8182
    run_trial "$1" "$2" "$work" 8180
    run_trial "$1" "$2" "$work" 8182 8180
    unshare -Urn sh -ec 'ip link set lo up; exec env -i PATH="$PATH" HOME="$3" TMPDIR="$3" LANG=C.UTF-8 OMP_NUM_THREADS=1 "$1" -B tests/manual/employee_handover.py "$2" "$3"' am-shared "$1" "$2" "$work"
fi
