"""Telegram must not print raw shell commands in its status line or tool trail.

    python tests/run.py telegram_khong_lo_cau_lenh      (NO network)

Seen in the wild: a bot on the ChatGPT engine (Codex) ingested a web page, and the final status
message turned into a nine-line tool trail like:

    ⚙ /bin/sh -lc "sed -n '1,260p' skills/ingest-source/SKILL.md" · /bin/sh -lc "curl -L
    --fail --max-time 30 -A 'Mozilla/5.0' 'https://trang-mau.vn/t · /bin/sh -lc "perl -0pe ...

Cause: CodexCLI used `command` as the tool NAME, and Telegram strings tool names together into
the trail. Fixed at two levels: Codex names a tool by the kind of work (`command_execution`),
and the bot layer shortens every name to a label (`bot_gateway.nhan_ngan`), so the trail stays
clean even if some engine lets a command slip through.
"""

from _paths import SERVER  # noqa: E402,F401
import asyncio
import json
import sys
import tempfile

from bot_gateway import dong_vet
from bot_gateway import nhan_ngan
from bot_gateway import ten_tool
from claude_cli import CodexCLI
from telegram_bot import TelegramBot
import bot_gateway  # noqa: E402

# Several checks look at the tool trail and the status message, which only appear while the
# owner's switch (settings.chat.tool_trace, off by default) is on.
bot_gateway.set_trace_source(lambda: True)

RUN_COMMAND = 'Chạy lệnh'

failures = []


def check(name, cond, detail=''):
    shown = f'  [{detail!r}]' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        failures.append(name)


# The exact progress lines from the screenshot (the Telegram Codex engine sends "⚙ Đang gọi: <name>").
LEAKED_PROGRESS = [
    '⚙ Đang gọi: /bin/sh -lc "sed -n \'1,260p\' skills/ingest-source/SKILL.md"',
    "⚙ Đang gọi: /bin/sh -lc \"curl -L --fail --max-time 30 -A 'Mozilla/5.0' 'https://trang-mau.vn/t'\"",
    '⚙ Đang gọi: /bin/sh -lc "perl -0pe \'s/<script\\b[^>]*>.*?<\\/script>//gsi\'"',
    '⚙ Đang gọi: /bin/sh -lc "rg --files sources | rg -i \'cham-soc|windows|may-tinh\' || true"',
    '⚙ Đang gọi: /bin/sh -lc "tail -40 wiki/log.md; sed -n \'1,50p\' wiki/_open-questions.md"',
    '⚙ Đang gọi: /bin/sh -lc "git diff --check; rg -n \'skill-cham-soc-may-tinh\'"',
]

# Part 1: short labels
for line in LEAKED_PROGRESS:
    label = ten_tool(line)
    check(f"a shell command becomes 'Chạy lệnh': {line[14:40]}", label == RUN_COMMAND, label)

LABEL_CASES = (
    ('command_execution', RUN_COMMAND),
    ('Bash', RUN_COMMAND),
    ('web_search_call', 'Tìm trên web'),
)
for raw_name, expected in LABEL_CASES:
    check(f'{raw_name} becomes {expected}', nhan_ngan(raw_name) == expected)
check(
    'an MCP name loses its server prefix', nhan_ngan('mcp__pancake-pos__pos_order') == 'pos_order'
)
check(
    'an ordinary name is kept as is',
    nhan_ngan('pos_statistics') == 'pos_statistics' and nhan_ngan('Read') == 'Read',
)
check('a long name is cut', len(nhan_ngan('x' * 90)) == 40)
check(
    'a line that is not about a tool still gives nothing',
    ten_tool('✍ Đang soạn câu trả lời…') == '',
)

# Part 2: the trail for the very turn in the screenshot
distinct_tools = []
for line in LEAKED_PROGRESS:
    label = ten_tool(line)
    if label and label not in distinct_tools:
        distinct_tools.append(label)
trail = dong_vet(distinct_tools, 159)
check('the trail is short: ⚙ Chạy lệnh · 2m39s', trail == '⚙ Chạy lệnh · 2m39s', trail)


