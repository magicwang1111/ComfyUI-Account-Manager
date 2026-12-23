"""Build video submit/collect hooks from the deployment config.

All are off unless the config turns them on (``wan_async_schedule``,
``seedance_async_schedule``, ``kling_async_schedule``), optionally limited to some instance ports
(``*_async_ports``). A provider that fails to start is logged and left off;
the node then keeps its original synchronous path.
"""

import logging

from .checkpoint_registry import DEFAULT_SIDE_EFFECT_PATTERNS
from .cloud_calls import CloudCallStore
from .cloud_poller import start_thread
from .kling_workflow import KlingAdapter, KlingWorkflow
from .seedance_adapter import PROVIDERS as SEEDANCE_PROVIDERS, SeedanceAdapter
from .seedance_workflow import SEEDANCE_NODE_CLASSES, SeedanceWorkflow
from .wan_adapter import WanAdapter
from .wan_workflow import WAN_NODE_CLASSES, WanWorkflow

LOG = logging.getLogger(__name__)

DEFAULT_WAN_PLUGIN_DIR = "/mnt/ComfyUI/custom_nodes/ComfyUI-Wan3.0-API"
DEFAULT_SEEDANCE_PLUGIN_DIR = "/mnt/ComfyUI/custom_nodes/ComfyUI-Seedance"


def allowed(config, prefix, port):
    ports = config.get(f"{prefix}_async_ports")
    return bool(config.get(f"{prefix}_async_schedule", False)) and (
        not ports or int(port) in {int(p) for p in ports}
    )


def build(config, port, database, routes, checkpoint_root, registry, on_round=None, attribute=None,
          start_poller=start_thread):
    """Compatibility for callers that only dispatch Wan and Seedance."""
    return build_all({**config, 'kling_async_schedule': False}, port, database, routes, checkpoint_root,
                     registry, on_round, attribute, start_poller)[:3]


def build_all(config, port, database, routes, checkpoint_root, registry, on_round=None, attribute=None,
              start_poller=start_thread):
    wan_on = allowed(config, "wan", port)
    seedance_on = allowed(config, "seedance", port)
    kling_on = allowed(config, "kling", port)
    if not (wan_on or seedance_on or kling_on):
        return None, None, None, None
    try:
        ledger = CloudCallStore(database)
    except Exception as error:
        LOG.warning("Cloud call ledger unavailable, async video disabled: %s", error)
        return None, None, None, None

    # Upstream side effects are checked against every managed node type, so
    # a mixed Wan + Seedance prompt is judged the same whichever provider
    # created its checkpoint.
    managed = (WAN_NODE_CLASSES if wan_on else ()) + (SEEDANCE_NODE_CLASSES if seedance_on else ())
    if kling_on:
        managed += KlingWorkflow.NODE_CLASSES
    patterns = config.get("checkpoint_side_effect_node_patterns", DEFAULT_SIDE_EFFECT_PATTERNS)

    def workflow(cls, adapter):
        return cls(routes, checkpoint_root, ledger=ledger, adapter=adapter, registry=registry,
                   side_effect_patterns=patterns, managed_classes=managed)

    wan = None
    if wan_on:
        try:
            adapter = WanAdapter(ledger, plugin_dir=config.get("wan_plugin_dir", DEFAULT_WAN_PLUGIN_DIR))
            wan = workflow(WanWorkflow, adapter)
            # Each poller queries only its own provider's calls, so a backlog
            # at one provider never delays the other.
            start_poller(ledger, adapter, interval=float(config.get("wan_poll_interval", 5)),
                         on_round=on_round, attribute=attribute, providers=WanWorkflow.PROVIDERS)
            LOG.info("Wan submit/collect enabled on port %s", port)
        except Exception as error:
            LOG.warning("Wan submit/collect disabled: %s", error)
            wan = None

    seedance = None
    if seedance_on:
        try:
            adapter = SeedanceAdapter(
                ledger, plugin_dir=config.get("seedance_plugin_dir", DEFAULT_SEEDANCE_PLUGIN_DIR))
            seedance = workflow(SeedanceWorkflow, adapter)
            start_poller(ledger, adapter, interval=float(config.get("seedance_poll_interval", 10)),
                         name="seedance-poller", on_round=on_round, attribute=attribute,
                         providers=SEEDANCE_PROVIDERS)
            LOG.info("Seedance submit/collect enabled on port %s", port)
        except Exception as error:
            LOG.warning("Seedance submit/collect disabled: %s", error)
            seedance = None

    kling = None
    if kling_on:
        try:
            adapter = KlingAdapter(ledger)
            kling = workflow(KlingWorkflow, adapter)
            start_poller(ledger, adapter, interval=float(config.get("kling_poll_interval", 5)),
                         name="kling-poller", on_round=on_round, attribute=attribute,
                         providers=KlingWorkflow.PROVIDERS)
            LOG.info("Kling submit/collect enabled on port %s", port)
        except Exception as error:
            LOG.warning("Kling submit/collect disabled: %s", error)
            kling = None

    if wan is None and seedance is None and kling is None:
        return None, None, None, None
    return ledger, wan, seedance, kling


def ledger_or_none(database):
    """The cloud call ledger, or None when it cannot be opened (logged)."""
    try:
        return CloudCallStore(database)
    except Exception as error:
        LOG.warning("Cloud call ledger unavailable: %s", error)
        return None
