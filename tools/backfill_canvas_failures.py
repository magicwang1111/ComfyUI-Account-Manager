"""Restore only unambiguous node labels from prefiltered provider metadata.

From the monitor installation run as its service account:
  python3 -B -s -m tools.backfill_canvas_failures --job UUID [--job UUID ...] [--apply]
Feed only chronological journalctl -o cat invoke/delivered/unconfirmed records
for the selected jobs. Do not send application logs or exception text.
"""
import argparse
from contextlib import closing
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import tempfile
import uuid

from monitor.canvas_tracking import CANVAS_NODES, FAILURES, failure_fields

DATABASE = Path('/var/lib/am114-monitor/monitor.sqlite3')
LEGACY = '画布执行失败，未采集执行内容或报错原文。'
ELIGIBLE = """prompt_id=? AND sequence=0 AND status='failed' AND reason_code='unknown'
    AND coalesce(node_id,'')='' AND coalesce(node_type,'')='' AND summary=?
    AND diagnostic_source GLOB 'canvas.[1-8].status'
    AND coalesce(error_code,'')='' AND coalesce(error_message,'')=''
    AND coalesce(exception_type,'')='' AND coalesce(provider,'')=''"""


def job_id(text):
    try:
        if str(uuid.UUID(text, version=4)) == text:
            return text
    except ValueError:
        pass
    raise argparse.ArgumentTypeError('Expected canonical canvas UUIDv4')


def evidence(jobs, stream):
    # One invocation per (prompt, node) is enforced by the provider service.
    # Consume the entire selection before deciding, including late contradictions.
    states = {job_id(job): {} for job in jobs}
    while True:
        raw = stream.readline(513)
        if not raw:
            break
        if len(raw) > 512:
            raise ValueError('Oversized metadata record')
        line = raw.decode('ascii').removesuffix('\n').removesuffix('\r')
        tokens = line.split(None, 2)
        if len(tokens) < 2 or tokens[1] not in states:
            continue
        fields = line.split(' ', 3)
        if fields[:2] != tokens[:2]:
            states[tokens[1]] = None
            continue
        event, job = fields[:2]
        nodes = states[job]
        if nodes is None:
            continue
        if len(fields) < 3 or not re.fullmatch(r'[0-9]{1,8}(?::[0-9]{1,8}){0,5}', fields[2]):
            states[job] = None
            continue
        node = fields[2]
        if (event == 'invoke' and node not in nodes and len(nodes) < 512
                and len(fields) == 4 and fields[3] in CANVAS_NODES):
            nodes[node] = (fields[3], 'pending')
        elif (node in nodes and nodes[node][1] == 'pending' and (
                (event == 'delivered' and len(fields) == 3) or
                (event == 'unconfirmed' and (len(fields) == 3 or fields[3] in FAILURES)))):
            nodes[node] = (nodes[node][0], event)
        else:
            states[job] = None
    result = {}
    for job, nodes in states.items():
        if not nodes or any(event == 'pending' for _, event in nodes.values()):
            continue
        failed = [(node, name) for node, (name, event) in nodes.items() if event == 'unconfirmed']
        if len(failed) == 1:
            node, name = failed[0]
            fields = failure_fields(dict(node_id=node, node_type=name))
            if fields['node_id'] == node and fields['node_type'] == name:
                result[job] = (node, name, f'节点 {node} {name} · 未确认返回结果', fields['suggestion'])
    return result


def backup(db, path):
    fd, target = tempfile.mkstemp(dir=path.parent, prefix=path.name + '.before-failures-', suffix='.bak')
    os.close(fd)
    with closing(sqlite3.connect(target)) as out:
        db.backup(out, pages=512)
        out.execute('PRAGMA journal_mode=DELETE')
        if out.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            raise sqlite3.DatabaseError('Backup verification failed')
    info = os.lstat(target)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
            (os.name == 'posix' and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600))):
        raise OSError('Unsafe backup')
    return Path(target)


def backfill(path, jobs, stream, apply=False):
    rows = evidence(jobs, stream)
    path = Path(path).absolute()
    if path.is_symlink() or not path.is_file():
        raise ValueError('Existing monitor index required')
    uri = path.as_uri()
    with closing(sqlite3.connect(uri + '?mode=ro', uri=True)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        selected = [job for job in rows if db.execute('SELECT 1 FROM jobs WHERE ' + ELIGIBLE,
                                                     (job, LEGACY)).fetchone()]
        if not apply or not selected:
            return len(selected), 0, None
        saved = backup(db, path)
    # Avoid holding a write lock during the online backup. Recheck all guards
    # inside the update so concurrent improvements are never overwritten.
    changed = 0
    with closing(sqlite3.connect(uri + '?mode=rw', uri=True)) as db, db:
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('BEGIN IMMEDIATE')
        for job in selected:
            result = db.execute('UPDATE jobs SET node_id=?,node_type=?,summary=?,suggestion=? WHERE ' + ELIGIBLE,
                                (*rows[job], job, LEGACY))
            changed += result.rowcount
    return len(selected), changed, saved


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--job', action='append', required=True, type=job_id)
    parser.add_argument('--database', type=Path, default=DATABASE)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    jobs = set(args.job)
    try:
        eligible, changed, saved = backfill(args.database, jobs, sys.stdin.buffer, args.apply)
    except (OSError, sqlite3.Error, ValueError):
        sys.exit('Backfill stopped. Check input format, database access and backup integrity.')
    print('mode=' + ('apply' if args.apply else 'dry-run'), f'selected={len(jobs)} eligible={eligible} changed={changed}')
    if saved:
        print('backup=' + saved.name)


if __name__ == '__main__':
    main()
