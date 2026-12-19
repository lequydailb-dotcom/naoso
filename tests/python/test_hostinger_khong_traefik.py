"""The Hostinger compose file must give HTTPS whether or not the VPS already runs Traefik.

    python tests/run.py hostinger_khong_traefik      (Docker is not needed: the gateway script runs in sh)

Why this exists: Hostinger's "Ubuntu 24 + Docker" image comes with Traefik bound to 80/443, while a
bare Ubuntu 26 has nothing there. One compose link therefore produced a working Naota but no HTTPS
on the bare image. docker-compose.hostinger.yml solves it with a `gateway` service that starts Caddy
only when 80/443 are free.

Part one reads the service definition: host networking (so it never publishes 80/443 and never hits
"port is already allocated" next to Traefik), no extra Environment field, a label telling Traefik to
skip it, and certificates stored in a volume.

Part two runs the entrypoint script against fake binaries: without DOMAIN_NAME, or with a malformed
one, it stays idle; with the ports taken it stays idle and blames Traefik; with the ports free it
writes a Caddyfile for exactly DOMAIN_NAME pointing at NAOTA_HOST_PORT and launches Caddy.
A manual run on Docker 29 confirmed the same: idle with no domain, 308 then 200 from Caddy when the
ports were free, idle beside a container that owned 80/443.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

failed_names = []


def check(label, passed, detail=''):
    shown = ''
    if detail and not passed:
        shown = '  [' + str(detail) + ']'
    print(('ok   ' if passed else 'FAIL ') + label + shown)
    if not passed:
        failed_names.append(label)


compose_text = (ROOT / 'docker-compose.hostinger.yml').read_text(encoding='utf-8')
compose = yaml.safe_load(compose_text)
services = compose['services']
gateway = services.get('gateway') or {}
naota_service = services['naota']
top_volumes = compose.get('volumes') or {}
gateway_volumes = gateway.get('volumes') or []

# Part one: how the gateway service is declared.
check('the gateway service exists in the Hostinger compose', bool(gateway))
check(
    'it uses host networking and publishes no ports, so Traefik is never blocked',
    gateway.get('network_mode') == 'host' and 'ports' not in gateway,
)
check('the image is Caddy 2', str(gateway.get('image', '')).startswith('caddy:2'))
check(
    'the environment holds only DOMAIN_NAME, NAOTA_HOST_PORT and NAOTA_NAME',
    set((gateway.get('environment') or {}).keys())
    == {'DOMAIN_NAME', 'NAOTA_HOST_PORT', 'NAOTA_NAME'},
)
check(
    'the container name follows the instance name',
    gateway.get('container_name') == '${NAOTA_NAME:-naota}-gateway',
)
check('a label tells Traefik to skip it', 'traefik.enable=false' in (gateway.get('labels') or []))
check(
    'certificates live in a named volume that survives Redeploy',
    any(str(mount).startswith('gateway-data:/data') for mount in gateway_volumes)
    and 'gateway-data' in top_volumes,
)
check('it restarts together with the stack', gateway.get('restart') == 'unless-stopped')
check(
    'the naota service keeps its Traefik router labels for Ubuntu 24',
    any('traefik.http.routers' in str(label) for label in naota_service.get('labels') or []),
)

# Part two: run the entrypoint script with fake binaries on PATH.
entry_script = gateway['entrypoint'][2].replace('$$', '$')
SHELL = shutil.which('sh')

# One /proc/net/tcp row per case: 01BB is port 443 listening, 1E61 is an unrelated local port.
PORT_443_TAKEN = (
    '  0: 00000000:01BB 00000000:0000 0A 00000000:00000000 00:00000000 00000000 0 0 1 1'
)
PORT_443_FREE = '  0: 0100007F:1E61 00000000:0000 0A 00000000:00000000 00:00000000 00000000 0 0 1 1'


def write_stub(bin_dir, name, body):
    stub = bin_dir / name
    stub.write_text('#!/bin/sh\n' + body)
    stub.chmod(0o755)


def read_if_present(path):
    return path.read_text() if path.exists() else ''


class GatewayRun:
    """What one script run left behind: its stdout, the Caddyfile, Caddy's argv, the status file."""

    def __init__(self, stdout, caddyfile, caddy_args, status):
        self.stdout = stdout
        self.caddyfile = caddyfile
        self.caddy_args = caddy_args
        self.status = status


