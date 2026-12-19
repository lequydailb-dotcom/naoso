"""WHERE NAOSO is running, shared by the updaters and by every feature that must know "same machine or not".

It sits outside main.py because `ollama_local.py` needs these functions while main.py imports
ollama_local, which would make an import cycle. The repo already breaks three cycles with imports
inside functions (see .github/workflows/ci.yml); a fourth would undo that cleanup.

main.py still has `_deploy_mode` and `_host_platform` as thin wrappers calling in here, so older
callers did not have to change.
"""

from __future__ import annotations

import os
import socket
import struct
import sys

OFFICIAL_IMAGE = 'ghcr.io/vuongtex/naota'

# Routing table of the container, as Linux exposes it.
_ROUTE_TABLE = '/proc/net/route'
# Destination (and Gateway) value of "no address": the default route, or no gateway.
_ANY_ADDRESS = '00000000'


def deploy_mode() -> str:
    """docker | windows | native. Decides how NAOSO updates itself AND whether it stands on the same
    physical machine as whatever it is talking to."""
    in_container = os.path.exists('/.dockerenv')
    data_volume = os.getenv('NAOTA_STATE_DIR', '').startswith('/data')
    if in_container or data_volume:
        return 'docker'
    return 'windows' if os.name == 'nt' else 'native'


def image_source() -> str:
    """Where this Docker image is published, stamped in by the release workflow (Dockerfile ARG
    NAOTA_IMAGE_SOURCE). Empty for an image built anywhere else, which a pull or Watchtower can never
    bring a newer version of."""
    return os.getenv('NAOTA_IMAGE_SOURCE', '').strip()


def _default_gateway(lines) -> str:
    """Gateway of the default route among routing-table rows, as a dotted IP, or ''."""
    for row in lines:
        columns = row.split()
        if len(columns) <= 2 or columns[1] != _ANY_ADDRESS or columns[2] == _ANY_ADDRESS:
            continue
        # The gateway column is a little-endian hex number.
        packed = struct.pack('<L', int(columns[2], 16))
        return socket.inet_ntoa(packed)
    return ''


def docker_gateway() -> str:
    """The HOST machine's IP as seen from inside the container ("" outside Docker or when unreadable).

    It is detected, never hard-coded as 172.17.0.1: that address is the gateway of Docker's DEFAULT
    bridge (docker0) and only holds for a bare `docker run`. NAOSO is installed with docker-compose,
    which builds a SEPARATE network per project, allocated from 172.18.0.0/16 upward because docker0
    already holds 172.17. For almost everyone who installed NAOSO by the guide, 172.17.0.1 is WRONG and
    connecting to it fails.

    The container's default route on that bridge goes through the host itself, so reading it gives the
    right answer for each machine instead of a guess.
    """
    if deploy_mode() != 'docker':
        return ''
    try:
        with open(_ROUTE_TABLE, encoding='utf-8') as handle:
            rows = handle.readlines()
        # The first row holds the column titles.
        return _default_gateway(rows[1:])
    except (OSError, ValueError, struct.error):
        return ''


def host_platform() -> str:
    """windows | mac | linux: the machine's real platform, so the UI shows the right label (a Mac also
    runs in 'native' mode, yet has no systemd)."""
    if os.name == 'nt':
        return 'windows'
    if sys.platform == 'darwin':
        return 'mac'
    return 'linux'
