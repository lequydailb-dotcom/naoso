"""Prewarming a Codex app-server must replace only the turn header, never the hub Bearer.

    python tests/run.py codex_prewarm_hub_auth

What went wrong: `codex_steer._recipe` searched argv for the lane argument using just the
prefix `mcp_servers.naota.http_headers.`. In the flattened hub profile the entry
`...http_headers.Authorization="Bearer <hub token>"` comes before the turn key, so it was
the Bearer that got swapped for the lane key. Each prewarmed process was then refused (401)
by /hub/mcp and the following chat turn ran with no Naota tools at all.

Checked without a Codex binary or network:
  1. argv made from a real hub profile, a vault override and a turn key: after prewarm,
     `Authorization`, `X-Naota-Mode` and `X-Naota-Vault` are untouched and only the
     `X-Naota-Turn` argument holds the new lane key.
  2. argv without a turn key (hub turn disabled): no lane, argv exactly as given.
"""

import _paths  # noqa: F401
import asyncio
import os
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-codex-prewarm-'))

import codex_steer  # noqa: E402
import turn_context  # noqa: E402

fails = []

HUB_PROFILE_TOML = (
    '[mcp_servers.naota]\n'
    'url = "http://127.0.0.1:7777/hub/mcp"\n'
    'startup_timeout_sec = 20\n'
    '[mcp_servers.naota.http_headers]\n'
    '"Authorization" = "Bearer HUB-TOKEN"\n'
    '"X-Naota-Mode" = "full"\n'
)
VAULT_OVERRIDE = 'mcp_servers.naota.http_headers.X-Naota-Vault="/brains/Test"'
LAST_TURN_OVERRIDE = f'{turn_context.CODEX_HEADER_KEY}="turn-key-of-the-last-turn"'


def check(name, cond, extra='') -> None:
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        fails.append(name)


class _FakeCli:
    cwd = tempfile.mkdtemp(prefix='naota-codex-prewarm-cwd-')
    tag = 'chat-test'
    sandbox = 'workspace-write'
    model = ''
    instructions = ''


class _SpawnIntercepted(Exception):
    pass


def _argv_of_prewarm(args):
    """Run the prewarm opener with spawning cut off; return the argv it tried, or None."""
    captured = {}

    def intercept(argv, cwd, acct_home, tag='') -> None:
        captured['argv'] = list(argv)
        raise _SpawnIntercepted()

    real_spawn = codex_steer._spawn
    codex_steer._spawn = intercept
    try:
        opener = codex_steer._recipe(_FakeCli(), args, None, 'thread-1')
        try:
            asyncio.run(opener())
        except _SpawnIntercepted:
            pass
    finally:
        codex_steer._spawn = real_spawn
    return captured.get('argv')


def _app_server_argv(overrides):
    argv = ['codex']
    for override in overrides:
        argv.extend(['-c', override])
    argv.append('app-server')
    return argv


codex_home = Path(tempfile.mkdtemp(prefix='naota-codex-prewarm-home-'))
(codex_home / 'naota.config.toml').write_text(HUB_PROFILE_TOML, encoding='utf-8')
profile = codex_steer.profile_overrides('naota', codex_home)
bearer_override = next(
    (override for override in profile if '.http_headers.Authorization=' in override), None
)
check('the flattened profile carries the hub Bearer', bearer_override is not None, profile)

# Case 1: hub profile + vault + the previous turn's key.
original_argv = _app_server_argv(profile + [VAULT_OVERRIDE, LAST_TURN_OVERRIDE])
prewarm_argv = _argv_of_prewarm(original_argv)
check('1. the prewarm starts a process', prewarm_argv is not None)
prewarm_argv = prewarm_argv or []
check('1. the hub Bearer survives the prewarm', bearer_override in prewarm_argv, prewarm_argv)
check(
    '1. the hub mode header survives',
    any(item.endswith('X-Naota-Mode="full"') for item in prewarm_argv),
    prewarm_argv,
)
check('1. the vault header survives', VAULT_OVERRIDE in prewarm_argv, prewarm_argv)
turn_headers = [
    item for item in prewarm_argv if item.startswith(turn_context.CODEX_HEADER_KEY + '=')
]
check('1. exactly one turn header', len(turn_headers) == 1, turn_headers)
check(
    '1. the turn header carries a fresh lane key',
    turn_headers and turn_headers[0] != LAST_TURN_OVERRIDE,
    turn_headers,
)
check(
    '1. argv keeps its length (one swap, nothing dropped)',
    len(prewarm_argv) == len(original_argv),
    (len(prewarm_argv), len(original_argv)),
)

# Case 2: no turn key in argv, so there is nothing to swap.
argv_without_turn = _app_server_argv(profile + [VAULT_OVERRIDE])
untouched_argv = _argv_of_prewarm(argv_without_turn) or []
check(
    '2. without a turn key the argv is unchanged',
    untouched_argv == argv_without_turn,
    untouched_argv,
)

if fails:
    raise SystemExit(f'{len(fails)} check(s) failed: {fails}')
print('all ok')
