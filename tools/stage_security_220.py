"""Stage a verified security release while 220 is offline. Never start a service or open scheduler data."""

import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

ROOT = Path("/mnt/ComfyUI/custom_nodes/ComfyUI-Account-Manager")
MONITOR = Path("/mnt/Comfyui-admin/monitor")
UNIT = Path("/etc/systemd/system/comfy-monitor.service")
PYTHON = MONITOR / "venv/bin/python"


def output(*args):
    return subprocess.check_output(args, text=True, cwd=ROOT, timeout=30).strip()


def inactive():
    if (
        output("systemctl", "show", "comfy-monitor", "-p", "ActiveState", "--value")
        != "inactive"
    ):
        raise RuntimeError("Requires an offline monitor")
    if re.search(r":(?:818[0-7]|8191)\s", output("ss", "-lnt")):
        raise RuntimeError("Requires offline ComfyUI and monitor ports")


def activate(unit):
    with tempfile.NamedTemporaryFile(dir=UNIT.parent, delete=False) as f:
        f.write(unit)
        f.flush()
        os.fsync(f.fileno())
    shutil.copymode(UNIT, f.name)
    os.replace(f.name, UNIT)
    output("systemctl", "daemon-reload")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous", required=True)
    parser.add_argument("--revision", required=True)
    args = parser.parse_args()
    if not all(
        re.fullmatch("[0-9a-f]{7,40}", x) for x in [args.previous, args.revision]
    ):
        raise ValueError("Invalid revision")
    inactive()
    rev = output("git", "rev-parse", "HEAD")
    if not rev.startswith(args.revision):
        raise ValueError("Unexpected plugin revision")
    dest = MONITOR / "releases" / args.revision
    old = UNIT.read_bytes()
    expected = f"WorkingDirectory={MONITOR}/releases/{args.previous}\n".encode()
    if old.count(expected) != 1:
        raise ValueError("Unexpected monitor release")
    dest.mkdir(exist_ok=True)
    files = output(
        "git", "ls-files", "monitor", "account-manager-web/administration.*", "LICENSE"
    ).splitlines()
    for name in files:
        path = dest / name
        path.parent.mkdir(exist_ok=True, parents=True)
        data = subprocess.check_output(["git", "show", f"{rev}:{name}"], cwd=ROOT)
        if not path.exists():
            path.write_bytes(data)
        if (ROOT / name).read_bytes() != data or path.read_bytes() != data:
            raise ValueError(name)
    if not (dest / "monitor/static/security.html").is_file():
        raise ValueError("Missing security center")
    subprocess.run(
        [
            PYTHON,
            "-c",
            "from monitor.api import create_app; import pyotp, qrcode, cryptography",
        ],
        cwd=dest,
        check=True,
    )
    subprocess.run(
        [PYTHON, ROOT / "tools/mfa_console.py", "init"], cwd=ROOT, check=True
    )
    for path in (
        ROOT / "security-data",
        ROOT / "security-keys",
        ROOT / "security-keys/totp.key",
    ):
        if path.stat().st_mode & 0o077:
            raise PermissionError(path)
    backup = MONITOR / "deployments" / ("unit-before-security-" + args.revision)
    if not backup.exists():
        with backup.open("xb") as f:
            f.write(old)
    if backup.read_bytes() != old:
        raise RuntimeError("Unit backup differs")
    replacement = f"WorkingDirectory={dest}\n".encode()
    writable = f"ReadWritePaths={ROOT}/security-data\n".encode()
    if writable not in old:
        replacement += writable
    inactive()
    if UNIT.read_bytes() != old:
        raise RuntimeError("Unit changed during staging")
    try:
        activate(old.replace(expected, replacement))
        if output(
            "systemctl", "show", "comfy-monitor", "-p", "WorkingDirectory", "--value"
        ) != str(dest):
            raise RuntimeError("Release not selected")
        if (
            str(ROOT / "security-data")
            not in output(
                "systemctl", "show", "comfy-monitor", "-p", "ReadWritePaths", "--value"
            ).split()
        ):
            raise RuntimeError("Missing permission")
    except Exception:
        activate(old)
        raise
    inactive()


if __name__ == "__main__":
    main()
