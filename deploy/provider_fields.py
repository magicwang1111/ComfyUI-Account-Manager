"""Shared, link-only dynamic slots. Do not expand arbitrary widget names."""
import re

HAPPY = 'HappyWan Preview Reference To Video'
OMNI = 'ComfyUI-Seedance 2.5 Omni-to-Video'
GROUP = 'ComfyUI-Seedance Create Asset Group'
UPLOAD = 'ComfyUI-Seedance Upload Asset'
AGENT = 'ComfyUI-LLM Qwen Agent'
CONCAT = 'ComfyUI-LLM Timestamp Concat'
LIMITS = {HAPPY: {'image': 50, 'video': 10, 'audio': 10},
          OMNI: {'image': 30, 'video': 10, 'audio': 10, 'asset': 50}}


def dynamic(name, key):
    if name == AGENT:
        return bool(re.fullmatch(r'reference_images\.image(?:[0-9]|1[0-5])', key))
    match = re.fullmatch(r'(image|video|audio|asset)_([0-9]{2})', key)
    return bool(match and 0 < int(match[2]) <= LIMITS.get(name, {}).get(match[1], 0))


def slot(name, key):
    if not dynamic(name, key):
        raise ValueError('Unknown dynamic media port')
    kind = key.partition('_')[0]
    return ('IMAGE' if name == AGENT else 'STRING' if kind == 'asset' else kind.upper(), {})
