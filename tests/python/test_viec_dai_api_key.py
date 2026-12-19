"""Long jobs on an API key are not cut off at round 30.

    python tests/run.py viec_dai_api_key

A user reported that a background job filling a Google Sheet on an API key "ran 30 rounds and
then failed", and video building did the same. The repo owner's call: once a token is plugged
in the job has to get done, with no such limit. What is checked here:

  1. Background work with tools (aux_engine) runs under the OWNER's ceiling (500) and really
     goes past round 30.
  2. A bot talking to customers keeps the ceiling of 30.
  3. The stuck-loop brake: polling that makes progress is not caught by mistake, an A-B-A-B
     cycle is cut.
  4. Old tool results are shortened once a long turn passes the context budget; the newest
     results stay whole.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix='naota-viecdai-')
os.environ['NAOTA_STATE_DIR'] = _TMP
BUDGET_VAR = 'NAOTA_TOOL_LOOP_BUDGET_CHARS'
for var in ('NAOTA_MAX_TOOL_ROUNDS', 'NAOTA_MAX_TOOL_ROUNDS_CODING', BUDGET_VAR):
    os.environ.pop(var, None)

import engine  # noqa: E402
import aux_engine  # noqa: E402

_fails = []
MARK = engine._GON_DAU_HIEU
shrink = engine._gon_ket_qua_cu


def check(name, cond, extra=''):
    if cond:
        print('  ok  ' + name)
        return
    _fails.append(name)
    print('  FAIL ' + name + (f'  ({extra})' if extra else ''))


def server_source(name):
    return (ROOT / 'server' / name).read_text(encoding='utf-8')


# --- 1. the ceiling depends on who handed out the job ---
check('bot or a turn with no known owner: still 30 rounds', engine._max_tool_rounds() == 30)


async def inside_owner_job():
    async def probe():
        yield engine._max_tool_rounds()
        yield engine._het_vong_msg()

    return [value async for value in engine.chay_trong_phien_coding(probe)]


ceiling, notice = asyncio.run(inside_owner_job())
check("owner's job: 500 rounds", ceiling == 500, ceiling)
check(
    "the owner's ceiling message names the right variable and how to carry on",
    all(part in notice for part in ('NAOTA_MAX_TOOL_ROUNDS_CODING', 'làm tiếp', 'không giới hạn')),
)
check(
    'once the wrapper ends the flag does not leak into the next turn',
    engine._max_tool_rounds() == 30,
)


# --- 1b. background work on an API key gets past round 30 (the reported case) ---
async def fake_tool_loop(key, model, messages, reasoning, tools, route):
    """Pretend tool loop: call a tool up to the ceiling, then report how many rounds ran."""
    limit = engine._max_tool_rounds()
    rounds = min(limit, 60)
    for row in range(rounds):
        yield {'type': 'tool_call', 'name': 'sheet_append', 'input': {'row': row}}
    yield {'type': 'text', 'content': f'xong {rounds} vòng, trần {limit}'}


async def fake_discover(*a, **k):
    return [{'fn': 'sheet_append', 'schema': {}}], {'sheet_append': 'x'}


async def run_background_job():
    import mcp_hub

    saved = (mcp_hub.discover_all, engine.openai_chat_with_mcp)
    mcp_hub.discover_all = fake_discover
    engine.openai_chat_with_mcp = fake_tool_loop
    try:
        aux = aux_engine._ApiAuxEngine('openai', 'gpt-x', api_key='sk-test')
        return [event async for event in aux.query('điền 60 dòng vào sheet')]
    finally:
        mcp_hub.discover_all, engine.openai_chat_with_mcp = saved


if hasattr(aux_engine, '_ApiAuxEngine'):
    events = asyncio.run(run_background_job())
    tool_calls = len([e for e in events if e.get('type') == 'tool_call'])
    last = next((e.get('content') for e in events if e.get('type') == 'final'), '')
    check('background job on an API key runs past 30 tool rounds', tool_calls == 60, tool_calls)
    check("background job sees the owner's ceiling (500)", 'trần 500' in last, last)
else:
    check(
        "aux_engine wraps the tool loop in the owner's ceiling",
        'chay_trong_phien_coding' in server_source('aux_engine.py'),
    )

# --- 2. bots keep the low ceiling: the bot tool loop does NOT take the owner's flag ---
main_src = server_source('main.py')
bot_part = main_src[main_src.find('def _bot_stream_co_tool(') :]
bot_part = bot_part[: bot_part.find('\ndef ', 10)]
check(
    "the bot tool loop does not run with the owner's ceiling",
    'chay_trong_phien_coding' not in bot_part,
)

# --- 3. the stuck-loop brake ---
POLL = [('naota_process', '{"action":"poll"}')]
brake = engine._LapGuard()
for step in range(25):
    brake.ghi(POLL, [f'đang dựng video {step * 4}%'])
check(
    'polling that makes progress (result changes) is not cut at round 5',
    not brake.ket() and brake.lap == 1,
)
for step in range(25, 31):
    brake.ghi(POLL, [f'đang dựng video {step * 3}%'])
check('polling may not wait forever', brake.ket())

brake = engine._LapGuard()
for _ in range(5):
    brake.ghi([('doc_file', '{"path":"a.md"}')], ['cùng nội dung'])
check('same call, same result: still cut at round 5', brake.ket())

brake = engine._LapGuard()
for _ in range(4):
    for arg, seen in (('a', 'A'), ('b', 'B')):
        brake.ghi([('doc', '{"p":"%s"}' % arg)], [seen])
check('an A-B-A-B cycle with no progress is cut', brake.ket())

brake = engine._LapGuard()
for step in range(4):
    brake.ghi([('sleep', '{"s":30}')], [''])
    brake.ghi([('poll', '{}')], [f'{step * 25}%'])
check('waiting then checking progress (result changes) is not taken for a cycle', not brake.ket())

brake = engine._LapGuard()
for step in range(60):
    brake.ghi([('sheet_append', json.dumps({'row': step}))], ['ok'])
check('60 rounds of real work (different arguments each round) are not braked', not brake.ket())

# --- 4. shortening old tool results ---
chat = [{'role': 'system', 'content': 's'}, {'role': 'user', 'content': 'u'}]
for n in range(20):
    chat += [
        {'role': 'assistant', 'content': '', 'tool_calls': []},
        {'role': 'tool', 'tool_call_id': str(n), 'content': f'kq{n}:' + 'x' * 20_000},
    ]
cut = shrink(chat, 100_000)
tool_total = sum(len(m['content']) for m in chat if m['role'] == 'tool')
check('over budget: old results are shortened', cut > 0 and tool_total <= 100_000, tool_total)
check(
    'the newest results (half the budget) stay word for word',
    all(len(m['content']) > 20_000 for m in chat[-4:] if m['role'] == 'tool'),
)
small = [{'role': 'tool', 'content': 'k' * 12_000} for _ in range(20)]
shrink(small, 200_000)
check(
    'small results: the newest 8 stay whole',
    all(MARK not in m['content'] for m in small[-8:]) and MARK in small[0]['content'],
)
check(
    'a shortened result keeps its head and tells the model',
    chat[3]['content'].startswith('kq0:') and MARK in chat[3]['content'],
)
check('running again shortens nothing more', shrink(chat, 100_000) == 0)
check(
    'under budget nothing is touched',
    shrink([{'role': 'tool', 'content': 'x' * 50}], 100_000) == 0,
)

anthropic_style = [{'role': 'user', 'content': 'u'}]
for n in range(12):
    block = {'type': 'tool_result', 'tool_use_id': str(n), 'content': 'y' * 30_000}
    anthropic_style.append({'role': 'user', 'content': [block]})
shrink(anthropic_style, 100_000)
check(
    'Anthropic format (tool_result) is shortened too',
    MARK in anthropic_style[1]['content'][0]['content'],
)

responses_style = [
    {'type': 'function_call_output', 'call_id': str(n), 'output': 'z' * 30_000} for n in range(12)
]
shrink(responses_style, 100_000)
check(
    'Responses format (function_call_output) is shortened too',
    MARK in responses_style[0]['output'],
)

os.environ[BUDGET_VAR] = '0'
check(
    'NAOTA_TOOL_LOOP_BUDGET_CHARS=0 turns shortening off',
    shrink([{'role': 'tool', 'content': 'x' * 900_000}] * 10) == 0,
)
os.environ.pop(BUDGET_VAR, None)

engine_src = server_source('engine.py')
calls = engine_src.count('_gon_ket_qua_cu(')
check('all three tool loops shorten before each round', calls == 4, calls)
# One shared end-of-round step feeds the brake with that round's results; every loop calls it.
feeds = (
    'guard.ghi(calls, outputs)',
    "outputs = [item.get('output') for item in items[-len(calls) :]]",
    "[r.get('content') for r in results]",
)
check(
    'all three tool loops feed their results to the brake',
    engine_src.count('guard.ghi(') == 1
    and engine_src.count('= _round_wrapup(') == 3
    and all(piece in engine_src for piece in feeds),
)

print()
if _fails:
    print(f'THẤT BẠI {len(_fails)}: {_fails}')
    sys.exit(1)
print('OK - test_viec_dai_api_key: tất cả pass')
