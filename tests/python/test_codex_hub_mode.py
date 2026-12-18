"""A background Codex job talks to the hub at ITS OWN permission level.

    python tests/run.py codex_hub_mode      (no network, no codex binary needed)

The shared Codex profile carries `X-Naota-Mode: full`, which is right for chat. Until this change a
reminder, loop or Kanban job set to suggest or auto that ran on Codex still reached hub tools at
full through that profile, while Grok and Antigravity already received the job's level. Now
`aux_engine._build_codex` adds a per-process `-c` override, the same way the brain header is
pinned.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

WORK_DIR = Path(tempfile.mkdtemp(prefix='naota-codex-mode-'))
STATE_DIR = WORK_DIR / 'state'
os.environ['NAOTA_STATE_DIR'] = str(STATE_DIR)
STATE_DIR.mkdir(parents=True, exist_ok=True)
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import aux_engine  # noqa: E402
import config as cfgmod  # noqa: E402
import mcp_hub  # noqa: E402

# The overrides exist only when the profile's `naota` entry is the hub (hub on, profile written).
# Otherwise they would form half an entry that Codex refuses to load (see aux_engine._build_codex).
cfgmod.read_settings = lambda: {'mcp': {'hub': True}}


def hub_profile():
    return 'naota-test'


failures = []


def check(label, passed, actual=''):
    detail = f'  [{actual}]' if actual and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        failures.append(label)


def pinned(level):
    return f'{mcp_hub.CODEX_MODE_KEY}="{level}"'


def mode_overrides(extra_config):
    prefix = mcp_hub.CODEX_MODE_KEY + '='
    return [item for item in extra_config if str(item).startswith(prefix)]


def engine_settings(**overrides):
    fields = dict(
        cwd=str(WORK_DIR),
        tag='dispatch:t1',
        system_prompt='',
        naota_vault=str(WORK_DIR),
        naota_mode='full',
    )
    fields.update(overrides)
    return SimpleNamespace(**fields)


for level in ('suggest', 'auto', 'full'):
    codex = aux_engine._build_codex(
        {'provider': 'codex', 'model': ''}, engine_settings(), level, 'dispatch:t1', hub_profile
    )
    found = mode_overrides(codex.extra_config)
    check(f'CANARY: a {level} job pins X-Naota-Mode={level}', found == [pinned(level)], found)

codex = aux_engine._build_codex(
    {'provider': 'codex'}, engine_settings(naota_mode='auto'), None, 'reminder', hub_profile
)
check(
    "no explicit mode: the engine's own naota_mode is used",
    mode_overrides(codex.extra_config) == [pinned('auto')],
    codex.extra_config,
)

argv = []
mcp_hub.dat_codex_mode(argv, 'auto')
mcp_hub.dat_codex_mode(argv, 'suggest')
check(
    'a second call replaces the first (one value in argv)',
    mode_overrides(argv) == [pinned('suggest')],
    argv,
)

argv = []
mcp_hub.dat_codex_mode(argv, 'weird')
check('an unknown level falls back to the strictest', argv == [pinned('suggest')], argv)

header_key, _ = argv[0].split('=', 1)
check(
    'the header name has no quotes (Codex keeps quotes in split keys)',
    '"' not in header_key.split('.')[-1],
)

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('ALL PASS')
