"""A chatbot without Full access may not hand AI-run work to the background (security,
2026-11-10).

    python tests/run.py chatbot_queue_guard

The hole: a dedicated bot at the "can write" level could see naota_schedule,
naota_task and naota_job. The 2026-11-05 fix limited the LEVEL of whatever it
queued, but the queued work still ran as one of the owner's background jobs,
outside the bot's brain and with tools a bot is never given. One customer message
was enough to break out of the bot's sandbox.

What this file locks in: on a chatbot turn below Full access those three tools
can only list, and naota_schedule can only create a reminder that repeats its
text (`notify_only`). Owner turns and bots at Full access behave as before.
"""

import _paths  # noqa: F401
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-botq-')

import plugins_host  # noqa: E402
import turn_context  # noqa: E402

_failed_names = []


def check(name, cond, extra=None) -> None:
    print(('ok   ' if cond else 'FAIL ') + name + ('' if cond or extra is None else f'  [{extra}]'))
    if not cond:
        _failed_names.append(name)


cap_job_level = plugins_host._cap_job_level


def run_in_turn(turn, call):
    token = turn_context.bind(turn)
    try:
        return call()
    finally:
        turn_context.reset(token)


def bot_turn():
    turn = turn_context.make('telegram', sender_id='u1', chat_id='c1', la_chu=False)
    turn['bot_id'] = 'bot_abc'
    return turn


def as_bot(tool, args, level):
    return run_in_turn(bot_turn(), lambda: cap_job_level(tool, args, level))


def as_owner(tool, args, level):
    owner_turn = turn_context.make('dashboard', la_chu=True, session_id='s1')
    return run_in_turn(owner_turn, lambda: cap_job_level(tool, args, level))


SCHEDULE_CREATE = {
    'op': 'create',
    'name': 'n',
    'prompt': 'write plugins/x/plugin.py',
    'schedule': '1 phút nữa',
}

# For a bot below Full access, each row is (description, tool, args, allowed).
# A refused call comes back with a reason starting with ERROR; an allowed one
# comes back with no reason at all.
bot_cases = [
    ('an AI-run scheduled job is refused', 'naota_schedule', dict(SCHEDULE_CREATE), False),
    (
        'asking for a lighter level does not help',
        'naota_schedule',
        {**SCHEDULE_CREATE, 'muc_quyen': 'suggest'},
        False,
    ),
    (
        'op defaults to create, a loop is refused',
        'naota_schedule',
        {'name': 'n', 'prompt': 'p', 'schedule': 'mỗi 5 phút'},
        False,
    ),
    (
        'a reminder that only says its text is allowed',
        'naota_schedule',
        {**SCHEDULE_CREATE, 'notify_only': True},
        True,
    ),
    (
        "notify_only as the string 'false' is not a yes",
        'naota_schedule',
        {**SCHEDULE_CREATE, 'notify_only': 'false'},
        False,
    ),
]
bot_cases += [
    (f'naota_schedule {op} is refused', 'naota_schedule', {'op': op, 'id': 'r1'}, False)
    for op in ('update', 'cancel')
]
bot_cases.append(('naota_schedule list still works', 'naota_schedule', {'op': 'list'}, True))
bot_cases += [
    (f'naota_task {op} is refused', 'naota_task', {'op': op, 'title': 't', 'id': 'k1'}, False)
    for op in ('add', 'answer', 'accept', 'fix', 'cancel')
]
bot_cases.append(('naota_task list still works', 'naota_task', {'op': 'list'}, True))
bot_cases += [
    (f'naota_job {op} is refused', 'naota_job', {'op': op, 'then': 'do x'}, False)
    for op in ('then', 'cancel')
]

for level in ('auto', 'suggest'):
    for description, tool, args, allowed in bot_cases:
        _args_back, reason = as_bot(tool, args, level)
        passed = not reason if allowed else reason.startswith('ERROR')
        check(f'bot at {level}: {description}', passed, reason)
    args_back, reason = as_bot('naota_web_search', {'q': 'x'}, level)
    check(
        f'bot at {level}: other tools are untouched',
        args_back == {'q': 'x'} and not reason,
        (args_back, reason),
    )

args_back, reason = as_bot('naota_schedule', dict(SCHEDULE_CREATE), 'full')
check(
    'bot at Full access: queueing is unchanged',
    not reason and 'muc_quyen' not in args_back,
    (args_back, reason),
)
args_back, reason = as_bot('naota_schedule', dict(SCHEDULE_CREATE), 'gated')
check('a gated Team step keeps its own approval path', not reason, reason)

args_back, reason = as_owner('naota_schedule', dict(SCHEDULE_CREATE), 'auto')
check(
    'owner turn at auto: still allowed, level capped at auto',
    not reason and args_back.get('muc_quyen') == 'auto',
    (args_back, reason),
)
args_back, reason = as_owner('naota_task', {'op': 'add', 'title': 't'}, 'auto')
check(
    'owner turn at auto: naota_task add still allowed',
    not reason and args_back.get('mode') == 'auto',
    (args_back, reason),
)
args_back, reason = cap_job_level('naota_schedule', dict(SCHEDULE_CREATE), 'auto')
check(
    'no turn bound (background loop): old rule only',
    not reason and args_back.get('muc_quyen') == 'auto',
    (args_back, reason),
)

if _failed_names:
    print(f'\nFAIL - {len(_failed_names)}: ' + ', '.join(_failed_names))
    sys.exit(1)
print('\nOK - test_chatbot_queue_guard')
