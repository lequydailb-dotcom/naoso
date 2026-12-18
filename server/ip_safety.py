"""Whether an address resolved for a link is on the public Internet, seeing through IPv6 forms that carry an IPv4.

`ipaddress.is_global` judges an IPv6 address as itself. On a NAT64/DNS64 network `64:ff9b::a9fe:a9fe` delivers to
169.254.169.254 (the cloud metadata service) and `64:ff9b::7f00:1` to 127.0.0.1, yet both read as global, as does the
IPv4-compatible `::127.0.0.1`. Every guard that refuses a link pointing into the machine or the home network reads the
address through `is_public_ip` so these forms are judged by the IPv4 they carry.
"""

# Adapted from Hermes Agent (MIT, Nous Research): utils/url_safety.py (_embedded_ipv4, _rfc6052_ipv4,
# _floor_ipv4_readings).
from __future__ import annotations

import ipaddress

# RFC 6052 NAT64 well-known prefix: the last 32 bits are the IPv4 address.
_NAT64_WELL_KNOWN = ipaddress.ip_network('64:ff9b::/96')
# RFC 6145 IPv4-translated `::ffff:0:a.b.c.d`.
_IPV4_TRANSLATED = ipaddress.ip_network('::ffff:0:0:0/96')
# RFC 8215 local-use NAT64 block; the prefix length a network carves from it is not visible in the address.
_NAT64_LOCAL_USE = ipaddress.ip_network('64:ff9b:1::/48')
_NAT64_LOCAL_USE_PREFIX_LENGTHS = (48, 56, 64, 96)
# RFC 4291 IPv4-compatible `::a.b.c.d` (deprecated, still routed by some stacks).
_IPV4_COMPATIBLE = ipaddress.ip_network('::/96')


def _rfc6052_ipv4(ip: ipaddress.IPv6Address, prefix_len: int) -> ipaddress.IPv4Address:
    """The IPv4 address RFC 6052 embeds after a `prefix_len`-bit NAT64 prefix (bits 64-71 are skipped)."""
    value = int(ip)
    if prefix_len == 96:
        return ipaddress.IPv4Address(value & 0xFFFFFFFF)
    without_u_octet = (value >> 64) << 56 | (value & ((1 << 56) - 1))
    return ipaddress.IPv4Address((without_u_octet >> (88 - prefix_len)) & 0xFFFFFFFF)


def _parse(addr):
    if isinstance(addr, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        return addr
    return ipaddress.ip_address(str(addr or '').strip().strip('[]').split('%', 1)[0])


def unwrap_ipv4(addr):
    """The IPv4 address an IPv4-mapped, IPv4-translated or NAT64 well-known-prefix IPv6 address stands for;
    the address itself otherwise. Raises ValueError for text that is not an address."""
    ip = _parse(addr)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        if ip in _IPV4_TRANSLATED or ip in _NAT64_WELL_KNOWN:
            return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip


def ipv4_readings(addr) -> list:
    """The unwrapped address plus every IPv4 it carries as 6to4, Teredo, IPv4-compatible or local-use NAT64."""
    ip = unwrap_ipv4(addr)
    readings = [ip]
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.sixtofour is not None:
            readings.append(ip.sixtofour)
        if ip.teredo is not None:
            readings.extend(ip.teredo)
        if ip in _IPV4_COMPATIBLE and int(ip) > 0xFFFF:
            readings.append(_rfc6052_ipv4(ip, 96))
        if ip in _NAT64_LOCAL_USE:
            readings.extend(_rfc6052_ipv4(ip, n) for n in _NAT64_LOCAL_USE_PREFIX_LENGTHS)
    return readings


def is_public_ip(addr) -> bool:
    """True only for a global address whose every embedded IPv4 is global too. Text that is not an address is
    not public."""
    try:
        return all(r.is_global for r in ipv4_readings(addr))
    except ValueError:
        return False


def embedded_ipv4s(addr) -> list:
    """`ipv4_readings` for guards with their own rules (private ranges, metadata): the address and what it carries.
    Empty for text that is not an address."""
    try:
        return ipv4_readings(addr)
    except ValueError:
        return []
