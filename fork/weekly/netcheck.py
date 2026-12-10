#!/usr/bin/env python3
"""Reports whether this container is cut off from everything but itself.

build_candidate.py runs it in the go test container's network before the tests. It prints a
JSON object and exits 0 only when the container has an IPv4 network on a non-loopback
interface, which the upstream WebRTC tests need, and has no default route, no IPv6 address
outside loopback, no DNS answer for a public name, no TCP connection to public addresses, no
answer from the gateway address of its network and no other host in its neighbor table.
"""

import errno
import json
import socket
import struct
import sys
import threading

PUBLIC = (("1.1.1.1", 443), ("8.8.8.8", 53), ("9.9.9.9", 443))
PUBLIC_NAME = "github.com"
RTF_REJECT = 0x0200
ARP_COMPLETE = 0x2


def read(path):
    try:
        with open(path) as handle:
            return handle.read()
    except OSError:
        return ""


def ipv4(little_endian_hex):
    return socket.inet_ntoa(struct.pack("<I", int(little_endian_hex, 16)))


def ipv4_routes(text):
    """(interface, destination, gateway, mask) for each row of /proc/net/route."""
    rows = []
    for line in text.splitlines()[1:]:
        fields = line.split()
        if len(fields) >= 8:
            rows.append((fields[0], ipv4(fields[1]), ipv4(fields[2]), ipv4(fields[7])))
    return rows


def ipv6_interfaces(text):
    """Interfaces other than loopback that have an address in /proc/net/if_inet6."""
    return sorted({line.split()[-1] for line in text.splitlines() if line.split() and line.split()[-1] != "lo"})


def ipv6_default_routes(text):
    """Interfaces with a usable default route in /proc/net/ipv6_route."""
    found = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) == 10 and fields[0] == "0" * 32 and fields[1] == "00" and fields[9] != "lo" \
                and not int(fields[8], 16) & RTF_REJECT:
            found.append(fields[9])
    return found


def complete_neighbors(text):
    """(address, interface) for each resolved entry in /proc/net/arp."""
    found = []
    for line in text.splitlines()[1:]:
        fields = line.split()
        if len(fields) >= 6 and int(fields[2], 16) & ARP_COMPLETE:
            found.append((fields[0], fields[5]))
    return found


def first_address(network):
    return socket.inet_ntoa(struct.pack("!I", struct.unpack("!I", socket.inet_aton(network))[0] + 1))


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


def problems(routes, ipv6, ipv6_defaults, resolved, public, gateways, neighbors):
    """The reasons this network is not isolated, from what the container observed."""
    found = []
    networks = [r for r in routes if r[0] != "lo" and r[2] == "0.0.0.0" and r[3] != "0.0.0.0"]
    if not networks:
        found.append("no IPv4 network on an interface other than loopback, which the WebRTC tests need")
    found += [f"default IPv4 route on {r[0]} via {r[2]}" for r in routes if r[0] != "lo" and r[3] == "0.0.0.0"]
    found += [f"IPv6 address on {iface}" for iface in ipv6]
    found += [f"default IPv6 route on {iface}" for iface in ipv6_defaults]
    if resolved:
        found.append(f"DNS answers for {PUBLIC_NAME}")
    found += [f"reached {target}" for target, result in public.items() if result == "connected"]
    found += [f"gateway address {target} answers ({result})" for target, result in gateways.items()
              if result in ("connected", "ECONNREFUSED")]
    found += [f"neighbor {address} on {iface} answers" for address, iface in neighbors]
    return found


def main():
    routes = ipv4_routes(read("/proc/net/route"))
    public = {f"{host}:{port}": connect(host, port, 5) for host, port in PUBLIC}
    # Waiting longer than ARP gives up (about 3 s) lets an absent host show as EHOSTUNREACH.
    gateways = {f"{first_address(r[1])}:9": connect(first_address(r[1]), 9, 10)
                for r in routes if r[0] != "lo" and r[2] == "0.0.0.0" and r[3] != "0.0.0.0"}
    observed = {"routes": routes, "ipv6": ipv6_interfaces(read("/proc/net/if_inet6")),
                "ipv6_defaults": ipv6_default_routes(read("/proc/net/ipv6_route")),
                "resolved": resolves(PUBLIC_NAME, 20), "public": public, "gateways": gateways,
                "neighbors": complete_neighbors(read("/proc/net/arp"))}
    found = problems(**observed)
    print(json.dumps({"isolated": not found, "problems": found, "observed": observed}, sort_keys=True))
    return 0 if not found else 1


if __name__ == "__main__":
    sys.exit(main())
