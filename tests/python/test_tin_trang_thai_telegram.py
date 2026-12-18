"""The Telegram status message: sent silently, NEVER deleted, finished off as a tool trail.
Run by hand or in CI:

    python tests/python/test_tin_trang_thai_telegram.py

No pytest, no network (the HTTP client is fake), no database.

The problem: on every question the bot sent "🤔 Naota đang xử lý…", then DELETED it and sent the
answer. Two things were wrong: the user saw a message flash and vanish (which reads as an error),
and the phone buzzed TWICE when the first buzz only said "working on it".

Checked against Telegram's documentation: NO surface shows free text other than a message
(`sendChatAction` takes a fixed set of actions, no text). So "show a status without sending a
message" cannot be done. What can be fixed is that no message disappears and no extra buzz goes
off.

Four things pinned here:
  1. the status message is sent with `disable_notification`, so no buzz;
  2. `deleteMessage` is NEVER called any more;
  3. the LAST edit turns it into the tool trail, and the answer is a NEW message;
  4. tool names are collected BEFORE the throttle gate, so a fast tool never falls off the trail.
"""

from _paths import SERVER  # noqa: E402,F401  - puts server/ on sys.path
import asyncio
import sys

from bot_gateway import RE_TEN_TOOL
from telegram_bot import TelegramBot
import bot_gateway  # noqa: E402

# Several checks look at the tool trail and the status message, which only appear while the
# owner's switch (settings.chat.tool_trace, off by default) is on.
bot_gateway.set_trace_source(lambda: True)

failures = []


def check(name, cond, detail=''):
    shown = f'  [{detail!r}]' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        failures.append(name)


# Part 1: pulling the tool name out of exactly the three shapes main.py emits.
LINES_WITH_TOOL = [
    ('⚙ Đang gọi: pos_statistics', 'pos_statistics'),  # Claude engine
    ('⚙ Đang gọi công cụ: Read', 'Read'),  # API engines
    ('⚙ Đang dùng công cụ: mcp__pancake-pos__pos_order', 'mcp__pancake-pos__pos_order'),  # the rest
    ('⚙ Đang gọi: `Write`', 'Write'),  # wrapped in backticks
]
LINES_WITHOUT_TOOL = (
    '✓ Nhận kết quả - đang phân tích…',
    '✍ Đang soạn câu trả lời…',
    '⏳ Đang xử lý…',
)

for line, expected in LINES_WITH_TOOL:
    found = RE_TEN_TOOL.match(line)
    name = found.group(1).strip().strip('`').strip() if found else None
    check(f'tool name extracted: {line[:28]}', name == expected, name)

for line in LINES_WITHOUT_TOOL:
    check(f'NOT mistaken for a tool: {line[:26]}', RE_TEN_TOOL.match(line) is None)

# Part 2: the trail. Even a turn without tools has to say something true.
bare_bot = TelegramBot.__new__(TelegramBot)
TRAIL_CASES = (
    ('no tool: says it answered directly', [], 3.2, '✓ Trả lời trực tiếp · 3s'),
    (
        'with tools: names plus duration',
        ['pos_statistics', 'Read'],
        8.7,
        '⚙ pos_statistics · Read · 9s',
    ),
    (
        'over 6 tools: the rest folds into +n',
        list('abcdefgh'),
        75.4,
        '⚙ a · b · c · d · e · f +2 · 1m15s',
    ),
    ('a turn over a minute: minutes and seconds', ['X'], 61, '⚙ X · 1m01s'),
)
for label, tools, seconds, expected in TRAIL_CASES:
    trail = bare_bot._dong_vet(tools, seconds)
    check(label, trail == expected, trail)


# Part 3: whole turns against a fake HTTP client
class FakeResponse:
    def __init__(self, body):
        self._body = body
        self.status_code = 200
        self.content = b'{}'
        self.text = str(body)

    def json(self):
        return self._body


