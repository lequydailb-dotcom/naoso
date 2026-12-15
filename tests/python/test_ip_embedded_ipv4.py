"""Link guards judge IPv6 addresses that carry an IPv4 by that IPv4.

    python tests/run.py ip_embedded_ipv4

On a NAT64/DNS64 network `64:ff9b::a9fe:a9fe` reaches 169.254.169.254 (cloud metadata) and `64:ff9b::7f00:1`
reaches 127.0.0.1, yet Python's `is_global` reads both as public. Every guard that refuses a link pointing into
the machine must block them, and must still let a public site behind NAT64 through.
"""
from _paths import ROOT, SERVER  # noqa: E402,F401
import sys

import ip_safety  # noqa: E402
import packs_fetch  # noqa: E402
import webhook_actions  # noqa: E402
import oauth_mcp  # noqa: E402

_fails = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        _fails.append(name)


INSIDE = [
    "127.0.0.1", "10.0.0.5", "169.254.169.254",
    "::ffff:127.0.0.1",            # IPv4-mapped
    "::ffff:0:a00:1",              # IPv4-translated 10.0.0.1
    "64:ff9b::7f00:1",             # NAT64 127.0.0.1
    "64:ff9b::a9fe:a9fe",          # NAT64 metadata
    "64:ff9b::c0a8:101",           # NAT64 192.168.1.1
    "::127.0.0.1",                 # IPv4-compatible
    "2002:a9fe:a9fe::1",           # 6to4 metadata
    "64:ff9b:1:a9fe:a9:fe00::",    # local-use NAT64 /48 metadata
    "fe80::1%eth0", "::1", "not-an-ip", "",
]
PUBLIC = ["8.8.8.8", "1.1.1.1", "64:ff9b::808:808", "2606:4700:4700::1111", "2001:4860:4860::8888"]

for a in INSIDE:
    check(f"inside: {a!r}", not ip_safety.is_public_ip(a))
    check(f"packs_fetch blocks {a!r}", packs_fetch._dia_chi_cam(a))
    check(f"oauth_mcp refuses {a!r}", not oauth_mcp._is_public_address(a))
for a in PUBLIC:
    check(f"public: {a}", ip_safety.is_public_ip(a))
    check(f"packs_fetch allows {a}", not packs_fetch._dia_chi_cam(a))
    check(f"webhook allows {a}", not webhook_actions._blocked_ip(a))

for a in ("64:ff9b::7f00:1", "64:ff9b::a00:5", "64:ff9b::6440:1", "2002:a00:1::1"):
    check(f"webhook blocks {a}", webhook_actions._blocked_ip(a))
# Metadata stays refused even when the webhook is allowed to reach the LAN.
for a in ("64:ff9b::a9fe:a9fe", "::ffff:169.254.169.254", "2002:a9fe:a9fe::1"):
    check(f"webhook metadata floor {a}", webhook_actions._always_blocked(a))
check("webhook LAN through NAT64 is not the metadata floor", not webhook_actions._always_blocked("64:ff9b::c0a8:101"))

check("unwrap NAT64", str(ip_safety.unwrap_ipv4("64:ff9b::808:808")) == "8.8.8.8")
check("embedded of garbage is empty", ip_safety.embedded_ipv4s("nope") == [])

if _fails:
    print(f"\n{len(_fails)} FAIL")
    sys.exit(1)
print("\nall ok")
