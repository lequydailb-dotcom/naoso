"""A Codex job in the background reaches the hub with the permission level of that job.

    python tests/run.py codex_hub_mode      (offline, works without a codex binary)

Chat is meant to use the shared Codex profile, and that profile sends `X-Naota-Mode: full`.
Before this fix a reminder, loop or Kanban job configured as suggest or auto still got hub
tools at full when it ran on Codex, although Grok and Antigravity already passed the job level.
`aux_engine._build_codex` now adds a `-c` override for that one process, pinned the same way
as the brain header.
"""

import _paths  # noqa: F401
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

SCRATCH = Path(tempfile.mkdtemp(prefix='naota-codex-mode-'))
(SCRATCH / 'state').mkdir(parents=True, exist_ok=True)
os.environ['NAOTA_STATE_DIR'] = str(SCRATCH / 'state')
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

import aux_engine  # noqa: E402
import config as cfgmod  # noqa: E402
import mcp_hub  # noqa: E402

# Overrides are only added when the `naota` entry of the profile is the hub, meaning the hub is
# on and the profile exists; anything else would leave Codex a half entry it will not load.
cfgmod.read_settings = lambda: {'mcp': {'hub': True}}

LEVELS = ('suggest', 'auto', 'full')
failures = []


def check(label, passed, shown=''):
    tail = f'  [{shown}]' if shown and not passed else ''
    print(f'{"ok   " if passed else "FAIL "}{label}{tail}')
    if not passed:
        failures.append(label)


def profile_name():
    return 'naota-test'


def expected(level):
    return f'{mcp_hub.CODEX_MODE_KEY}="{level}"'


def level_flags(config_items):
    return [item for item in config_items if str(item).startswith(f'{mcp_hub.CODEX_MODE_KEY}=')]


def background_engine(naota_mode='full'):
    return SimpleNamespace(
        cwd=str(SCRATCH),
        naota_vault=str(SCRATCH),
        naota_mode=naota_mode,
        tag='dispatch:t1',
        system_prompt='',
    )


def build(spec, engine, level, tag):
    return aux_engine._build_codex(spec, engine, level, tag, profile_name).extra_config


for level in LEVELS:
    flags = level_flags(
        build({'provider': 'codex', 'model': ''}, background_engine(), level, 'dispatch:t1')
    )
    check(f'CANARY: a job at {level} sends X-Naota-Mode={level}', flags == [expected(level)], flags)

config_items = build({'provider': 'codex'}, background_engine(naota_mode='auto'), None, 'reminder')
check(
    'with no level given, the naota_mode of the engine decides',
    level_flags(config_items) == [expected('auto')],
    config_items,
)

argv = []
for level in ('auto', 'suggest'):
    mcp_hub.dat_codex_mode(argv, level)
check('calling twice keeps only the latest value', level_flags(argv) == [expected('suggest')], argv)

argv = []
mcp_hub.dat_codex_mode(argv, 'weird')
check('a level nobody knows becomes the strictest one', argv == [expected('suggest')], argv)

dotted_key = argv[0].split('=', 1)[0]
check(
    'no quotes around the header name (Codex would keep them in a split key)',
    '"' not in dotted_key.split('.')[-1],
)

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('ALL PASS')
