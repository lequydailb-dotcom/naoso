"""One slow MCP source must not kill a chat turn.

    python tests/run.py khoi_dong_cham

No pytest, no network, no engine is spawned.

The bug as seen: a long request to build two checkout pages on Webcake, a very long wait, and
then only these two lines on the dashboard:

    SDK engine: Exception: Control request timeout: initialize
    (không có nội dung trả về - thử lại hoặc đổi model)

The chain of causes, bottom up:
  1. `claude` must finish connecting EVERY MCP server before it accepts work.
  2. It connects to the Naota hub, which lists tools through `mcp_client.discover_resolved`.
  3. That function probed connections ONE BY ONE, each allowed the full transport timeout
     (http 60 s, stdio 90 s at init). Ten connectors meant minutes.
  4. The Agent SDK waits exactly 60 seconds for the `initialize` control request, then raises.
  5. Naota showed that raw English string to the user.

Three steps were wrong, so all three are locked here: parallel probing with a per source cap
(step 3), a longer startup wait (step 4), and an error that says what to do (step 5).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import re
import sys
import time

_fails = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        _fails.append(label)


import mcp_client  # noqa: E402
import claude_sdk_engine as eng  # noqa: E402

ONE_TOOL = [{'name': 't', 'description': 'd', 'inputSchema': {'type': 'object'}}]


def http_source(number):
    return {
        'id': f'c{number}',
        'url': f'http://127.0.0.1:9/{number}',
        'namespace': f'ns{number}',
        'label': f'nguồn {number}',
    }


def timed_discovery(sources):
    started = time.time()
    tools, route = asyncio.run(mcp_client.discover_resolved(sources))
    return tools, route, time.time() - started


# == 1. PARALLEL probing: total time follows the slowest source, not the sum ==
probed_keys = []

# How slow each source is and how many there are. Named so the ceiling below is derived from
# them instead of being a number typed by hand. The old 0.30 s left too little room: 0.30 s in
# parallel, 1.50 s in sequence, with the ceiling at 1.00 s, and a CI box a little slower than
# usual crossed it while the code was running in parallel exactly as designed (it happened).
CHAM_S, SOURCE_COUNT = 0.5, 5
TUAN_TU_S = CHAM_S * SOURCE_COUNT
TRAN_S = (CHAM_S + TUAN_TU_S) / 2


async def slow_list_tools(spec):
    probed_keys.append(spec.get('key'))
    await asyncio.sleep(CHAM_S)
    return ONE_TOOL


real_list_tools = mcp_client.pool.list_tools
mcp_client.pool.list_tools = slow_list_tools
try:
    tools, route, elapsed = timed_discovery([http_source(n) for n in range(SOURCE_COUNT)])
finally:
    mcp_client.pool.list_tools = real_list_tools

check(
    f'{SOURCE_COUNT} nguồn x {CHAM_S}s dò song song xong dưới {TRAN_S}s '
    f'(thật: {elapsed:.2f}s, tuần tự sẽ là ~{TUAN_TU_S}s)',
    elapsed < TRAN_S,
)
check('every one of the 5 sources still delivers its tool', len(tools) == 5)
check('each source is probed exactly once', sorted(probed_keys) == [f'c{n}' for n in range(5)])
# Results must keep the order of the connections: _mk_fn breaks name clashes with a suffix, so a
# different order renames tools between two probes and the model loses the tool it just saw.
check(
    'results follow the order of the connections',
    [tool['namespace'] for tool in tools] == [f'ns{n}' for n in range(5)],
)


# == 2. One hung source must NOT make the whole turn wait ==
TREO_S = 30.0


async def third_source_hangs(spec):
    if spec.get('key') == 'c2':
        await asyncio.sleep(TREO_S)
    return ONE_TOOL


invalidated = []
real_invalidate = mcp_client.pool.invalidate
mcp_client.pool.invalidate = lambda key: invalidated.append(key)
mcp_client.pool.list_tools = third_source_hangs
os.environ['NAOTA_MCP_DISCOVER_TIMEOUT'] = '0.4'
try:
    healthy_tools, _, hung_elapsed = timed_discovery([http_source(n) for n in range(5)])
finally:
    mcp_client.pool.list_tools = real_list_tools
    mcp_client.pool.invalidate = real_invalidate
    os.environ.pop('NAOTA_MCP_DISCOVER_TIMEOUT', None)

# The loose ceiling is on PURPOSE: what must be ruled out is "the round waited all of TREO_S",
# 30 seconds, so anything under a fifth of that settles it. Squeezing it to 1.5 s would catch no
# extra bug and only add a false red on a slow runner.
check(
    f'nguồn treo bị cắt đúng hạn, cả vòng xong dưới {TREO_S / 5}s (thật: {hung_elapsed:.2f}s)',
    hung_elapsed < TREO_S / 5,
)
check('the 4 healthy sources still list all their tools', len(healthy_tools) == 4)
check(
    'the hung source is left out of the tool list',
    all(tool['namespace'] != 'ns2' for tool in healthy_tools),
)
# Cancelling from outside cuts an NDJSON request in half: the stdio session still holds half an
# answer in its pipe, and reusing it stays out of step for good. It must be thrown away, not just
# skipped this round.
check('the cut source session is invalidated, not reused', invalidated == ['c2'])


# == 3. The per source cap comes from an environment variable ==
check('there is a cap by default (not infinite)', mcp_client.tran_dial() == 20.0)
for raw, expected in (('0', None), ('-5', None), ('7.5', 7.5), ('linh tinh', 20.0)):
    os.environ['NAOTA_MCP_DISCOVER_TIMEOUT'] = raw
    check(f"NAOTA_MCP_DISCOVER_TIMEOUT='{raw}' -> {expected}", mcp_client.tran_dial() == expected)
os.environ.pop('NAOTA_MCP_DISCOVER_TIMEOUT', None)


# == 4. The wait for `claude` to start: the SDK reads it only from env, with a hard 60 s floor ==
SDK_VARIABLE = 'CLAUDE_CODE_STREAM_CLOSE_TIMEOUT'


def clear_startup_env():
    os.environ.pop('NAOTA_CLAUDE_INIT_TIMEOUT', None)
    os.environ.pop(SDK_VARIABLE, None)


def startup_wait_with(naota_value=None, sdk_value=None):
    """Reset both variables, set the given ones, and apply the startup wait."""
    clear_startup_env()
    if naota_value is not None:
        os.environ['NAOTA_CLAUDE_INIT_TIMEOUT'] = naota_value
    if sdk_value is not None:
        os.environ[SDK_VARIABLE] = sdk_value
    return eng.ap_tran_khoi_dong()


check(
    'the default is raised to 300 s (the SDK 60 s is too short with many MCP servers)',
    startup_wait_with() == 300.0,
)
check('it writes the env the SDK reads, in milliseconds', os.environ.get(SDK_VARIABLE) == '300000')
check('the Naota variable wins when set', startup_wait_with('900') == 900.0)
check('the SDK env follows it', os.environ.get(SDK_VARIABLE) == '900000')
check(
    'below the SDK 60 s floor it is clamped to 60, no self deception',
    startup_wait_with('10') == 60.0,
)
check(
    'a junk value falls back to the default instead of failing the turn',
    startup_wait_with('linh tinh') == 300.0,
)
check(
    'a value someone set on the SDK variable is respected, not overwritten',
    startup_wait_with(sdk_value='123000') is None,
)
check('the value the user set is left intact', os.environ.get(SDK_VARIABLE) == '123000')
clear_startup_env()


# == 5. The error must say WHAT TO DO, not show a bare English string ==
startup_error = eng.loi_de_hieu(Exception('Control request timeout: initialize'), 300.0)
check(
    'a startup timeout no longer shows the raw SDK string to the user',
    'Control request timeout' not in startup_error,
)
check('it names the MCP data source as the culprit', 'nguồn' in startup_error.lower())
check('it points at the right place to fix it', 'trang Kết nối' in startup_error)
check(
    'it mentions the environment variable for those who tune it',
    'NAOTA_CLAUDE_INIT_TIMEOUT' in startup_error,
)
check('it states the cap currently in force', '300s' in startup_error)
check(
    "a None cap (the user set the SDK env) still reads well, never 'Nones'",
    'None' not in eng.loi_de_hieu(Exception('Control request timeout: initialize')),
)
check(
    'an unknown error KEEPS its original string; guessing a cause would be worse',
    eng.loi_de_hieu(ValueError('abc')) == 'SDK engine: ValueError: abc',
)

for label, message in (
    ('hết giờ khởi động', startup_error),
    ('control request khác', eng.loi_de_hieu(Exception('Control request timeout: interrupt'))),
):
    check(
        f"thông báo '{label}' không có em/en dash",
        '\u2014' not in message and '\u2013' not in message,
    )


# == 6. The real wiring: the engine raises the cap BEFORE building its client and USES the
# error translator ==
query_body = (
    (SERVER / 'claude_sdk_engine.py').read_text(encoding='utf-8').split('async def query')[1]
)
check(
    'the engine raises the cap before building ClaudeSDKClient',
    query_body.index('ap_tran_khoi_dong()') < query_body.index('ClaudeSDKClient(options='),
)
check(
    'the engine reports errors through loi_de_hieu, not a raw f-string',
    'self._failure_event(exc, init_limit' in query_body
    and re.search(r'loi_de_hieu\(exc, init_limit(, \w+)?\)', query_body) is not None
    and not re.search(r'"SDK engine: \{type\((e|exc)\)', query_body),
)

client_source = (SERVER / 'mcp_client.py').read_text(encoding='utf-8')
check('discover_resolved probes in parallel with gather', 'asyncio.gather' in client_source)
check('each source has its own cap through wait_for', 'asyncio.wait_for(ask()' in client_source)

if _fails:
    print(f'\nFAIL - test_khoi_dong_cham: {len(_fails)} lỗi: {_fails}')
    sys.exit(1)
print('\nOK - test_khoi_dong_cham: tất cả pass')
