"""Naota finds Muse Gateway where it really lives: its config.json and its saved port.

    python tests/run.py muse_gateway_config

Naota reads the gateway's config.json where the gateway really writes it: a Mac was looked up under ~/.config, and a
port moved with `muse serve --port` had to be typed by hand.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import sys
import tempfile
from pathlib import Path

fails = []


def check(name, cond, extra=''):
    print(
        ('ok   ' if cond else 'FAIL ')
        + name
        + (f'  {str(extra)[:300]}' if extra and not cond else '')
    )
    if not cond:
        fails.append(name)


for k in ('MUSE_GATEWAY_CONFIG', 'MUSE_DATA_DIR', 'MUSE_GATEWAY_URL', 'MUSE_ADMIN_KEY'):
    os.environ.pop(k, None)
import muse  # noqa: E402

# 1. Where the gateway's config.json is looked for (Go's os.UserConfigDir, plus the gateway's own MUSE_DATA_DIR).
real = sys.platform
home = Path.home()
try:
    sys.platform = 'darwin'
    check(
        'macOS: ~/Library/Application Support, where the gateway writes',
        muse.gateway_config_path()
        == home / 'Library' / 'Application Support' / 'MuseGateway' / 'config.json',
        muse.gateway_config_path(),
    )
    sys.platform = 'linux'
    os.environ['XDG_CONFIG_HOME'] = '/x/cfg'
    check(
        'Linux: $XDG_CONFIG_HOME',
        muse.gateway_config_path() == Path('/x/cfg/MuseGateway/config.json'),
    )
    os.environ.pop('XDG_CONFIG_HOME')
    check(
        'Linux: ~/.config otherwise',
        muse.gateway_config_path() == home / '.config' / 'MuseGateway' / 'config.json',
    )
    sys.platform = 'win32'
    os.environ['APPDATA'] = r'C:\Users\a\AppData\Roaming'
    check(
        'Windows: %APPDATA%',
        muse.gateway_config_path()
        == Path(r'C:\Users\a\AppData\Roaming') / 'MuseGateway' / 'config.json',
    )
    os.environ.pop('APPDATA')
finally:
    sys.platform = real
os.environ['MUSE_DATA_DIR'] = '/srv/muse'
check(
    "MUSE_DATA_DIR (the gateway's own variable) is honoured",
    muse.gateway_config_path() == Path('/srv/muse/config.json'),
)
os.environ['MUSE_GATEWAY_CONFIG'] = '/etc/muse.json'
check(
    'MUSE_GATEWAY_CONFIG names the file and wins',
    muse.gateway_config_path() == Path('/etc/muse.json'),
)
for k in ('MUSE_GATEWAY_CONFIG', 'MUSE_DATA_DIR'):
    os.environ.pop(k)

# 2. The address comes from the gateway's config.json when nothing else names it.
d = Path(tempfile.mkdtemp(prefix='naota-muse-guide-'))
os.environ['MUSE_GATEWAY_CONFIG'] = str(d / 'config.json')
check('no config: the default address', muse.base({}) == 'http://127.0.0.1:8080')
(d / 'config.json').write_text(
    json.dumps({'admin_key': 'k', 'host': '127.0.0.1', 'port': 8090}), encoding='utf-8'
)
check(
    'a port moved with `muse serve --port 8090` is found',
    muse.base({}) == 'http://127.0.0.1:8090',
    muse.base({}),
)
(d / 'config.json').write_text(
    json.dumps({'admin_key': 'k', 'host': '0.0.0.0', 'port': 9001}), encoding='utf-8'
)
check(
    'a gateway listening everywhere is reached on loopback',
    muse.base({}) == 'http://127.0.0.1:9001',
)
(d / 'config.json').write_text(json.dumps({'host': 'a b/c', 'port': 9001}), encoding='utf-8')
check('a host that is not a host name is ignored', muse.base({}) == 'http://127.0.0.1:8080')
(d / 'config.json').write_text(json.dumps({'port': 70000}), encoding='utf-8')
check('a port out of range is ignored', muse.base({}) == 'http://127.0.0.1:8080')
(d / 'config.json').write_text(json.dumps({'port': 8090}), encoding='utf-8')
check(
    'the address saved on the Models page still wins',
    muse.base({'muse_base': 'http://muse:8080'}) == 'http://muse:8080',
)
os.environ['MUSE_GATEWAY_URL'] = 'http://gw:7000'
check('MUSE_GATEWAY_URL wins over the config file', muse.base({}) == 'http://gw:7000')
os.environ.pop('MUSE_GATEWAY_URL')
os.environ.pop('MUSE_GATEWAY_CONFIG')

if fails:
    print(f'\nFAIL - test_muse_gateway_config: {len(fails)}')
    raise SystemExit(1)
print('\nOK - test_muse_gateway_config: all pass')
