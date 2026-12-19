"""When Claude Code times out while starting, the message must give the real limit and the real
cause.

    python tests/run.py claude_startup_diagnosis

No network and no engine is spawned.

The case (a customer bot on a personal Zalo account): every reply died after exactly 5 minutes
with "Claude Code không khởi động xong trong trần cho phép ...". That message was wrong in two
ways, both covered here:

  1. It said "trần cho phép" instead of "300s". `ap_tran_khoi_dong` sets the SDK environment
     variable itself on the first turn, so from the second turn on it finds the variable, assumes
     the USER set it, returns None, and the number disappears from the error.
  2. "almost always a data source (MCP)" was a guess. Naota never read what `claude` printed nor
     recorded whether `claude` reached the hub at all, so it could not tell "the hub is too slow"
     apart from "claude never got that far (login, network, update)".

The hub-side trace is in `hub_trace`; the diagnosis is in `claude_sdk_engine`.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import io
import os
import re
import sys
import time

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


import claude_sdk_engine as eng  # noqa: E402
import hub_trace  # noqa: E402
import mcp_hub  # noqa: E402

INIT_TIMEOUT = Exception('Control request timeout: initialize')
# The dashboard card truncates last_error at 160 characters (dashboard/chatbots.js), so the
# verdict must fall inside that window or the owner never sees it.
VISIBLE_CHARS = 160


def clear_limit_env():
    for name in ('NAOTA_CLAUDE_INIT_TIMEOUT', 'CLAUDE_CODE_STREAM_CLOSE_TIMEOUT'):
        os.environ.pop(name, None)


def hub_summary(called=True, init_s=None, list_s=None, pending=None, pending_s=0.0):
    return dict(called=called, init_s=init_s, list_s=list_s, pending=pending, pending_s=pending_s)


def diagnosis(hub=None, attached=True, stderr=None):
    return {'hub_attached': attached, 'hub': hub or hub_summary(), 'stderr': stderr or []}


def explain(diag=None):
    return eng.loi_de_hieu(INIT_TIMEOUT, 300.0, diag)


def visible(message):
    return message[:VISIBLE_CHARS]


# 1. The number survives into the second turn.
clear_limit_env()
first_turn_limit = eng.ap_tran_khoi_dong()
second_turn_limit = eng.ap_tran_khoi_dong()  # what the second chat turn actually receives
check('first turn reports 300s', first_turn_limit == 300.0)
check(
    'second turn returns None (env already there) - the trigger of the bug',
    second_turn_limit is None,
)
second_turn_message = eng.loi_de_hieu(INIT_TIMEOUT, second_turn_limit)
check('second turn error still names 300s', '300s' in second_turn_message)
check(
    "second turn error no longer says 'trần cho phép'", 'trần cho phép' not in second_turn_message
)

clear_limit_env()
os.environ['CLAUDE_CODE_STREAM_CLOSE_TIMEOUT'] = '123000'  # the user set the SDK variable
check(
    'a user-set SDK limit is named too (123s)',
    '123s' in eng.loi_de_hieu(INIT_TIMEOUT, eng.ap_tran_khoi_dong()),
)
clear_limit_env()
check(
    "nothing known at all still reads fine, never 'None'",
    'None' not in eng.loi_de_hieu(INIT_TIMEOUT),
)

# 2. hub_trace: did claude reach the hub, and how long did it take?
turn_start = time.time()
check('tools/call is not tracked', hub_trace.begin('tools/call') is None)
check('nothing recorded yet -> not called', hub_trace.since(turn_start)['called'] is False)

init_event = hub_trace.begin('initialize')
hub_trace.end(init_event)
list_event = hub_trace.begin('tools/list')
summary = hub_trace.since(turn_start)
check('initialize recorded with a duration', summary['called'] and summary['init_s'] is not None)
check(
    'tools/list still running is reported as pending',
    summary['list_s'] is None and summary['pending'] == 'tools/list',
)
hub_trace.end(list_event)
summary = hub_trace.since(turn_start)
check(
    'finished tools/list gets its duration, nothing pending',
    summary['list_s'] is not None and summary['pending'] is None,
)
check(
    'requests older than the turn start are ignored',
    hub_trace.since(time.time() + 1)['called'] is False,
)

# The real hub entry point feeds the trace.
hub_call_start = time.time()
initialize_request = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}}
asyncio.run(mcp_hub._handle_one_traced(initialize_request, 'full'))
check('mcp_hub records an initialize request', hub_trace.since(hub_call_start)['called'])
hub_src = (SERVER / 'mcp_hub.py').read_text(encoding='utf-8')
jsonrpc_body = hub_src.split('async def tra_loi_jsonrpc')[1].split('# ====')[0]
check(
    'tra_loi_jsonrpc goes through the traced handler only',
    '_handle_one_traced(' in jsonrpc_body and 'await _handle_one(' not in jsonrpc_body,
)

# 3. The message names the culprit, verdict first.
never_reached = explain(diagnosis(hub_summary(called=False)))
check(
    'never reached the hub: says so inside the visible window',
    'chưa hề gọi' in visible(never_reached),
)
check(
    'never reached the hub: does NOT send the owner to switch off MCP sources',
    'tắt nó đi' not in never_reached and 'trang Kết nối' not in never_reached,
)
check('never reached the hub: points at the login (Models page)', 'Models' in never_reached)

hub_slow = explain(diagnosis(hub_summary(init_s=0.1, list_s=140.0)))
check(
    'hub answered after 140s: verdict in the visible window, with the number',
    'trả quá chậm' in visible(hub_slow) and '140s' in hub_slow,
)
check(
    'hub slow: the MCP advice (Connections page, Check) is back',
    'trang Kết nối' in hub_slow and 'NAOTA_CLAUDE_INIT_TIMEOUT' in hub_slow,
)

hub_silent = explain(diagnosis(hub_summary(init_s=0.1, pending='tools/list', pending_s=290.0)))
check('hub never answered: says it did not answer', 'chưa trả lời' in visible(hub_silent))
check('hub never answered: MCP advice present', 'trang Kết nối' in hub_silent)

hub_fast = explain(diagnosis(hub_summary(init_s=0.1, list_s=2.0)))
check(
    'hub answered fast: says it is fine, with the number',
    'trả lời bình thường' in visible(hub_fast) and '2s' in hub_fast,
)
check('hub answered fast: does NOT blame MCP sources', 'trang Kết nối' not in hub_fast)
check(
    'hub answered fast: raising the limit is not suggested',
    'NAOTA_CLAUDE_INIT_TIMEOUT' not in hub_fast,
)

no_hub = explain(diagnosis(attached=False))
check('no hub in this run: says so', 'không đấu' in visible(no_hub))

with_stderr = explain(
    diagnosis(hub_summary(called=False), stderr=['x' * 500, 'Error: not logged in'])
)
check('what claude printed is shown', 'Error: not logged in' in with_stderr)
check('an over-long stderr line is cut', 'x' * 200 not in with_stderr)
check('the whole message stays short enough to read', len(with_stderr) < 800)

all_messages = {
    'never': never_reached,
    'slow': hub_slow,
    'pending': hub_silent,
    'fast': hub_fast,
    'no hub': no_hub,
    'stderr': with_stderr,
}
for name, message in all_messages.items():
    check(
        f"'{name}' message has no em/en dash", '\u2014' not in message and '\u2013' not in message
    )
    check(
        f"'{name}' message no longer claims 'gần như luôn là do nguồn dữ liệu'",
        'Gần như luôn' not in message,
    )

check(
    'no diagnosis at all keeps the old generic hint (nothing to base a verdict on)',
    'trang Kết nối' in explain(),
)

# 4. The engine collects stderr, builds the diagnosis and hands it over.
engine = eng.ClaudeSDK(tag='t')
echoed = io.StringIO()
with contextlib.redirect_stderr(echoed):
    engine._on_stderr('hello from claude\n')
check('stderr line is kept in the tail', engine._stderr_tail[-1] == 'hello from claude')
check('stderr line is still echoed to the server log', 'hello from claude' in echoed.getvalue())
for i in range(100):
    with contextlib.redirect_stderr(io.StringIO()):
        engine._on_stderr(f'line {i}')
check('the tail is bounded', len(engine._stderr_tail) <= 40)

fresh_engine = eng.ClaudeSDK(tag='t')
diagnosis_start = time.time()
hub_trace.end(hub_trace.begin('initialize'))
fresh_engine._stderr_tail.append('boom')
built = fresh_engine._startup_diagnosis(diagnosis_start)
check('diagnosis carries the hub summary', built['hub']['called'] is True)
check('diagnosis carries the stderr tail', built['stderr'] == ['boom'])

engine_src = (SERVER / 'claude_sdk_engine.py').read_text(encoding='utf-8')
query_src = engine_src.split('async def query')[1]
check(
    'query() asks for the diagnosis only on the initialize timeout',
    'Control request timeout: initialize' in query_src and '_startup_diagnosis(' in query_src,
)
check(
    'query() hands the diagnosis to loi_de_hieu',
    re.search(r'loi_de_hieu\(exc, init_limit, \w+\)', query_src) is not None,
)
check('query() writes the full detail to the server log', '[claude init timeout]' in query_src)
check('options register the stderr collector', "kw['stderr'] = self._on_stderr" in engine_src)


if failures:
    print(f'\nFAIL - test_claude_startup_diagnosis: {len(failures)} lỗi: {failures}')
    sys.exit(1)
print('\nOK - test_claude_startup_diagnosis: tất cả pass')
