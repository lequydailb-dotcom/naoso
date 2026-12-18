"""Text written before and after a tool call no longer arrives in the chat stuck together.

    python tests/run.py text_breaks      (no network, fake engines)

The owner, 16/11/2026, with a screenshot of a Claude Code turn: "... thay cho API cần đăng
nhập.Xong mục 3. Giờ em đọc file vai ..." and "... chỗ trong bộ nhớ Hồng Ngọc.Now the CEO
assistant role file." Every engine delivers the text before a tool call and the text after it
as separate pieces, and the chat simply appends them. Codex on the app-server already put a line
break between its messages; Claude Code (tests/python/test_claude_stream_text.py), Codex `exec`,
Grok Build and Antigravity did not. They now share one rule: `text_breaks.lead`.
"""

from _paths import SERVER  # noqa: E402,F401
import asyncio
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import text_breaks as tb  # noqa: E402

BEFORE_TOOL = 'Em lưu bằng hàm của app thay cho API cần đăng nhập.'
AFTER_TOOL = 'Xong mục 3. Giờ em đọc file vai.'
JOINED = BEFORE_TOOL + '\n\n' + AFTER_TOOL

failures = []


def check(name, cond, extra=''):
    detail = f'  [{extra!r}]' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failures.append(name)


def run_async(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def collect(engine):
    async def gather_events():
        return [event async for event in engine.query('x')]

    return run_async(gather_events())


def joined_text(events, kind):
    return ''.join(e['content'] for e in events if e['type'] == kind)


def final_text(events):
    return next((e for e in events if e['type'] == 'final'), {}).get('content', '')


# Part 1: the rule itself
LEAD_CASES = (
    ('nothing shown yet: no break', '', 'Xin chào', ''),
    ('after a sentence: a blank line', 'cần đăng nhập.', 'Xong mục 3.', '\n\n'),
    ('one newline already there: one more', 'xong.\n', 'Tiếp.', '\n'),
    ('a blank line already there: nothing', 'xong.\n\n', 'Tiếp.', ''),
    ('the piece opens with a blank line: nothing', 'xong.', '\n\nTiếp.', ''),
    ('trailing spaces do not hide a newline', 'xong.\n  ', 'Tiếp.', '\n'),
    ('an empty piece gets nothing', 'xong.', '', ''),
)
for label, shown, piece, expected in LEAD_CASES:
    check(label, tb.lead(shown, piece) == expected)

joiner = tb.Joiner()
joiner.tool()
opening = joiner.text('Em đọc file trước.')
joiner.tool()
after_tool = joiner.text('Xong mục 3.')
continuation = joiner.text(' Giờ em đọc tiếp.')
check(
    'Joiner: the first text of a turn has no break, even after a tool call',
    opening == 'Em đọc file trước.',
    opening,
)
check(
    'Joiner: text after a tool call starts a paragraph', after_tool == '\n\nXong mục 3.', after_tool
)
check(
    'Joiner: text that just continues is left as it is',
    continuation == ' Giờ em đọc tiếp.',
    continuation,
)

BREAK_CASES = (
    (
        'break_after_tool: nothing added when the break is already there',
        ['Em đọc.', '\n\n', 'Đã đọc', ' xong.'],
        2,
        ['Em đọc.', '\n\n', 'Đã đọc', ' xong.'],
    ),
    (
        'break_after_tool: the break goes in front of the new text',
        ['Em đọc.', 'Đã đọc'],
        1,
        ['Em đọc.', '\n\n', 'Đã đọc'],
    ),
    ('break_after_tool: no text before, nothing added', ['Đã đọc'], 0, ['Đã đọc']),
)
for label, pieces, index, expected in BREAK_CASES:
    tb.break_after_tool(pieces, index)
    check(label, pieces == expected, pieces)

for where, text in (
    ('lead', tb.lead('a.', 'b')),
    ('module', (Path(SERVER) / 'text_breaks.py').read_text(encoding='utf-8')),
):
    check(f'{where}: no em or en dash', '\u2014' not in text and '\u2013' not in text)

# Part 2: Codex `exec --json`. Each agent message is its own paragraph in the live text.
from claude_cli import CodexCLI  # noqa: E402

CODEX_EVENTS = [
    {'type': 'thread.started', 'thread_id': 't1'},
    {'type': 'item.completed', 'item': {'id': 'i0', 'type': 'agent_message', 'text': BEFORE_TOOL}},
    {
        'type': 'item.started',
        'item': {'id': 'i1', 'type': 'command_execution', 'command': 'ls', 'status': 'in_progress'},
    },
    {
        'type': 'item.completed',
        'item': {'id': 'i1', 'type': 'command_execution', 'command': 'ls', 'status': 'completed'},
    },
    {'type': 'item.completed', 'item': {'id': 'i2', 'type': 'agent_message', 'text': AFTER_TOOL}},
    {'type': 'turn.completed', 'usage': {}},
]
codex_program = 'import json\n' + ''.join(
    f'print(json.dumps({event!r}), flush=True)\n' for event in CODEX_EVENTS
)
codex = CodexCLI(cwd=tempfile.gettempdir())
codex.cli_path = sys.executable
codex._build_args = lambda: [sys.executable, '-c', codex_program]

codex_events = collect(codex)
live = joined_text(codex_events, 'text')
check('Codex exec: the live text has a paragraph between the two messages', live == JOINED, live)
answer = final_text(codex_events)
check('Codex exec: the answer itself is untouched (no added break)', answer == AFTER_TOOL, answer)


def write_fake_binary(prefix, name, lines, help_text=''):
    """A tiny executable script that answers --help and otherwise prints the given lines."""
    folder = Path(tempfile.mkdtemp(prefix=prefix))
    program = folder / name
    program.write_text(
        '#!/usr/bin/env python3\n'
        'import sys\n'
        'a = sys.argv[1:]\n'
        f"if '--help' in a:\n    sys.stdout.write({help_text!r}); sys.exit(0)\n"
        'try:\n    sys.stdin.read()\nexcept Exception:\n    pass\n'
        f'for l in {json.dumps(lines)}:\n    print(l, flush=True)\n',
        encoding='utf-8',
    )
    program.chmod(program.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return str(program)


def json_lines(*objects):
    return [json.dumps(obj) for obj in objects]


# Part 3: Grok Build. The break shows up in the live preview and in the final text.
import grok_cli  # noqa: E402

GROK_OUTPUT = json_lines(
    {'type': 'text', 'data': 'Em lưu bằng hàm của app '},
    {'type': 'text', 'data': 'thay cho API cần đăng nhập.'},
    {'type': 'tool_call', 'id': 't1', 'name': 'bash', 'input': {'command': 'ls'}},
    {'type': 'tool_call_update', 'id': 't1', 'status': 'completed', 'output': 'ok'},
    {'type': 'text', 'data': 'Xong mục 3. '},
    {'type': 'text', 'data': 'Giờ em đọc file vai.'},
)
grok = grok_cli.GrokCLI(cwd='/tmp')
grok.cli_path = write_fake_binary('naota-fakegrok-', 'grok', GROK_OUTPUT)

grok_events = collect(grok)
live = joined_text(grok_events, 'delta')
answer = final_text(grok_events)
check('Grok: the live preview has a paragraph after the tool call', live == JOINED, live)
check('Grok: the final text has the same paragraph', answer == JOINED, answer)
check('Grok: pieces of one stretch are not broken up', 'của app thay cho API' in answer, answer)

# Part 4: Antigravity, same expectations.
import antigravity_cli  # noqa: E402

AGY_HELP = (
    'Usage: agy [options]\n'
    '  -p, --print, --prompt   Run once and exit. Appended to input on stdin\n'
    '  --output-format <fmt>   text | json | stream-json\n'
    '  --model <slug>          Model to use\n'
    '  --dangerously-skip-permissions  Auto-approve tool calls\n'
)
AGY_OUTPUT = json_lines(
    {'type': 'init', 'conversation_id': 'abc-123'},
    {'role': 'assistant', 'content': 'Em lưu bằng hàm của app '},
    {'role': 'assistant', 'content': 'thay cho API cần đăng nhập.'},
    {
        'type': 'tool_use',
        'tool_name': 'run_command',
        'tool_id': 't1',
        'parameters': {'CommandLine': 'ls'},
    },
    {'type': 'tool_result', 'tool_id': 't1', 'status': 'success', 'output': 'ok'},
    {'role': 'assistant', 'content': 'Xong mục 3. '},
    {'role': 'assistant', 'content': 'Giờ em đọc file vai.'},
    {'type': 'result', 'status': 'success', 'stats': {'input_tokens': 10, 'output_tokens': 5}},
)
agy_path = write_fake_binary('naota-fakeagy-', 'agy', AGY_OUTPUT, AGY_HELP)
antigravity_cli._HELP_CACHE.update(path=None, text='', ts=0.0)
antigravity_cli._AUTH_CACHE.update(ts=0.0, val=None)
antigravity_cli.find_antigravity_cli = lambda: agy_path
antigravity = antigravity_cli.AntigravityCLI(cwd='/tmp')
antigravity.cli_path = agy_path
antigravity.mode = 'full'

agy_events = collect(antigravity)
live = joined_text(agy_events, 'delta')
answer = final_text(agy_events)
check('Antigravity: the live preview has a paragraph after the tool call', live == JOINED, live)
check('Antigravity: the final text has the same paragraph', answer == JOINED, answer)

print()
if failures:
    print(f'FAIL: {len(failures)} check(s)')
    sys.exit(1)
print('All checks passed.')
