"""Persistent routing for shared employee canvases. No user-controlled paths."""
from contextlib import closing
from pathlib import Path
import re
import secrets
import sqlite3

SLOTS = Path('/var/lib/am114-slots/assignments.sqlite3')
POOL = tuple(range(1, 9))
SCHEMA = '''CREATE TABLE IF NOT EXISTS workspaces(
    uid TEXT NOT NULL PRIMARY KEY,
    slot INTEGER NOT NULL CHECK(slot BETWEEN 1 AND 8),
    token TEXT NOT NULL UNIQUE CHECK(length(token)=32 AND token NOT GLOB '*[^0-9a-f]*')
)'''


def valid_uid(uid):
    return isinstance(uid, str) and bool(uid.strip()) and len(uid) <= 256 and '\0' not in uid


def validate(slot, token):
    if (type(slot) is not int or slot not in POOL or not isinstance(token, str)
            or not re.fullmatch('[0-9a-f]{32}', token)):
        raise sqlite3.DatabaseError('Invalid workspace assignment')


def legacy(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='assigned'").fetchone():
        return {}
    rows = db.execute('SELECT uid,slot FROM assigned ORDER BY slot').fetchall()
    if len(rows) != len(dict(rows)) or any(not valid_uid(uid) or type(s) is not int or s not in POOL
                                           for uid, s in rows):
        raise sqlite3.DatabaseError('Invalid legacy assignments')
    return dict(rows)


def allocate(db, uid, slots, old):
    """Caller holds BEGIN IMMEDIATE, including during offline migration."""
    row = db.execute('SELECT slot,token FROM workspaces WHERE uid=?', (uid,)).fetchone()
    if row:
        validate(*row)
        if row[0] not in slots or row[0] != old.get(uid, row[0]):
            raise sqlite3.DatabaseError('Workspace shard unavailable')
        return row
    slot = old.get(uid)
    if slot is None:
        counts = dict(db.execute('SELECT slot,count(*) FROM workspaces GROUP BY slot'))
        # Count returning pilot accounts even before their first new login.
        for owner, shard in old.items():
            if not db.execute('SELECT 1 FROM workspaces WHERE uid=?', (owner,)).fetchone():
                counts[shard] = counts.get(shard, 0) + 1
        slot = min(slots, key=lambda s: counts.get(s, 0))
    if slot not in slots:
        raise sqlite3.DatabaseError('Legacy shard unavailable')
    token = secrets.token_hex(16)
    db.execute('INSERT INTO workspaces(uid,slot,token) VALUES(?,?,?)', (uid, slot, token))
    return slot, token


def account(uid, path=SLOTS, slots=POOL):
    if (not valid_uid(uid) or not slots or any(type(s) is not int or s not in POOL for s in slots)
            or len(slots) != len(set(slots))):
        raise ValueError('Invalid workspace request')
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.execute(SCHEMA)
        return allocate(db, uid, slots, legacy(db))
