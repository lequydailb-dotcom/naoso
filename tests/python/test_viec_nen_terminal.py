"""Background jobs on an API key get a real terminal, in exactly the places Claude Code has one.

    python tests/run.py viec_nen_terminal

The repo owner asked to "carry on with the terminal part for background jobs". Before this
release a background job on an API key had no shell, so it could not build a video (ffmpeg)
even after the 30-round ceiling was lifted. The table that has to hold:

    Claude for this job may run Bash, level full  -> the API key gets naota_terminal
    level auto / suggest                          -> no terminal
    isolated loop (Bash disallowed)               -> no terminal
    task fenced by an allowlist without Bash      -> no terminal
    no_tools turn (untrusted input)               -> no tools at all

Plus: the command really runs inside the brain, the capability line tells the truth, and when
the turn ends the session's hub cache is cleared (each turn has its own session id, so without
that, memory grows with the number of loop turns).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-nenterm-')
BRAIN = Path(tempfile.mkdtemp(prefix='naota-nenterm-brain-'))

import aux_engine  # noqa: E402
import engine  # noqa: E402
import mcp_hub  # noqa: E402

_fails = []


def check(name, cond, extra=''):
    if cond:
        print('  ok  ' + name)
        return
    _fails.append(name)
    print('  FAIL ' + name + (f'  ({extra})' if extra else ''))


def cli(allowed=None, disallowed=None, mode='full'):
    """A stand-in for the Claude engine whose permissions the API engine inherits."""
    return SimpleNamespace(
        allowed_tools=allowed,
        disallowed_tools=disallowed,
        naota_mode=mode,
        naota_vault=str(BRAIN),
        system_prompt='',
        tag='dispatch:t1:run',
    )


def server_slice(name, start):
    text = (ROOT / 'server' / name).read_text(encoding='utf-8')
    part = text[text.find(start) :]
    return part[: part.find('\ndef ', 10)]


# --- 1. the decision is inherited from the Claude engine ---
may_bash = aux_engine.cli_cho_bash
check('Claude with no fence: Bash allowed', may_bash(cli()))
check('isolated loop (Bash blocked): no', not may_bash(cli(disallowed=['Bash', 'WebFetch'])))
check('allowlist without Bash: no', not may_bash(cli(allowed=['Read', 'Write'])))
check('allowlist with Bash (code capability task): yes', may_bash(cli(allowed=['Read', 'Bash'])))

SPEC = {'provider': 'openai', 'model': 'gpt-x'}


def built_terminal(claude, level):
    return aux_engine._build_api(SPEC, claude, level, 't').terminal


check('level full + Claude may Bash: the API engine has a terminal', built_terminal(cli(), 'full'))
for level in ('auto', 'suggest'):
    check(f'level {level}: no terminal', not built_terminal(cli(mode=level), level))
check(
    'full but the loop is isolated: no terminal',
    not built_terminal(cli(disallowed=['Bash']), 'full'),
)
check(
    'last fence inside the engine: terminal=True at mode auto still has none',
    not aux_engine._ApiAuxEngine('openai', 'm', mode='auto', terminal=True).terminal,
)
aux_src = (ROOT / 'server' / 'aux_engine.py').read_text(encoding='utf-8')
check(
    'both places that build the API engine decide through cli_cho_bash',
    aux_src.count('cli_cho_bash(') == 2
    and "terminal=level == 'full' and cli_cho_bash(cli)" in aux_src
    and aux_src.count('_api_link(') == 3,
)


# --- 2. one real turn through the hub (fake model, real tools) ---
def session_ids():
    return {
        key[-1]
        for key in mcp_hub._cache
        if isinstance(key, tuple) and str(key[-1]).startswith('nen-')
    }


async def one_turn(aux, command=None):
    import mcp_client

    seen = {}
    real_chat = engine.openai_chat_with_mcp

    async def fake_chat(key, model, messages, reasoning, tools, route):
        seen['tools'] = {t.get('fn') for t in tools}
        first = messages[0] if messages else {}
        seen['system'] = first['content'] if first and first['role'] == 'system' else ''
        seen['sid'] = session_ids()
        # With many tools in the brain, web sits behind the lazy find-then-call layer: ask the way
        # the model would.
        seen['web'] = 'naota_web_search' in route
        if not seen['web']:
            query = {'query': 'web search'}
            found = await mcp_client.call_route(route, 'naota_search_tools', query)
            seen['web'] = 'naota_web_search' in str(found)
        if command and 'naota_terminal' in route:
            seen['out'] = await mcp_client.call_route(route, 'naota_terminal', {'command': command})
        yield {'type': 'text', 'content': 'xong'}

    engine.openai_chat_with_mcp = fake_chat
    try:
        events = [event async for event in aux.query('dựng video')]
    finally:
        engine.openai_chat_with_mcp = real_chat
    seen['final'] = next((e.get('content') for e in events if e.get('type') == 'final'), None)
    return seen


def background(mode, tag):
    return aux_engine._ApiAuxEngine(
        'openai',
        'gpt-x',
        vault_root=str(BRAIN),
        mode=mode,
        tag=tag,
        api_key='sk-test',
        terminal=True,
    )


full_turn = asyncio.run(
    one_turn(background('full', 'dispatch:t1:run'), 'echo xin-chao > video-thu.txt && pwd')
)
check(
    'a Full access background job sees naota_terminal',
    'naota_terminal' in full_turn['tools'],
    sorted(full_turn['tools'])[:12],
)
check('and can find web', full_turn['web'])
check(
    'the command really runs, with the brain as working folder',
    (BRAIN / 'video-thu.txt').read_text(encoding='utf-8').strip() == 'xin-chao',
    full_turn.get('out'),
)
check(
    'the capability line says there is a terminal',
    'terminal thật' in full_turn['system'] and 'KHÔNG có: lệnh máy' not in full_turn['system'],
)
check('the finished turn still returns final', full_turn['final'] == 'xong')
check(
    'during the turn there is a nen-... session cache', len(full_turn['sid']) == 1, full_turn['sid']
)
leftover = [k for k in mcp_hub._cache if isinstance(k, tuple) and k[-1] in full_turn['sid']]
check('when the turn ends the session cache is cleared', not leftover, leftover)

auto_turn = asyncio.run(one_turn(background('auto', 'loop')))
check('level auto: no naota_terminal', 'naota_terminal' not in auto_turn['tools'])
check('level auto: web is still found', auto_turn['web'])
check('level auto: the capability line says no shell', 'KHÔNG có: lệnh máy' in auto_turn['system'])

text_only = background('full', 'reply-policy')
text_only.no_tools = True
real_stream = engine.openai_stream


async def fake_stream(key, model, messages, reasoning):
    yield {'type': 'text', 'content': 'chỉ chữ'}


engine.openai_stream = fake_stream
try:
    plain_turn = asyncio.run(one_turn(text_only))
finally:
    engine.openai_stream = real_stream
check(
    'a no_tools turn builds no terminal and no tools',
    'tools' not in plain_turn and plain_turn['final'] == 'chỉ chữ',
)

# --- 3. customer bots do not take this path ---
bot_part = server_slice('main.py', 'def _bot_stream_co_tool(')
check(
    'the bot tool loop does not use the background engine',
    '_ApiAuxEngine' not in bot_part and 'terminal' not in bot_part,
)

print()
if _fails:
    print(f'THẤT BẠI {len(_fails)}: {_fails}')
    sys.exit(1)
print('OK - test_viec_nen_terminal: tất cả pass')
