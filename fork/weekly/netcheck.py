#!/usr/bin/env python3
"""Reports whether this container is cut off from everything but itself.

build_candidate.py runs it in the go test container's network before the tests. It prints a
JSON object and exits 0 only when the container has an IPv4 network on a non-loopback
interface, which the upstream WebRTC tests need, and has no route through a gateway, no IPv6
address outside loopback, no DNS answer for a public name, no TCP connection to public
addresses, no answer from the first address of its network that is not its own (where a
gateway would be) and no other host in its neighbor table. A file it cannot read or parse,
or an interface whose address it cannot read, also counts against isolation.
"""

import errno
import fcntl
import json
import socket
import struct
import sys
import threading

PUBLIC = (("1.1.1.1", 443), ("8.8.8.8", 53), ("9.9.9.9", 443))
PUBLIC_NAME = "github.com"
ROUTES, ARP, IPV6_ADDRESSES, IPV6_ROUTES = "/proc/net/route", "/proc/net/arp", "/proc/net/if_inet6", "/proc/net/ipv6_route"
RTF_REJECT = 0x0200
ARP_COMPLETE = 0x2
SIOCGIFADDR = 0x8915
PROBE_PORT = 9


def read(path):
    with open(path) as handle:
        return handle.read()


def ipv6_supported():
    try:
        socket.socket(socket.AF_INET6, socket.SOCK_DGRAM).close()
        return True
    except OSError:
        return False


