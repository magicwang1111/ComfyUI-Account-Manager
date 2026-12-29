#!/bin/bash
# Connect only the acceptance monitor to the new, synthetic job databases.
set -euo pipefail
lab=$(pwd -P)
[[ $lab =~ ^/home/ubuntu/work/am-acceptance\.[[:alnum:]]+$ && $(id -un) == ubuntu ]]
unit=am114-acceptance-monitor
py=/home/ubuntu/work/miniconda/envs/comfyui/bin/python
jobs=$lab/worker/jobs
for port in {8180..8187}; do
    curl -fsS --max-time 3 "http://127.0.0.1:$port/am/ready" | grep -Eq '"ready": *true'
done
# Pin SQLite sidecars until the monitor has acquired its own read-only handles.
sudo -n systemd-run --collect --unit=am114-wal-warmup --uid=comfy114 --gid=comfy114 \
    -p NoNewPrivileges=yes -p PrivateNetwork=yes -p ProtectSystem=strict \
    -p "BindPaths=$jobs:/var/lib/am-jobs" /usr/bin/python3 -I -c '
import sqlite3,time
handles=[sqlite3.connect("file:/var/lib/am-jobs/"+name+".sqlite3?mode=rw",uri=True) for name in ("scheduler","history")]
for db in handles:
    assert db.execute("pragma quick_check").fetchone()==("ok",)
time.sleep(75)'
sleep 2
for f in "$jobs"/{scheduler,history}.sqlite3{,-shm,-wal}; do
    [[ -f $f && ! -L $f && $(stat -c %U "$f") == comfy114 ]]
    sudo -n setfacl -m u:ubuntu:r-- "$f"
done
python3 - <<'PY'
import sqlite3
for name in ('scheduler','history'):
    db=sqlite3.connect('file:worker/jobs/'+name+'.sqlite3?mode=ro',uri=True)
    assert db.execute('pragma quick_check').fetchone()==('ok',)
    if name=='scheduler':
        assert db.execute('select count(*) from scheduler_workers where last_heartbeat>unixepoch()-20 and quarantine_reason is null').fetchone()==(8,)
PY
start_monitor() {
    sudo -n systemd-run --unit="$unit" --uid=ubuntu --gid=ubuntu --working-directory="$lab/release" \
        --setenv="AM_CREDENTIALS_DIRECTORY=$lab/keys" -p NoNewPrivileges=true -p PrivateTmp=true \
        -p PrivateDevices=true -p ProtectSystem=strict -p ProtectKernelTunables=true -p ProtectControlGroups=true \
        -p UMask=0077 -p "ReadWritePaths=$lab/state" -p IPAddressDeny=any -p IPAddressAllow=localhost \
        -p 'InaccessiblePaths=/home/ubuntu/work/quarantine-220 /home/ubuntu/OSS /home/ubuntu/.migration114 /home/ubuntu/.ssh' \
        "$py" -B -s -m monitor --host 127.0.0.1 --port 8191 --users "$lab/state/users_db.json" \
        --scheduler "$1/scheduler.sqlite3" --history "$1/history.sqlite3" --database "$lab/state/$2.sqlite3" \
        --tls-cert "$lab/keys/test.crt" --tls-key "$lab/keys/test.key"
    curl -fsS --retry 6 --retry-connrefused --retry-delay 1 --max-time 5 --cacert keys/test-ca.crt https://127.0.0.1:8191/login -o /dev/null
}
sudo -n systemctl stop "$unit"
if ! start_monitor "$jobs" worker-monitor; then
    sudo -n systemctl stop "$unit" || true
    start_monitor "$lab/state" monitor
    exit 1
fi