class RecordingClient:
    """Logs every call; `post(url, json=...)` is all the _handle_turn path needs."""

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

    def sent(self, method):
        return [payload for name, payload in self.calls if name == method]

    def methods(self):
        return [name for name, _ in self.calls]


def play_turn(answer_fn, human_mode=False):
    bot = TelegramBot.__new__(TelegramBot)
    bot.token = 't'
    bot.chat_ids = ['7']
    bot.giau_trang_thai = human_mode
    bot.answer_fn = answer_fn
    client = RecordingClient()
    asyncio.run(bot._handle_turn(client, '7', 'doanh thu tuần này?'))
    return client


async def answer_after_two_tools(text, meta, progress):
    # TWO tools in the same instant: the 2.5 s throttle gate swallows the second edit, yet the
    # NAME must not drop out. Collecting names before the gate exists to stop exactly that bug.
    await progress('⚙ Đang gọi: pos_statistics')
    await progress('⚙ Đang gọi: Read')
    await progress('✍ Đang soạn câu trả lời…')
    return {'text': 'Doanh thu 12,4 triệu, tăng 8%.'}


client = play_turn(answer_after_two_tools)
check('deleteMessage is NO longer called', not client.sent('deleteMessage'), client.methods())

messages = client.sent('sendMessage')
status = messages[0] if messages else None
answer = messages[-1] if len(messages) > 1 else None
check(
    'the status message is sent SILENTLY',
    bool(messages) and messages[0].get('disable_notification') is True,
    status,
)
check(
    "the status message opens with 'đang xử lý'",
    bool(messages) and 'đang xử lý' in (messages[0].get('text') or '').lower(),
    status,
)
check('the answer is a NEW message, not an edit of the old one', len(messages) == 2, len(messages))
check(
    'the last message is the answer itself',
    len(messages) == 2 and '12,4 triệu' in (messages[-1].get('text') or ''),
    answer,
)
check(
    'the answer is NOT muted',
    len(messages) == 2 and not messages[-1].get('disable_notification'),
    answer,
)

edits = client.sent('editMessageText')
check('the status message gets edited', len(edits) >= 1, len(edits))
trail = (edits[-1].get('text') or '') if edits else ''
check('the LAST edit is the tool trail', trail.startswith('⚙ '), trail)
check(
    'the trail keeps BOTH tools even though the throttle dropped an edit',
    'pos_statistics' in trail and 'Read' in trail,
    trail,
)


# Part 4: /stop leaves the status message saying it stopped instead of vanishing.
async def answer_cancelled(text, meta, progress):
    await progress('⚙ Đang gọi: pos_order')
    raise asyncio.CancelledError()


stopped = play_turn(answer_cancelled)
check(
    '/stop does NOT delete the message either', not stopped.sent('deleteMessage'), stopped.methods()
)
stop_edits = stopped.sent('editMessageText')
check(
    "/stop turns the status message into 'Đã dừng'",
    bool(stop_edits) and 'Đã dừng' in (stop_edits[-1].get('text') or ''),
    stop_edits[-1] if stop_edits else None,
)
check(
    '/stop sends NO further answer',
    len(stopped.sent('sendMessage')) == 1,
    len(stopped.sent('sendMessage')),
)


# Part 5: a dedicated bot (talking to CUSTOMERS) is unchanged: no status message, no trail.
async def answer_customer(text, meta, progress):
    await progress('⚙ Đang gọi: pos_product')
    return {'text': 'Dạ bên em còn hàng ạ.'}


customer = play_turn(answer_customer, human_mode=True)
check(
    'human mode: no status message, just the one answer',
    len(customer.sent('sendMessage')) == 1,
    len(customer.sent('sendMessage')),
)
check(
    'human mode: nothing is edited',
    not customer.sent('editMessageText'),
    customer.sent('editMessageText'),
)
check(
    "human mode: the 'typing' dots are still shown",
    len(customer.sent('sendChatAction')) >= 1,
    len(customer.sent('sendChatAction')),
)

print()
if failures:
    print(f'{len(failures)} test ĐỎ: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả test xanh.')