def run_gateway(domain, busy=False, port='7777', host='vm', dns=None, name=None):
    work = Path(tempfile.mkdtemp(prefix='gw-'))
    bin_dir = work / 'bin'
    bin_dir.mkdir()
    (work / 'config').mkdir()
    tcp_table = work / 'tcp'
    row = PORT_443_TAKEN if busy else PORT_443_FREE
    tcp_table.write_text('  sl  local_address rem_address   st\n' + row + '\n')

    dns_cases = ''.join(f'  {key}) echo "{addr} {key}";;\n' for key, addr in (dns or {}).items())
    write_stub(bin_dir, 'nc', 'exit 1\n')
    write_stub(bin_dir, 'caddy', f'echo CADDY "$@" > {work}/caddy.log\n')
    # A sleep that exits at once lets the idle loops finish instead of hanging.
    write_stub(bin_dir, 'sleep', 'exit 9\n')
    # The hostname and DNS answers the gateway would see on the VPS (uts: host plus getent).
    write_stub(bin_dir, 'hostname', f'echo {host}\n')
    write_stub(bin_dir, 'getent', f'case "$2" in\n{dns_cases}  *) exit 2;;\nesac\n')

    caddyfile_path = work / 'config' / 'Caddyfile'
    patched = (
        entry_script.replace('/proc/net/tcp6', str(work / 'none'))
        .replace('/proc/net/tcp', str(tcp_table))
        .replace('/config/Caddyfile', str(caddyfile_path))
        .replace('/status', str(work / 'status'))
    )
    patched = patched.replace('while :; do sleep 3600; done', 'sleep 3600; exit 0')
    patched = patched.replace('sleep 600', 'sleep 600; exit 0')

    env = dict(os.environ)
    env['PATH'] = f'{bin_dir}:' + os.environ.get('PATH', '')
    env['NAOTA_HOST_PORT'] = port
    if domain is not None:
        env['DOMAIN_NAME'] = domain
    if name is not None:
        env['NAOTA_NAME'] = name
    proc = subprocess.run(
        [SHELL, '-c', patched], env=env, capture_output=True, text=True, timeout=20
    )
    return GatewayRun(
        proc.stdout,
        read_if_present(caddyfile_path),
        read_if_present(work / 'caddy.log'),
        read_if_present(work / 'status' / 'gateway.txt'),
    )


VPS = 'srv1234567.hstgr.cloud'
VPS_PAIR = f'naota.{VPS}, {VPS} {{'


def check_with_domain():
    res = run_gateway(None)
    check(
        'unset DOMAIN_NAME: stays idle and explains how to reach Naota',
        'DOMAIN_NAME chua dat' in res.stdout and not res.caddy_args,
        res.stdout,
    )
    res = run_gateway('localhost')
    check(
        'DOMAIN_NAME=localhost, the default value: stays idle',
        'DOMAIN_NAME chua dat' in res.stdout and not res.caddy_args,
    )
    res = run_gateway('bad domain;rm')
    check(
        'a DOMAIN_NAME with unsafe characters is kept out of the Caddyfile',
        'khong hop le' in res.stdout and not res.caddyfile and not res.caddy_args,
        res.stdout,
    )
    res = run_gateway('naota.srv1.hstgr.cloud', busy=True)
    check(
        'another proxy owns 80/443: stays idle and names Traefik',
        'Traefik' in res.stdout and not res.caddy_args,
        res.stdout,
    )
    check(
        'that busy state and the name are written to the status file',
        res.status == 'state=busy\nnames=naota.srv1.hstgr.cloud\n',
        res.status,
    )
    res = run_gateway('naota.srv1.hstgr.cloud', port='7778')
    check(
        'free ports: the Caddyfile maps DOMAIN_NAME to the host port of this instance',
        res.caddyfile.strip() == 'naota.srv1.hstgr.cloud {\n\treverse_proxy 127.0.0.1:7778\n}',
        repr(res.caddyfile),
    )
    check(
        'free ports: Caddy is launched with that file',
        'run --config' in res.caddy_args and '--adapter caddyfile' in res.caddy_args,
        res.caddy_args,
    )
    check(
        'while serving, the status file lists the name',
        res.status == 'state=serving\nnames=naota.srv1.hstgr.cloud\n',
        res.status,
    )
    check('while serving, the log points at the firewall', 'Tuong lua' in res.stdout, res.stdout)


