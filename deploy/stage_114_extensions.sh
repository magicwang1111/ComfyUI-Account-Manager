#!/bin/bash
# Run as the acceptance owner. Create a NEW directory, never modify a deployed tree.
set -euo pipefail
umask 077
[[ $(pwd -P) =~ ^/home/ubuntu/work/am-acceptance\.[[:alnum:]]+$ && $EUID != 0 ]]
[[ ${1-} =~ ^extensions-[a-zA-Z0-9_-]+$ ]]
python3 -I -B - "$(dirname "$0")/../monitor/canvas_extensions.py" "$1" <<'PY'
from pathlib import Path
import hashlib, runpy, sys
root = Path('nodes').absolute()
assert root.resolve() == root
files = runpy.run_path(sys.argv[1])['FILES']
target = Path(sys.argv[2])
target.mkdir(mode=0o700)
digest = hashlib.sha256()
for url, name in sorted(files.items()):
    src = root / name
    assert src.resolve() == src and src.is_file() and src.suffix in ('.js', '.css', '.svg')
    dst = target / url[1:]
    assert dst.resolve().is_relative_to(target.resolve()) and dst.suffix == src.suffix
    dst.parent.mkdir(parents=True, exist_ok=True)
    data = src.read_bytes()
    assert 0 < len(data) < 2**20 and b'PRIVATE KEY' not in data
    with dst.open('xb') as out:
        out.write(data)
    assert dst.read_bytes() == data
    digest.update(url.encode() + b'\0' + hashlib.sha256(data).digest())
print(len(files), 'reviewed assets', digest.hexdigest())
PY
