"""Run the verified archive directly with python3 -I -S -B comfy-am.zip."""
from comfy_am import ComfyClient
from comfy_am.cli import main

raise SystemExit(main(factory=ComfyClient.from_mac_keychain))
