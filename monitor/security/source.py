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
