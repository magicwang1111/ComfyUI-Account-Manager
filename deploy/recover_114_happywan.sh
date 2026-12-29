#!/bin/bash
# Run as root in the 114 release workspace: JOB_UUID NODE_ID [--download].
# No task submission or browser endpoint. Downloads stay private to the WAN service.
set -euo pipefail
umask 077
[[ $EUID == 0 && $(pwd -P) =~ ^/home/ubuntu/work/am-acceptance\.[[:alnum:]]+$ ]]
[[ $# == 2 || ( $# == 3 && $3 == --download ) ]]
job=$1; node=$2; action=status
[[ $job =~ ^[a-f0-9-]{36}$ && $node =~ ^[0-9]{1,8}(:[0-9]{1,8}){0,5}$ ]]
if [[ $# == 3 ]]; then action=download; fi
exec 9>/run/am114-wan-recovery.lock
flock -n 9
slot=$(runuser -u am114mon -- python3 -I - "$job" "$node" <<'PY'
import re, sqlite3, sys
job,node=sys.argv[1:]
with sqlite3.connect('file:/var/lib/am114-monitor/monitor.sqlite3?mode=ro',uri=True) as db:
    row=db.execute("""SELECT diagnostic_source FROM jobs WHERE sequence=0 AND prompt_id=?
        AND status IN ('failed','worker_lost') AND ingress_port=443 AND request_source='web'
        AND (node_id IS NULL OR (node_id=? AND node_type='HappyWan Preview Reference To Video'))""",(job,node)).fetchone()
if not row or not re.fullmatch(r'canvas\.[1-8]\.status',row[0]):
    sys.exit('No matching failed employee canvas job')
print(row[0].split('.')[1])
PY
)
[[ $slot =~ ^[1-8]$ ]]
worker=$(id -u "amcanvas$slot")
base=/etc/systemd/system/am114-providers-wan.service
jail=/opt/am114-providers/root-wan
name=am114-wan-recovery.service
unit=/run/systemd/system/$name
[[ ! -L $jail && $(stat -c %u:%a "$jail") == 0:755 && ! -L $base && -f $base ]]
grep -Fxq "RootDirectory=$jail" "$base"
grep -Fxq 'User=am114-p-wan' "$base"
[[ ! -L $unit && ! -e $unit ]]
if systemctl is-active --quiet "$name"; then exit 3; fi
install -m644 release/deploy/recover_114_happywan.py "$jail/"
trap 'unlink "$unit"; systemctl daemon-reload' EXIT
sed '/^ExecStart=/,$d' "$base" >"$unit"
cat >>"$unit" <<EOF
Type=oneshot
BindReadOnlyPaths=/var/lib/am114-providers-wan
StateDirectory=am114-recovered-wan
StateDirectoryMode=0700
TimeoutStartSec=300
ExecStart=/runtime/bin/python -B -s /recover_114_happywan.py $worker $job $node $action
EOF
chmod 644 "$unit"
systemctl daemon-reload
cursor=$(journalctl --no-pager -n 0 --show-cursor | sed -n 's/^-- cursor: //p')
[[ -n $cursor ]]
rc=0; systemctl start "$name" || rc=$?
journalctl -q --no-pager -o cat --after-cursor="$cursor" -u "$name" | grep -E '^(wan_status|recovered_bytes|recovery_stopped) ' || true
if [[ $rc == 0 && $action == download ]]; then
    result=/var/lib/am114-recovered-wan/$worker.$job.${node//:/.}.mp4
    [[ ! -L $result && -s $result ]]
    echo "Private staging only: $result"
fi
exit "$rc"
