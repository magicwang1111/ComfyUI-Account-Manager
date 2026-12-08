"""Load only telemetry modules; never import the production plugin initializer."""
import importlib.util
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PREFIX = '_isolated_resource_plugin'


def module(name, relative):
    for package, path in [(PREFIX, ROOT), (PREFIX + '.utils', ROOT / 'utils'),
                          (PREFIX + '.monitor', ROOT / 'monitor')]:
        if package not in sys.modules:
            value = types.ModuleType(package)
            value.__path__ = [str(path)]
            sys.modules[package] = value
    fullname = PREFIX + '.' + name
    spec = importlib.util.spec_from_file_location(fullname, ROOT / relative)
    result = importlib.util.module_from_spec(spec)
    sys.modules[fullname] = result
    spec.loader.exec_module(result)
    return result


connection = module('utils.connection_monitor', 'utils/connection_monitor.py')
metrics = module('utils.resource_metrics', 'utils/resource_metrics.py')
ops = module('resource_ops', 'tools/resource_ops.py')