# Part 3: a whole Telegram turn against a fake client
class FakeResponse:
    def __init__(self, body):
        self._body = body
        self.status_code = 200
        self.content = b'{}'
        self.text = str(body)

    def json(self):
        return self._body


class RecordingClient:
    def __init__(self):
        self.calls = []
        self._next_message_id = 100

    async def post(self, url, json=None, data=None, files=None):
        method = url.rsplit('/', 1)[-1]
        self.calls.append((method, json or data or {}))
        if method == 'sendMessage':
            self._next_message_id += 1
            return FakeResponse({'ok': True, 'result': {'message_id': self._next_message_id}})
        return FakeResponse({'ok': True, 'result': {}})

    def texts(self, method):
        return [payload.get('text') or '' for name, payload in self.calls if name == method]


async def answer_with_leaks(text, meta, progress):
    for line in LEAKED_PROGRESS:
        await progress(line)
    await progress('⚙ Đang gọi: pos_statistics')
    return {'text': 'Em đã ingest trang này vào Second Brain.'}


# Built without __init__ so no polling or network setup happens.
bot = TelegramBot.__new__(TelegramBot)
bot.token = 't'
bot.chat_ids = ['7']
bot.giau_trang_thai = False
bot.answer_fn = answer_with_leaks
client = RecordingClient()
asyncio.run(bot._handle_turn(client, '7', 'ingest giúp em trang này'))
edits = client.texts('editMessageText')
everything_shown = ' '.join(edits) + ' '.join(client.texts('sendMessage'))
check(
    'no message contains a shell command',
    '/bin/sh' not in everything_shown and 'sed -n' not in everything_shown,
    edits,
)
check(
    'the final trail lists short labels',
    bool(edits) and edits[-1].startswith('⚙ Chạy lệnh · pos_statistics · '),
    edits[-1] if edits else None,
)
check(
    'the running status shows the label', any(e.startswith('⏳ ⚙ Chạy lệnh') for e in edits), edits
)


# Part 4: the root fix. CodexCLI names by kind of work and still carries the command in the item.
CODEX_EVENTS = [
    {'type': 'thread.started', 'thread_id': 't1'},
    {
        'type': 'item.completed',
        'item': {
            'type': 'command_execution',
            'command': '/bin/sh -lc "sed -n \'1,260p\' x.md"',
            'status': 'completed',
        },
    },
    {
        'type': 'item.completed',
        'item': {
            'type': 'mcp_tool_call',
            'server': 'naota',
            'tool': 'pos_statistics',
            'arguments': {},
        },
    },
    {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'xong'}},
    {'type': 'turn.completed', 'usage': {}},
]


def replay_script(events):
    """A tiny Python program that prints the events as Codex's JSON lines."""
    lines = ['import json']
    for event in events:
        lines.append(f'print(json.dumps({json.dumps(event, ensure_ascii=False)}), flush=True)')
    return '\n'.join(lines)


codex = CodexCLI(cwd=tempfile.gettempdir())
codex.cli_path = sys.executable
fake_program = replay_script(CODEX_EVENTS)
codex._build_args = lambda: [sys.executable, '-c', fake_program]


async def collect_events():
    return [event async for event in codex.query('x')]


tool_calls = [e for e in asyncio.run(collect_events()) if e.get('type') == 'tool_call']
call_names = [e.get('name') for e in tool_calls]
check(
    'Codex: a shell command is named command_execution',
    len(tool_calls) == 2 and tool_calls[0].get('name') == 'command_execution',
    call_names,
)
check(
    'Codex: the command itself still travels in the item',
    bool(tool_calls) and 'sed -n' in (tool_calls[0].get('item') or {}).get('command', ''),
)
check(
    'Codex: an MCP call takes the tool name, not the server name',
    len(tool_calls) == 2 and tool_calls[1].get('name') == 'pos_statistics',
    call_names,
)

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('TẤT CẢ OK')
