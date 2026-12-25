"""Bounded metadata probe for direct uploads. Runs as a separate Python process."""
import io
import json
import subprocess
import sys
from pathlib import Path


def probe(file, names, mime, limits, config):
    command = [sys.executable, '-I', str(Path(__file__).resolve()), json.dumps([names, mime, limits])]
    if config['isolate']:
        from .direct_gate import device
        disk = '/dev/' + device(Path(__file__))
        properties = [f"CPUQuota={100*config['cores']}%", f"MemoryMax={config['ram']}G",
                      f"IOReadBandwidthMax={disk} {config['read']}M", f"IOWriteBandwidthMax={disk} {config['write']}M",
                      'TasksMax=16', 'RuntimeMaxSec=15', 'NoNewPrivileges=yes', 'PrivateNetwork=yes',
                      'ProtectSystem=strict', 'Environment=OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=1']
        command = ['systemd-run', '--quiet', '--wait', '--pipe', '--collect',
                   *[f'--property={p}' for p in properties], *command]
    position = file.tell()
    try:
        file.seek(0)
        result = subprocess.run(command, stdin=file, capture_output=True, timeout=20, check=True)
        return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ProbeUnavailable() from exc
    finally:
        file.seek(position)


class ProbeUnavailable(Exception):
    pass


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from video_limits import inspect_upload, OversizedMedia
    names, mime, limits = json.loads(sys.argv[1])
    try:
        print(json.dumps(inspect_upload(io.BytesIO(sys.stdin.buffer.read(16*1024**2+1)), names, mime, limits)))
    except OversizedMedia as exc:
        print(json.dumps(exc.kind+'_too_large'))
