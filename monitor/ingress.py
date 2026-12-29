"""Shared by the worker, standalone services and offline renderer."""
import json
import os
from functools import lru_cache
from ipaddress import ip_network
from pathlib import Path


class Ingress:
    def __init__(self, data):
        self.host = data['host']
        self.proxy = data['proxy']
        if (self.host, data['backend'], self.proxy) != ('172.16.4.220', '127.0.0.1', '127.0.0.2'):
            raise ValueError('unexpected 220 binding')
        self.ports = data['ports']
        if set(self.ports) != {'8180', '8181', '8182', '8183', '8191'}:
            raise ValueError('invalid logical ports')
        self.admin, self.gateway = data['admin'], data['gateway']
        ports = [*self.ports.values(), self.admin, self.gateway]
        if (self.admin != 8444 or self.gateway != 8443 or len(set(ports)) != len(ports)
                or any(type(p) is not int or not 1024 <= p <= 65535 or 8180 <= p <= 8191 for p in ports)):
            raise ValueError('invalid public ports')
        self.upload = data['upload_mib']
        if type(self.upload) is not int or not 1 <= self.upload <= 65536:
            raise ValueError('invalid upload size')
        self.networks = {}
        for role in ('staff', 'management', 'clients'):
            rules = data[role]
            if not isinstance(rules, list):
                raise ValueError(role)
            nets = []
            for rule in rules:
                net = ip_network(str(rule))
                if (net.version != 4 or net.prefixlen < 24 or net.is_loopback or net.is_multicast
                        or net.network_address.is_unspecified or net.is_reserved):
                    raise ValueError('expected explicit office IPv4 subnet or host')
                nets.append(str(net))
            self.networks[role] = tuple(nets)

    def origin(self, port):
        return f'https://{self.host}:{self.ports[str(port)]}'

    def application(self, port):
        if str(port) not in self.ports or str(port) == '8191':
            return None
        return f'https://{self.host}:{self.admin}/apply/{port}'


def unique(items):
    if len(dict(items)) != len(items):
        raise ValueError('duplicate configuration key')
    return dict(items)


def load(path):
    return Ingress(json.loads(Path(path).read_text(encoding='utf-8-sig'), object_pairs_hook=unique))


@lru_cache(maxsize=1)
def current():
    path = os.environ.get('AM_INGRESS')
    return load(path) if path else None