def interface_ipv4(name):
    """The IPv4 address of interface name, or None when it has none or cannot be read."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            request = fcntl.ioctl(sock.fileno(), SIOCGIFADDR, struct.pack("256s", name.encode()[:15]))
        except OSError:
            return None
    return socket.inet_ntoa(request[20:24])


def connect(host, port, timeout):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        try:
            sock.connect((host, port))
            return "connected"
        except socket.timeout:
            return "timed out"
        except OSError as err:
            return errno.errorcode.get(err.errno, str(err.errno))


def resolves(name, timeout):
    answers = []

    def lookup():
        try:
            answers.extend(socket.getaddrinfo(name, 443))
        except OSError:
            pass

    thread = threading.Thread(target=lookup, daemon=True)
    thread.start()
    thread.join(timeout)
    return bool(answers)


def to_int(address):
    return struct.unpack("!I", socket.inet_aton(address))[0]


def to_address(number):
    return socket.inet_ntoa(struct.pack("!I", number))


def route_row(fields):
    """(interface, destination, gateway, mask) of a /proc/net/route row, whose addresses are hex
    in host byte order. Raises ValueError for a row that is not a valid route."""
    if len(fields) != 11:
        raise ValueError("expected 11 fields")
    destination, gateway, mask = (struct.unpack("!I", struct.pack("<I", int(fields[i], 16)))[0] for i in (1, 2, 7))
    host_bits = ~mask & 0xFFFFFFFF
    if host_bits & (host_bits + 1) or destination & host_bits:
        raise ValueError("the mask is not a prefix that fits the destination")
    return fields[0], to_address(destination), to_address(gateway), to_address(mask)


def ipv6_address_row(fields):
    if len(fields) != 6:
        raise ValueError("expected 6 fields")
    return fields[5]


def ipv6_route_row(fields):
    if len(fields) != 10:
        raise ValueError("expected 10 fields")
    return fields[0], fields[1], int(fields[8], 16), fields[9]


def arp_row(fields):
    if len(fields) != 6:
        raise ValueError("expected 6 fields")
    return fields[0], fields[5], int(fields[2], 16)


def parse(text, path, row, errors, header=False):
    """Apply row to the fields of each line of text, adding a line row rejects to errors."""
    found = []
    for line in text.splitlines()[1 if header else 0:]:
        if not line.strip():
            continue
        try:
            found.append(row(line.split()))
        except (IndexError, ValueError, OverflowError, struct.error):
            errors.append(f"cannot parse {path} line {line[:120]!r}")
    return found


def on_link(routes):
    """Routes to a network directly on a non-loopback interface."""
    return [r for r in routes if r[0] != "lo" and r[2] == "0.0.0.0" and r[3] != "0.0.0.0"]


def probe_target(route, local):
    """The first host address of the route's network that is not one of the local addresses,
    which is where a gateway would sit, or None when the network has no such address."""
    network, size = to_int(route[1]), (~to_int(route[3]) & 0xFFFFFFFF) + 1
    hosts = range(network, network + size) if size <= 2 else range(network + 1, network + size - 1)
    return next((to_address(h) for h in hosts if to_address(h) not in local), None)


def observe(read=read, address_of=interface_ipv4, connect=connect, resolves=resolves, has_ipv6=ipv6_supported):
    """What the container sees of its network. The arguments exist so tests can stand in for
    the files, interfaces and network."""
    errors = []

    def text(path, optional=False):
        try:
            return read(path)
        except FileNotFoundError:
            # A kernel without IPv6 has no IPv6 files; only then does a missing file mean no IPv6.
            if optional and not has_ipv6():
                return ""
            errors.append(f"cannot read {path}")
        except OSError as err:
            errors.append(f"cannot read {path} ({err.strerror})")
        return ""

    routes = parse(text(ROUTES), ROUTES, route_row, errors, header=True)
    ipv6 = parse(text(IPV6_ADDRESSES, optional=True), IPV6_ADDRESSES, ipv6_address_row, errors)
    ipv6_routes = parse(text(IPV6_ROUTES, optional=True), IPV6_ROUTES, ipv6_route_row, errors)
    networks = on_link(routes)
    addresses = {iface: address_of(iface) for iface in sorted({r[0] for r in networks})}
    local = {address for address in addresses.values() if address}
    targets = sorted({t for t in (probe_target(r, local) for r in networks) if t})
    gateways = {f"{t}:{PROBE_PORT}": connect(t, PROBE_PORT, 10) for t in targets}
    public = {f"{host}:{port}": connect(host, port, 5) for host, port in PUBLIC}
    neighbors = parse(text(ARP), ARP, arp_row, errors, header=True)
    return {"errors": errors, "routes": routes, "addresses": addresses,
            "ipv6": sorted({iface for iface in ipv6 if iface != "lo"}),
            "ipv6_defaults": [r[3] for r in ipv6_routes if r[0] == "0" * 32 and r[1] == "00" and r[3] != "lo"
                              and not r[2] & RTF_REJECT],
            "resolved": resolves(PUBLIC_NAME, 20), "public": public, "gateways": gateways,
            "neighbors": [(address, iface) for address, iface, flags in neighbors if flags & ARP_COMPLETE]}


def problems(errors, routes, addresses, ipv6, ipv6_defaults, resolved, public, gateways, neighbors):
    """The reasons this network is not isolated, from what the container observed."""
    found = list(errors)
    networks = on_link(routes)
    if not networks:
        found.append("no IPv4 network on an interface other than loopback, which the WebRTC tests need")
    for route in [r for r in routes if r[0] != "lo" and r not in networks]:
        found.append(f"default IPv4 route on {route[0]} via {route[2]}" if route[3] == "0.0.0.0"
                     else f"route to {route[1]}/{route[3]} on {route[0]} via {route[2]}")
    found += [f"cannot read the IPv4 address of {iface}" for iface, address in sorted(addresses.items()) if not address]
    local = {address for address in addresses.values() if address}
    for route in networks:
        target = probe_target(route, local)
        result = gateways.get(f"{target}:{PROBE_PORT}")
        if target is None:
            found.append(f"no address on {route[1]}/{route[3]} other than its own to check for a gateway")
        elif result is None:
            found.append(f"{target} on {route[0]} was not checked")
        elif result in ("connected", "ECONNREFUSED"):
            found.append(f"{target} on {route[0]} answers ({result})")
    found += [f"IPv6 address on {iface}" for iface in ipv6]
    found += [f"default IPv6 route on {iface}" for iface in ipv6_defaults]
    if resolved:
        found.append(f"DNS answers for {PUBLIC_NAME}")
    found += [f"reached {target}" for target, result in public.items() if result == "connected"]
    found += [f"neighbor {address} on {iface} answers" for address, iface in neighbors]
    return found


def main():
    observed = observe()
    found = problems(**observed)
    print(json.dumps({"isolated": not found, "problems": found, "observed": observed}, sort_keys=True))
    return 0 if not found else 1


if __name__ == "__main__":
    sys.exit(main())
