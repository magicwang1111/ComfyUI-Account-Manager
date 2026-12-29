"""Local operator console. No network listener or noninteractive secret output."""

import argparse
import os
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from monitor.security import Store
from monitor.auth import read_accounts


def initialize_isolated(store):
    """Bootstrap an empty authentication database, never migrate an active one."""
    import json

    if 'AM_CREDENTIALS_DIRECTORY' not in os.environ:
        raise ValueError('Mounted credentials required')
    store.provision()
    policy = dict(strict_access=True, mode='enforce', self_enroll=False, mfa='all',
                  reject_legacy=True, devices=True, programmatic_api_enabled=False)
    with store.db(True) as db:
        row = db.execute("SELECT body FROM policy WHERE uid=''").fetchone()
        if row and json.loads(row[0]) == policy:
            return
        for table in ('policy', 'sessions', 'factors', 'devices', 'invites', 'challenges', 'api_keys', 'events'):
            if db.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone():
                raise ValueError('Requires an empty security database')
        db.execute("INSERT INTO policy VALUES('',?,1)", (json.dumps(policy),))
        store.log(db, dict(ip='local', peer='console', port=0), 'isolated_init')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("init", "init-isolated", "invite", "reset", "approve"))
    parser.add_argument("username", nargs="?")
    parser.add_argument("--users", type=Path, default=Path("users_db.json"))
    args = parser.parse_args()
    if args.action != "init-isolated" and os.name == "posix" and os.geteuid() != 0:
        raise SystemExit("Local root console required")
    store = Store(args.users)
    if args.action == 'init-isolated':
        initialize_isolated(store)
        print('Isolated authentication policy ready')
        return
    store.provision()
    if args.action == "init":
        print("MFA storage ready")  # noqa: T201
        return
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SystemExit("Interactive terminal required")
    ids = [
        uid
        for uid, r in read_accounts(args.users).items()
        if r["username"] == args.username and r.get("admin")
    ]
    if len(ids) != 1:
        raise SystemExit("Expected a unique administrator account")
    uid = ids[0]
    if input("Confirm verified administrator name: ") != args.username:
        raise SystemExit("Cancelled")
    with store.db(True) as db:
        if args.action == "approve":
            device = input("Verified pending browser ID: ").strip()
            if not db.execute("SELECT 1 FROM devices WHERE uid=? AND id=?", (uid, device)).fetchone():
                raise SystemExit("Unknown device")
            store.decide(db, "console", device, "approve")
            store.log(db, dict(ip="local", peer="console", port=0), "console_approve", uid, device)
            return
        code = store.invite(db, uid, args.action == "reset")
        store.log(
            db, dict(ip="local", peer="console", port=0), "console_" + args.action, uid
        )
    print("One-use enrollment code, valid for 15 minutes:", code)  # noqa: T201


if __name__ == "__main__":
    main()
