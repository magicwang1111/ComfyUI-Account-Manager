"""Shared by the worker, standalone services and offline renderer."""
import json
import re
import os
from functools import lru_cache
from ipaddress import IPv4Address, ip_network
from pathlib import Path


# Only loopback and TEST-NET addresses are eligible in this development profile.
LAB_NETWORKS = tuple(map(ip_network, ('127.0.0.0/8', '192.0.2.0/24', '198.51.100.0/24', '203.0.113.0/24')))


class Ingress:
    def __init__(self, data):
        self.host = data['host']
        self.proxy = data['proxy']
        if (data.get('profile') != 'isolated' or not isinstance(self.host,str)
                or not any(IPv4Address(self.host) in n for n in LAB_NETWORKS)
                or (data['backend'], self.proxy) != ('127.0.0.1', '127.0.0.2') or self.host == self.proxy):
            raise ValueError('expected isolated test bindings')
        # WebAuthn requires a DNS RP ID. Keep this test profile on loopback only.
        self.passkeys = 'passkey_devices' in data
        self.device_registration = data.get('device_registration', False)
        if type(self.device_registration) is not bool or (self.device_registration and not self.passkeys):
            raise ValueError('device registration requires isolated mTLS')
        self.devices = data.get('passkey_devices', {})
        self.proxy_digest = data.get('device_proxy_sha256', '')
        if self.passkeys:
            if (self.host != '127.0.0.1' or not isinstance(self.devices, dict)
                    or not re.fullmatch('[a-f0-9]{64}', self.proxy_digest)):
                raise ValueError('invalid passkey profile')
            seen = set()
            for fingerprint, asset in self.devices.items():
                if (not re.fullmatch('[a-f0-9]{64}', fingerprint) or not isinstance(asset, str)
                        or not re.fullmatch(r'(WIN|MAC)-[A-Z0-9-]{1,40}', asset) or asset in seen):
                    raise ValueError('invalid device inventory')
                seen.add(asset)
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
                if (net.version != 4 or net.prefixlen < 24 or not any(net.subnet_of(n) for n in LAB_NETWORKS)
                        or (net.is_loopback and (net.prefixlen != 32 or self.proxy == str(net.network_address)))):
                    raise ValueError('expected explicit isolated test source')
                nets.append(str(net))
            self.networks[role] = tuple(nets)

    def readiness(self, role):
        if role == 'staff':
            for logical, public in self.ports.items():
                if self.application(logical):
                    yield public, '/login'
                    if not self.passkeys:
                        yield self.admin, '/apply/'+logical
        elif role == 'management':
            yield self.ports['8191'], '/login'
            yield self.admin, '/login'
        elif role == 'clients':
            yield self.gateway, '/healthz'
        else:
            raise ValueError('unknown role')

    def origin(self, port):
        name = 'localhost' if self.passkeys and self.application(port) else self.host
        return f'https://{name}:{self.ports[str(port)]}'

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


if __name__ == '__main__':
    import sys
    load(sys.argv[1])
