#!/bin/bash
# Install the plugin SDK beside the Miniconda snapshot. Do not change shared ComfyUI packages.
set -euo pipefail
[[ $EUID == 0 && $# == 1 && ( $1 == check || $1 == providers ) ]]
python=/opt/am114-canvas/runtime/bin/python
requirements=/opt/am114-business/plugins/ComfyUI-LLM/requirements-agent.txt
jail=/opt/am114-$1/root-llm
[[ $(realpath "$jail") == "$jail" && $(stat -c %u "$jail") == 0 ]]
[[ -f $requirements && $(stat -c %u "$requirements") == 0 ]]
verify() {
    env PYTHONPATH="$1" "$python" -B -s -c 'import agents,openai,pydantic
from importlib.metadata import version
from pip._vendor.packaging.requirements import Requirement
from pathlib import Path
import sys
for line in Path(sys.argv[1]).read_text().splitlines():
    if line.strip() and not line.startswith("#"):
        req=Requirement(line)
        assert version(req.name) in req.specifier, req.name
print("SDK", agents.__version__, openai.__version__, pydantic.__version__)' "$requirements"
}
if [[ -d $jail/agent-sdk ]]; then verify "$jail/agent-sdk"; exit; fi
umask 022
stage=$(mktemp -d "$jail/.sdk.XXXXXXXX")
"$python" -I -m pip install --isolated --only-binary=:all: --no-compile --target="$stage" -r "$requirements"
verify "$stage"
chmod 755 "$stage"
mv -T --no-clobber "$stage" "$jail/agent-sdk"
verify "$jail/agent-sdk"
