from ipaddress import ip_address, ip_network


def address(value):
    ip = ip_address(str(value).split("%")[0])
    return getattr(ip, "ipv4_mapped", None) or ip


def matches(value, networks):
    ip = address(value)
    return any(ip in ip_network(rule) for rule in networks)


def source(request, proxies=()):
    transport = request.transport
    peer = transport.get_extra_info("peername") if transport else None
    actual = address(peer[0] if peer else request.remote)
    client = actual
    trusted = matches(actual, proxies)
    if trusted:
        if len(request.headers.getall("X-Real-IP", [])) > 1:
            raise ValueError("invalid forwarding chain")
        header = request.headers.get("X-Forwarded-For") or request.headers.get(
            "X-Real-IP"
        )
        if header:
            if (
                len(header) > 2048
                or len(request.headers.getall("X-Forwarded-For", [])) > 1
            ):
                raise ValueError("invalid forwarding chain")
            for item in reversed(header.split(",")):
                if not matches(client, proxies):
                    break
                client = address(item.strip())
    return str(actual), str(client), trusted


def ingress_client(request, cfg, peer, local):
    """Only the dedicated web proxy may supply a single browser address."""
    port = local[1]
    if peer != cfg.proxy or local[0] != '127.0.0.1' or str(port) not in cfg.ports:
        raise ValueError('unexpected proxy')
    origin = cfg.origin(port)
    headers = request.headers
    forwarded = headers.getall('X-Forwarded-For', [])
    origins = headers.getall('Origin', [])
    if (headers.getall('Host', []) != [origin[8:]] or headers.getall('X-Forwarded-Proto', []) != ['https']
            or len(forwarded) != 1 or headers.getall('X-Real-IP', []) != forwarded
            or (origins or 'Upgrade' in headers) and origins != [origin]
            or any(h in headers for h in ('X-AM-Gateway', 'X-AM-Client-Cert', 'X-AM-Client-Verify',
                                          'X-Account-Manager-Signature', 'X-AM-Peer'))):
        raise ValueError('invalid proxy headers')
    ip = str(ip_address(forwarded[0]))
    if not matches(ip, cfg.networks['management' if port == 8191 else 'staff']):
        raise ValueError('unapproved source')
    return ip


def device_fingerprint(request, cfg):
    """Call only after ingress_client. The lab proxy overwrites both headers."""
    from hashlib import sha256
    from secrets import compare_digest
    from ssl import PEM_cert_to_DER_cert
    from urllib.parse import unquote
    from . import Denied

    proof = request.headers.getall('X-AM-Device-Proxy', [])
    cert = request.headers.getall('X-AM-Device-Cert', [])
    if (len(proof) != 1 or len(cert) != 1 or len(proof[0]) < 43
            or not compare_digest(sha256(proof[0].encode()).hexdigest(), cfg.proxy_digest)):
        raise Denied('device_required')
    try:
        fingerprint = sha256(PEM_cert_to_DER_cert(unquote(cert[0]))).hexdigest()
    except (ValueError, UnicodeError):
        raise Denied('device_required') from None
    return fingerprint


def approved_device(request, cfg):
    from . import Denied
    fingerprint = device_fingerprint(request, cfg)
    if fingerprint not in cfg.devices:
        raise Denied('device_unapproved')
    return fingerprint
