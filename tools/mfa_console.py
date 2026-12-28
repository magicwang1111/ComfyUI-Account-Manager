"""Local operator console. No network listener or noninteractive secret output."""

import argparse
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from monitor.security import Store
from monitor.auth import read_accounts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("init", "invite", "reset"))
    parser.add_argument("username", nargs="?")
    parser.add_argument("--users", type=Path, default=Path("users_db.json"))
    args = parser.parse_args()
    if os.name == "posix" and os.geteuid() != 0:
        raise SystemExit("Local root console required")
    store = Store(args.users)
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
        code = store.invite(db, uid, args.action == "reset")
        store.log(
            db, dict(ip="local", peer="console", port=0), "console_" + args.action, uid
        )
    print("One-use enrollment code, valid for 15 minutes:", code)  # noqa: T201


if __name__ == "__main__":
    main()
