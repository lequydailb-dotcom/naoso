"""Scheduled work on a Codex background brain must reach the hub carrying its turn key.

    python tests/run.py codex_bg_turn_key

Why it matters: `aux_engine._build_codex` used to leave `hub_turn` off, so the Codex process
behind a reminder or Kanban job called the hub with no `X-Naota-Turn` header. The hub could not
tell who was calling, and `naota_team` op=dispatch answered "không rõ ai đang giao việc (lượt
không có danh tính)". A 5 a.m. reminder meant to wake the marketing team was refused that way
and the team never started.

Covered here, offline and with no model:
  1. hub on with a profile: the Codex argv holds the key of the bound reminder or kanban turn,
     and the turn behind that key passes the team dispatch check;
  2. hub off: nothing is added, since the profile has no hub entry and a lone header override
     would leave Codex with a broken half entry;
  3. no profile: nothing is added;
  4. no bound turn: nothing is added, so a job that nobody scheduled still cannot dispatch.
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

failures = []

TURN_KEY_FLAG = f'{turn_context.CODEX_HEADER_KEY}='
HUB_OVERRIDE = 'mcp_servers.naota.'
LEVEL_HEADER = 'mcp_servers.naota.http_headers.X-Naota-Mode='


def check(label, passed, shown='') -> None:
    tail = f'  {str(shown)[:400]}' if shown and not passed else ''
    print(f'{"ok   " if passed else "FAIL "}{label}{tail}')
    if not passed:
        failures.append(label)


class _ReminderEngine:
    """Just the attributes `_build_codex` reads from the Claude engine a reminder starts with."""

    cwd = tempfile.mkdtemp(prefix='naota-codex-bg-cwd-')
    naota_vault = cwd
    naota_mode = 'full'
    tag = 'reminder:r_test'
    system_prompt = 'x'


def overrides(engine, prefix):
    return [arg for arg in engine._build_args() if str(arg).startswith(prefix)]


def turn_overrides(engine):
    return overrides(engine, TURN_KEY_FLAG)


def build_background_codex(hub=True, profile='naota-test'):
    settings = {'mcp': {'hub': hub}}
    profile_writer = (lambda: profile) if profile else None
    with patch.object(cfgmod, 'read_settings', lambda: settings):
        return aux_engine._build_codex(
            {'provider': aux_engine.CODEX, 'model': ''},
            _ReminderEngine(),
            'full',
            _ReminderEngine.tag,
            profile_writer,
        )


@contextlib.contextmanager
def bound_turn(kenh, **details):
    token = turn_context.bind(turn_context.make(kenh, **details))
    try:
        yield
    finally:
        turn_context.reset(token)


def dispatch_answer(turn):
    """True when the team dispatch check admits this turn, otherwise the refusal it raised."""
    try:
        team_dispatch.check_caller(turn)
    except team_dispatch.DispatchError as refusal:
        return str(refusal)
    return True


def key_from(flag):
    return flag.split('=', 1)[1].strip('"')


def check_scheduled_job(kenh):
    engine = build_background_codex()
    check(f'1 {kenh}: hub on with a profile turns hub_turn on', engine.hub_turn is True)
    with bound_turn(kenh, chat_id='web:s1', job=f'{kenh}:x'):
        flags = turn_overrides(engine)
        check(f'1 {kenh}: argv carries exactly one turn key', len(flags) == 1, flags)
        turn = turn_context.resolve_key(key_from(flags[0]) if flags else '')
        check(
            f'1 {kenh}: the key leads back to this job turn', (turn or {}).get('kenh') == kenh, turn
        )
        answer = dispatch_answer(turn)
        check(f'1 {kenh}: team dispatch lets the scheduled job through', answer is True, answer)


for kenh in ('reminder', 'kanban'):
    check_scheduled_job(kenh)

hub_off = build_background_codex(hub=False)
with bound_turn('reminder', job='reminder:x'):
    check('2 hub off: hub_turn stays off', hub_off.hub_turn is False)
    check('2 hub off: no turn key in argv', not turn_overrides(hub_off))
    # Brain and level headers without a url would make a `naota` entry Codex cannot load,
    # and then it throws away the whole config.
    leftovers = overrides(hub_off, HUB_OVERRIDE)
    check(
        '2 hub off: not a single mcp_servers.naota override (no half entry)',
        not leftovers,
        leftovers,
    )

leftovers = overrides(build_background_codex(profile=None), HUB_OVERRIDE)
check('3 no profile: not a single mcp_servers.naota override', not leftovers, leftovers)
check(
    '1 hub on: the brain and level headers are still there',
    bool(overrides(build_background_codex(), LEVEL_HEADER)),
)
no_profile = build_background_codex(profile=None)
with bound_turn('reminder', job='reminder:x'):
    check('3 no profile: no turn key in argv', not turn_overrides(no_profile))

# Nobody bound a turn: there is no key to send, and an anonymous caller is still refused.
check('4 no bound turn: no turn key in argv', not turn_overrides(build_background_codex()))
check('4 no turn at all: dispatch is still refused', dispatch_answer(None) is not True)

print(f'FAIL {len(failures)}' if failures else 'PASS')
raise SystemExit(1 if failures else 0)
