"""A prewarmed Codex app-server swaps only the turn header and leaves the hub Bearer alone.

    python tests/run.py codex_prewarm_hub_auth

The fault: `codex_steer._recipe` found the lane argument in argv by the bare prefix
`mcp_servers.naota.http_headers.`. In the flattened hub profile the
`...http_headers.Authorization="Bearer <hub token>"` entry sits ahead of the turn key, so the
Bearer was the item replaced by the lane key. /hub/mcp then answered 401 to every prewarmed
process, and the next chat turn had no Naota tools.

Checked with no Codex binary and no network:
  1. argv built from a real hub profile, a vault override and a turn key keeps
     `Authorization`, `X-Naota-Mode` and `X-Naota-Vault` as they were after the prewarm, and
     only the `X-Naota-Turn` item carries the new lane key;
  2. argv with no turn key (hub turn off) gets no lane and comes out exactly as it went in.
"""

import _paths  # noqa: F401
import asyncio
import contextlib
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-codex-prewarm-'))

import codex_steer  # noqa: E402
import turn_context  # noqa: E402

failures = []

PROFILE_LINES = (
    '[mcp_servers.naota]',
    'url = "http://127.0.0.1:7777/hub/mcp"',
    'startup_timeout_sec = 20',
    '[mcp_servers.naota.http_headers]',
    '"Authorization" = "Bearer HUB-TOKEN"',
    '"X-Naota-Mode" = "full"',
)
VAULT_HEADER = 'mcp_servers.naota.http_headers.X-Naota-Vault="/brains/Test"'
TURN_PREFIX = f'{turn_context.CODEX_HEADER_KEY}='
PREVIOUS_TURN = f'{TURN_PREFIX}"turn-key-of-the-last-turn"'


def check(label, passed, shown='') -> None:
    tail = f'  {str(shown)[:400]}' if shown and not passed else ''
    print(f'{"ok   " if passed else "FAIL "}{label}{tail}')
    if not passed:
        failures.append(label)


class _ChatCli:
    """The CodexCLI fields `_recipe` reads."""

    cwd = tempfile.mkdtemp(prefix='naota-codex-prewarm-cwd-')
    tag = 'chat-test'
    sandbox = 'workspace-write'
    model = ''
    instructions = ''


class _NoSpawn(Exception):
    """Raised in place of starting a process, once the argv has been recorded."""


def prewarm_argv(argv):
    """Run the prewarm opener with process start blocked; the argv it tried, or None."""
    attempted = []

    def record_and_stop(spawn_argv, cwd, acct_home, tag='') -> None:
        attempted.append(list(spawn_argv))
        raise _NoSpawn()

    with patch.object(codex_steer, '_spawn', record_and_stop):
        opener = codex_steer._recipe(_ChatCli(), argv, None, 'thread-1')
        with contextlib.suppress(_NoSpawn):
            asyncio.run(opener())
    return attempted[0] if attempted else None


def app_server_command(overrides):
    pairs = [part for item in overrides for part in ('-c', item)]
    return ['codex', *pairs, 'app-server']


home = Path(tempfile.mkdtemp(prefix='naota-codex-prewarm-home-'))
(home / 'naota.config.toml').write_text('\n'.join(PROFILE_LINES) + '\n', encoding='utf-8')
profile = codex_steer.profile_overrides('naota', home)
bearer = next((item for item in profile if '.http_headers.Authorization=' in item), None)
check('the flattened profile includes the hub Bearer', bearer is not None, profile)

# 1. Hub profile, a vault header and the key left by the previous turn.
before = app_server_command(profile + [VAULT_HEADER, PREVIOUS_TURN])
after = prewarm_argv(before)
check('1. prewarm does try to start a process', after is not None)
after = after or []
turn_items = [item for item in after if item.startswith(TURN_PREFIX)]
check('1. the hub Bearer is still there after prewarm', bearer in after, after)
check(
    '1. the hub mode header is still there',
    any(item.endswith('X-Naota-Mode="full"') for item in after),
    after,
)
check('1. the vault header is still there', VAULT_HEADER in after, after)
check('1. one turn header, no more', len(turn_items) == 1, turn_items)
check(
    '1. that turn header holds a new lane key',
    turn_items and turn_items[0] != PREVIOUS_TURN,
    turn_items,
)
check(
    '1. argv length is the same: one item swapped, none lost',
    len(after) == len(before),
    (len(after), len(before)),
)

# 2. No turn key in argv, so nothing gets swapped.
before = app_server_command(profile + [VAULT_HEADER])
after = prewarm_argv(before) or []
check('2. with no turn key argv comes back unchanged', after == before, after)

if failures:
    raise SystemExit(f'{len(failures)} check(s) failed: {failures}')
print('all ok')
