#!/bin/bash
# From the 114 release staging directory after reviewing the sanitized export.
# No worker restarts. Monitor code updates and reload are coordinated separately.
set -euo pipefail
umask 077
lab=$(pwd -P)
[[ $lab =~ ^/home/ubuntu/work/am-acceptance\.[[:alnum:]]+$ && $EUID == 0 ]]
[[ ${1:-} =~ ^export-[[:alnum:]]+$ ]]
archive=/home/ubuntu/work/history-staging-114/$1
app=/opt/am114-monitor
data=/var/lib/am114-monitor
backups=/var/backups/am114-history
[[ -d $archive && ! -L $archive && -d $archive/legacy-uploads && ! -L $archive/legacy-uploads ]]
[[ -f $archive/jobs.sqlite3 && ! -L $archive/jobs.sqlite3 && -f $data/monitor.sqlite3 ]]
[[ ! -e $archive/jobs.sqlite3-wal && ! -e $archive/jobs.sqlite3-journal ]]
install -d -m 710 -o root -g am114mon "$backups"
run=$(mktemp -d "$backups/run-XXXXXXXX")
chgrp am114mon "$run"
chmod 710 "$run"
install -m 440 -o root -g am114mon "$archive/jobs.sqlite3" "$run/jobs.sqlite3"
install -d -m 700 -o am114mon -g am114mon "$run/backup"
install -d -m 750 -o root -g am114mon "$run/legacy-uploads"
for file in "$archive"/legacy-uploads/uploads-*.sqlite3; do
    [[ -f $file && ! -L $file && ${file##*/} =~ ^uploads-[0-9]{1,5}\.sqlite3$ ]]
    install -m 440 -o root -g am114mon "$file" "$run/legacy-uploads/"
done
install -m 640 -o root -g am114mon release/monitor/history_archive.py "$app/monitor/"
cd "$app"
runuser -u am114mon -- env -i PATH=/usr/bin:/bin LANG=C.UTF-8 /usr/bin/python3 -s -B -m monitor.history_archive \
    "$run" --apply "$data/monitor.sqlite3" "$run/backup/monitor.sqlite3"
chown root:root "$run/backup"
runuser -u am114mon -- bash -euc '
    if [[ -d $2/legacy-uploads ]]; then
        diff -qr "$1/legacy-uploads" "$2/legacy-uploads"
    else
        staging=$(mktemp -d "$2/.archive-XXXXXXXX")
        install -m 400 "$1"/legacy-uploads/uploads-*.sqlite3 "$staging/"
        mv -T "$staging" "$2/legacy-uploads"
    fi
' -- "$run" "$data"
echo "Monitor backup: $run/backup/monitor.sqlite3"
