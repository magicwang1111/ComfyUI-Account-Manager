"""Run cancellation and video recovery regressions without a live provider."""

import argparse
from pathlib import Path
import subprocess
import sys


SUITES = {
    "monitor": "monitor_http monitor_sync monitor_reports monitor_errors",
    "storage": "scheduler_store cloud_archive cloud_calls history_store api_audit recovery_providers api_recovery",
    "execution": "agent_workflow seedance_end_to_end wan_end_to_end async_video seedance_adapter wan_adapter wan_workflow",
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", action="append", choices=SUITES)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    for suite in args.suite or SUITES:
        paths = [f"tests/test_{name}.py" for name in SUITES[suite].split()]
        subprocess.run([sys.executable, "-B", "-m", "pytest", "-q", "--rootdir=tests", "--confcutdir=tests",
                        "--tb=short", "-p", "no:cacheprovider", *paths], cwd=root, check=True)


if __name__ == "__main__":
    main()