def check_vps_link():
    # With no DOMAIN_NAME the gateway falls back to the VPS link and serves both naota.<vps> and
    # <vps> without asking DNS. On Ubuntu 26 getent answered from /etc/hosts (hostname mapped to
    # 127.0.1.1), picked a name other than the one Naota checked, and the site stayed on plain IP.
    res = run_gateway(None, host=VPS, dns={VPS: '127.0.1.1'})
    check(
        'unset DOMAIN_NAME: Caddy serves naota.<vps> and <vps>, whatever /etc/hosts says',
        res.caddyfile.startswith(VPS_PAIR) and 'run --config' in res.caddy_args,
        (res.stdout, res.caddyfile),
    )
    check(
        'the status file names both, naota.<vps> first',
        res.status == f'state=serving\nnames=naota.{VPS} {VPS}\n',
        res.status,
    )
    res = run_gateway('localhost', host=VPS)
    check(
        'DOMAIN_NAME=localhost behaves like an unset one',
        res.caddyfile.startswith(VPS_PAIR),
        (res.stdout, res.caddyfile),
    )
    res = run_gateway(None, host='SRV1234567')
    check(
        'a bare srv<id> hostname is lower-cased and gets .hstgr.cloud',
        res.caddyfile.startswith(VPS_PAIR),
        (res.stdout, res.caddyfile),
    )
    res = run_gateway(None, host=VPS, name='naota-shop')
    check(
        'a second instance claims only its own sub-name, not the bare VPS name',
        res.caddyfile.startswith(f'naota-shop.{VPS} {{'),
        (res.stdout, res.caddyfile),
    )
    res = run_gateway(None, host=VPS, busy=True)
    check(
        'Traefik on 80/443: idle even when a VPS name is known',
        not res.caddy_args and 'Traefik' in res.stdout,
        res.stdout,
    )
    check(
        'Traefik on 80/443: the status reads busy',
        res.status.startswith('state=busy\n'),
        res.status,
    )
    res = run_gateway(None, host='my-laptop')
    check(
        'a hostname that is not Hostinger: idle',
        not res.caddy_args and 'DOMAIN_NAME chua dat' in res.stdout,
        res.stdout,
    )
    check('when idle the status file says so', res.status == 'state=idle\nnames=\n', res.status)


if SHELL:
    check_with_domain()
    check_vps_link()
    check('the gateway sees the VPS hostname (uts: host)', gateway.get('uts') == 'host')
    check(
        'status volume: written by the gateway, mounted read-only in naota',
        'gateway-status:/status' in gateway_volumes
        and 'gateway-status:/gateway:ro' in (naota_service.get('volumes') or [])
        and 'gateway-status' in top_volumes,
    )
else:
    print('skip script run (no sh)')

for rel_path in ('docker-compose.hostinger.yml', 'tests/python/test_hostinger_khong_traefik.py'):
    body = (ROOT / rel_path).read_text(encoding='utf-8')
    check('no em or en dash in ' + rel_path, chr(0x2014) not in body and chr(0x2013) not in body)

if failed_names:
    print(f'\n{len(failed_names)} FAIL')
    sys.exit(1)
print('\nPASS')
