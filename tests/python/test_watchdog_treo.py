"""The hang watchdog must tell "still loading context" apart from "really stuck".

    python tests/run.py watchdog_treo

No pytest, no network, no engine process.

Where this came from: a user with a long chat kept getting "Claude không phản hồi 180s - đã dừng
để tránh treo server".

The watchdog had two caps: 180s while the model is silent and 3600s while a tool runs (a render
or build can be quiet for an hour and still be fine). It missed a third case: the silence BEFORE
the first word. The longer the chat, the longer that first wait (the whole context is reloaded,
the model thinks before writing, the SDK may compact history), so long chats hit 180s and were
killed for nothing.

This file keeps the three caps separate in BOTH engines, and also pins the message text: the user
has to be told to open a new chat, not just to edit an environment variable they cannot find.

Later the 180s default was DROPPED entirely. Real case: asked to "design a .md file", Naota said
it would write it and was cut off at second 180. The measurement was wrong, not the number: the
SDK only emits a message when the model closes a block, so while it thinks at high effort or
composes a long Write payload the channel is fully silent though everything works. Both silence
caps now default to NO LIMIT; the tool cap stays because it watches a child process that is
really alive.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import re
import sys

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


def server_source(name):
    return (SERVER / name).read_text(encoding='utf-8')


def default_pattern(var, value):
    return rf'{var}[\'"]\s*,\s*[\'"]{value}[\'"]'


def default_of(source, var):
    """The numeric default given next to `var` in source, or -1 when it cannot be found."""
    found = re.search(default_pattern(var, r'([\d.]+)'), source)
    return float(found.group(1)) if found else -1


SDK = server_source('claude_sdk_engine.py')
CLI = server_source('claude_cli.py')
ENGINES = (('engine Claude SDK', SDK), ('engine Codex CLI', CLI))

# ---- each of the three caps exists and is read from the environment ----
# claude_sdk_engine.py is kept byte for byte, so its source still says "3600" for the tool cap;
# main.py sets the real default (0, no cap) before any engine starts. See the section after next.
TOOL_DEFAULTS = {'engine Claude SDK': '3600', 'engine Codex CLI': '0'}
for label, source in ENGINES:
    caps = (
        ('NAOTA_CLAUDE_IDLE_TIMEOUT', '0'),
        ('NAOTA_CLAUDE_TOOL_TIMEOUT', TOOL_DEFAULTS[label]),
        ('NAOTA_CLAUDE_FIRST_TIMEOUT', '0'),
    )
    for var, value in caps:
        check(
            f'{label}: reads {var} with default {value}',
            re.search(default_pattern(var, value), source) is not None,
        )

# ---- "0 means no limit" has to be real behaviour, not just a number in the code ----
from claude_sdk_engine import tran_watchdog  # noqa: E402

PROBE = 'NAOTA_TEST_TRAN'
for raw in ('0', '-1', '0.0'):
    os.environ[PROBE] = raw
    check(f"'{raw}' means no limit (None)", tran_watchdog(PROBE, '180') is None)
os.environ[PROBE] = '45'
check('a positive number is kept as the cap', tran_watchdog(PROBE, '180') == 45.0)
os.environ[PROBE] = 'linh tinh'
check(
    'garbage falls back to the default instead of crashing the turn',
    tran_watchdog(PROBE, '180') == 180.0,
)
os.environ.pop(PROBE, None)
check(
    'unset variable uses the default passed in',
    tran_watchdog(PROBE, '0') is None and tran_watchdog(PROBE, '3600') == 3600.0,
)

# ---- both SILENCE caps default to off, the TOOL cap does not ----
for label, source in ENGINES:
    check(
        f'{label}: the mid-turn silence cap has no limit by default',
        default_of(source, 'NAOTA_CLAUDE_IDLE_TIMEOUT') == 0,
    )
    check(
        f'{label}: the first-word cap has no limit by default',
        default_of(source, 'NAOTA_CLAUDE_FIRST_TIMEOUT') == 0,
    )

# The tool cap is off by default as well, on every engine path.
MAIN = server_source('main.py')
TOOL_DEFAULT_LINE = 'os.environ.setdefault("NAOTA_CLAUDE_TOOL_TIMEOUT", "0")'
check(
    'main.py: the tool cap defaults to no limit before any engine runs',
    TOOL_DEFAULT_LINE in MAIN and MAIN.index(TOOL_DEFAULT_LINE) < MAIN.index('import claude_warm'),
)
for name in ('claude_warm.py', 'codex_steer.py'):
    check(
        f'{name}: tool cap default is 0 (no limit)',
        default_of(server_source(name), 'NAOTA_CLAUDE_TOOL_TIMEOUT') == 0,
    )

# ---- cap and REASON are fixed together; deriving the reason at timeout did int(None) ----
query_body = SDK.split('async def query')[1]
check('SDK: the cap and its reason are set in the same branch', 'limit, reason' in query_body)
check(
    'SDK: the message is picked from the stored reason, not worked out afterwards',
    "reason == 'wall'" in query_body and "reason == 'tool'" in query_body,
)
cli_watchdog = CLI.split('def _watchdog(p):')[1].split('threading.Thread')[0]
check(
    'CLI: a disabled cap (None) is skipped rather than compared',
    'if limit and time.time()' in cli_watchdog,
)

# ---- the "first output seen" flag really flips when data arrives ----
# Without the flip every silence would use the long cap and the watchdog would do nothing.
query_body = SDK.split('async def query')[1]
check('SDK: keeps a flag for the first event', 'got_first' in query_body)
check('SDK: the flag starts False', 'got_first = False' in query_body)
check('SDK: the flag turns True once a message comes in', 'got_first = True' in query_body)
check(
    'SDK: the cap depends on the flag, not a fixed IDLE',
    'limit, reason = limits.idle' in query_body and 'limit, reason = limits.first' in query_body,
)

check('CLI: keeps a flag for the first line', "'dong_dau'" in CLI)
check('CLI: the flag starts False', "seen = {'dong_dau': False}" in CLI)
check('CLI: the flag turns True in the stdout loop', "seen['dong_dau'] = True" in CLI)
check('CLI: the watchdog picks the cap from the flag', "seen['dong_dau']" in cli_watchdog)
check(
    'CLI: the tool cap still wins while a tool is running',
    "busy['n'] > 0" in cli_watchdog and 'TOOL_IDLE' in cli_watchdog,
)

# ---- the message offers a way out an ordinary user can take ----
for label, source in ENGINES:
    check(f'{label}: the first-word message says to open a new chat', 'Mở hội thoại mới' in source)
    check(
        f'{label}: the message explains why (long chat, context reload)',
        'hội thoại đã rất dài' in source,
    )
    check(
        f'{label}: the environment variable is still named for those who tune it',
        'NAOTA_CLAUDE_FIRST_TIMEOUT' in source,
    )

# ---- the messages differ, so each failure can still be told apart ----
for label, source in ENGINES:
    check(f'{label}: the mid-turn message is not the first-word one', 'rồi im' in source)

# ---- house rule: no long dashes ----
STOP_MESSAGE = r'"[^"]*đã dừng để tránh treo[^"]*"' r"|'[^']*đã dừng để tránh treo[^']*'"
for label, source in ENGINES:
    messages = ''.join(re.findall(STOP_MESSAGE, source))
    check(
        f'{label}: the stop message has no em or en dash',
        '\u2014' not in messages and '\u2013' not in messages,
    )

if failures:
    print(f'\nFAIL - test_watchdog_treo: {len(failures)} lỗi: {failures}')
    sys.exit(1)
print('\nOK - test_watchdog_treo: tất cả pass')
