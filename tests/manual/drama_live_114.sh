#!/bin/bash
# Manual, billable test. From the release workspace run paid-llm, then paid-wan.
# recover-wan uses only the existing receipt. Never remove or reset sent markers.
set -euo pipefail
umask 077
[[ $EUID == 0 && $# == 1 && $(pwd -P) =~ ^/home/ubuntu/work/am-acceptance\.[[:alnum:]]+$ ]]
case $1 in
    paid-llm) key=llm ;;
    paid-wan|recover-wan) key=wan ;;
    *) exit 2 ;;
esac
name=am114-trial-$key
state=/var/lib/$name
user=am114-p-$key
jail=/opt/am114-providers/root-$key
unit=/etc/systemd/system/am114-providers-$key.service
[[ ! -L $jail && $(stat -c %u:%a "$jail") == 0:755 && ! -L $unit && -f $unit ]]
grep -Fxq "RootDirectory=$jail" "$unit"
grep -Fxq "User=$user" "$unit"
exec 9>/run/am114-trial.lock
flock -n 9
if systemctl is-active --quiet "$name.service"; then exit 3; fi
if [[ -e $state ]]; then
    [[ ! -L $state && $(stat -c %U:%a "$state") == "$user:700" ]]
else
    [[ $1 != recover-wan ]]
    install -d -m700 -o "$user" -g "$user" "$state"
fi
case $1 in
    paid-llm) [[ ! -e $state/omni.started && ! -e $state/max.started ]] ;;
    paid-wan)
        [[ ! -e $state/wan.started && ! -e $state/accepted.id ]]
        # Neither provider can read the other provider's credential. Only pass
        # the delivery between them, as unprivileged UIDs on both pipe ends.
        runuser -u am114-p-llm -- cat /var/lib/am114-trial-llm/delivery.txt |
            runuser -u "$user" -- python3 -c '
from pathlib import Path
import sys
v=sys.stdin.read(2001)
if not 0<len(v)<=2000 or any(x in v for x in ("sk-","https:","LTAI","Bearer ")):
    raise SystemExit(1)
p=Path("/var/lib/am114-trial-wan/delivery.txt")
if p.exists():
    if p.is_symlink() or p.read_text("utf8")!=v: raise SystemExit(1)
else:
    with p.open("x",encoding="utf8") as dest: dest.write(v)'
        ;;
    recover-wan) [[ -f $state/accepted.id && ! -e $state/preview.mp4 ]] ;;
esac
install -m644 release/tests/manual/drama_live_114.py "$jail/"
sed '/^ExecStart=/,$d' "$unit" >"/run/systemd/system/$name.service"
cat >>"/run/systemd/system/$name.service" <<EOF
Type=oneshot
StateDirectory=$name
StateDirectoryMode=0700
TimeoutStartSec=4100
ExecStart=/runtime/bin/python -B -s /drama_live_114.py $1
EOF
systemctl daemon-reload
systemctl start "$name.service"
if [[ $key == llm ]]; then test -s "$state/delivery.txt"; else test -s "$state/preview.mp4"; fi
