"""A reminder or Kanban job running on a Codex background brain must call the hub WITH its
turn key.

    python tests/run.py codex_bg_turn_key

The bug: `aux_engine._build_codex` never enabled `hub_turn`, so the Codex process behind a
scheduled job reached the hub without `X-Naota-Turn`. The hub then bound nobody, and
`naota_team` op=dispatch refused with "không rõ ai đang giao việc (lượt không có danh tính)".
A 5 a.m. reminder to "wake the marketing team" failed that check and the team never ran.

Checked without a model or network:
  1. hub on + hub profile: the background Codex carries the key of the bound reminder turn,
     and that key resolves to a turn the team dispatch check accepts (kenh=reminder and
     kenh=kanban)
  2. hub off: no override (the profile has no hub entry, so an override would leave a
     broken half-entry)
  3. no profile: no override
  4. no bound turn: no override, so a job nobody scheduled still cannot dispatch
"""

import _paths  # noqa: F401
import contextlib
import os
import tempfile
from unittest.mock import patch

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-codex-bg-turn-'))

import aux_engine  # noqa: E402
import config as cfgmod  # noqa: E402
import team_dispatch  # noqa: E402
import turn_context  # noqa: E402

fails = []

TURN_PREFIX = turn_context.CODEX_HEADER_KEY + '='
HUB_ENTRY_PREFIX = 'mcp_servers.naota.'


def check(name, cond, extra='') -> None:
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        fails.append(name)


class _ReminderEngine:
    """The Claude engine a reminder creates before the Codex swap; only what
    `_build_codex` reads."""

    cwd = tempfile.mkdtemp(prefix='naota-codex-bg-cwd-')
    tag = 'reminder:r_test'
    system_prompt = 'x'
    naota_vault = cwd
    naota_mode = 'full'


def _overrides_starting(engine, prefix):
    return [arg for arg in engine._build_args() if str(arg).startswith(prefix)]


def _turn_overrides(engine):
    return _overrides_starting(engine, TURN_PREFIX)


def _build(hub=True, profile='naota-test'):
    profile_getter = (lambda: profile) if profile else None
    with patch.object(cfgmod, 'read_settings', lambda: {'mcp': {'hub': hub}}):
        return aux_engine._build_codex(
            {'provider': aux_engine.CODEX, 'model': ''},
            _ReminderEngine(),
            'full',
            _ReminderEngine.tag,
            profile_getter,
        )


@contextlib.contextmanager
def bound_turn(kenh, **details):
    token = turn_context.bind(turn_context.make(kenh, **details))
    try:
        yield
    finally:
        turn_context.reset(token)


def dispatch_verdict(turn):
    """True when the team dispatch check lets this caller through, else the refusal text."""
    try:
        team_dispatch.check_caller(turn)
    except team_dispatch.DispatchError as err:
        return str(err)
    return True


# 1. Hub on with a profile, for both kinds of scheduled work.
for kenh in ('reminder', 'kanban'):
    engine = _build()
    check(f'1 {kenh}: hub on + profile -> hub_turn on', engine.hub_turn is True)
    with bound_turn(kenh, chat_id='web:s1', job=f'{kenh}:x'):
        turn_args = _turn_overrides(engine)
        check(f'1 {kenh}: one turn override on the argv', len(turn_args) == 1, turn_args)
        turn_key = turn_args[0].split('=', 1)[1].strip('"') if turn_args else ''
        resolved = turn_context.resolve_key(turn_key)
        check(
            f"1 {kenh}: the key resolves to this job's turn",
            (resolved or {}).get('kenh') == kenh,
            resolved,
        )
        verdict = dispatch_verdict(resolved)
        check(f'1 {kenh}: team dispatch accepts the scheduled job', verdict is True, verdict)

# 2. Hub off.
engine = _build(hub=False)
with bound_turn('reminder', job='reminder:x'):
    check('2 hub off -> hub_turn off', engine.hub_turn is False)
    check('2 hub off -> no override', not _turn_overrides(engine))
    # Brain and level overrides alone would form a `naota` entry with headers but no url,
    # and Codex then rejects the entire config.
    stray_entries = _overrides_starting(engine, HUB_ENTRY_PREFIX)
    check(
        '2 hub off -> no mcp_servers.naota override at all (no half entry)',
        not stray_entries,
        stray_entries,
    )

# 3. No hub profile.
stray_entries = _overrides_starting(_build(profile=None), HUB_ENTRY_PREFIX)
check('3 no profile -> no mcp_servers.naota override at all', not stray_entries, stray_entries)
check(
    '1 hub on -> brain and level overrides still set',
    bool(_overrides_starting(_build(), 'mcp_servers.naota.http_headers.X-Naota-Mode=')),
)
engine = _build(profile=None)
with bound_turn('reminder', job='reminder:x'):
    check('3 no profile -> no override', not _turn_overrides(engine))

# 4. Nothing bound: no key to send, and an anonymous caller is still turned away.
check('4 no bound turn -> no override', not _turn_overrides(_build()))
check('4 no turn -> dispatch still refused', dispatch_verdict(None) is not True)

print('PASS' if not fails else f'FAIL {len(fails)}')
raise SystemExit(1 if fails else 0)
