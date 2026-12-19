"""A dedicated (customer) bot must never show one of Naota's status lines in the chat.

    python tests/run.py bot_noi_nhu_nguoi      (offline: Telegram is faked)

Seen in a Telegram group: the bot was chatting like a person, then in front of everyone it posted
"⏳ Đang xử lý câu trước. Gửi /stop để dừng rồi hỏi lại." That one line gives away that a machine is
talking, and it teaches strangers an admin command. The owner's ask: hide Naota's status output so the
bot reads like a person, not a program.

The four places that leaked, all watched here:
  1. the "🤔 Naota đang xử lý…" message sent before each turn, plus its "⏳ …" edits;
  2. the "⏳ Đang xử lý câu trước. Gửi /stop…" reply to a message that arrives while the bot is busy;
  3. "⚠ Lỗi: <ExceptionClass>: …" when a turn crashes;
  4. "(không có nội dung)" for an empty answer.

Hiding must not lose a question either: a message that comes in while the bot is busy is queued and
answered together afterwards, the way a person finishes reading before replying. The OWNER's bot keeps
the old behaviour, because the owner wants to see progress and needs /stop.
"""

import asyncio
import os
import sys
import tempfile
from pathlib import Path

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-botnguoi-'))

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from telegram_bot import CAU_LOI_NGUOI_THAT, TelegramBot  # noqa: E402
import bot_gateway  # noqa: E402

# The tool trail and the status message only appear while the owner's switch
# (settings.chat.tool_trace, off by default) is on, so turn it on for these checks.
bot_gateway.set_trace_source(lambda: True)

failures = []


def report(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


# ----- a fake Telegram that records what the bot tries to send -----------------------------------


class RecordedResponse:
    def __init__(self, payload=None):
        default = {'ok': True, 'result': {'message_id': 7}}
        self._payload = default if payload is None else payload
        self.status_code = 200
        self.text = ''

    def json(self):
        return self._payload


class RecordingTelegram:
    def __init__(self):
        self.calls = []

    def _note(self, url, body):
        self.calls.append((url.rsplit('/', 1)[-1], body or {}))

    async def post(self, url, json=None, **kwargs):
        self._note(url, json)
        return RecordedResponse()

    async def get(self, url, params=None, **kwargs):
        self._note(url, params)
        return RecordedResponse({'ok': True, 'result': []})

    def texts(self):
        """Every message the bot actually posted to the chat.

        `_send` tries MarkdownV2 first, which puts a backslash before each special character;
        the backslashes are removed so the text compares with the original sentence.
        """
        posted = [body.get('text', '') for method, body in self.calls if method == 'sendMessage']
        return [text.replace('\\', '') for text in posted]

    def methods(self):
        return [method for method, _body in self.calls]


def customer_bot(answer_fn, **options):
    return TelegramBot('TOKEN', '', answer_fn, giau_trang_thai=True, **options)


def owner_bot(answer_fn, **options):
    return TelegramBot('TOKEN', '', answer_fn, **options)


async def settle(bot, chat, rounds=200):
    """Wait until the running turn and anything queued behind it are done (all in memory, fast)."""
    for _ in range(rounds):
        await asyncio.sleep(0.005)
        if not bot._busy(chat) and not bot._cho.get(chat):
            break


def gated_answer(seen, gate, reply):
    """An answer function that records each text and holds the first turn until `gate` opens."""

    async def answer(text, meta, progress):
        seen.append(text)
        if len(seen) == 1:
            await gate.wait()
        return reply(text)

    return answer


# ----- 1. no status messages, only the "typing…" dots -------------------------------------------


async def check_no_status_messages():
    async def answer(text, meta, progress):
        await progress('đang gọi công cụ pos_statistics')
        await progress('đang soạn câu trả lời')
        return 'Dạ bên em còn hàng ạ.'

    telegram = RecordingTelegram()
    await customer_bot(answer)._handle_turn(telegram, '42', 'còn hàng không em')
    await asyncio.sleep(0)
    posted = telegram.texts()
    report(
        "khách: KHÔNG có tin '🤔 Naota đang xử lý…'",
        not any('đang xử lý' in text.lower() for text in posted),
    )
    report("khách: KHÔNG có tin trạng thái '⏳' nào", not any('⏳' in text for text in posted))
    methods = telegram.methods()
    report(
        'khách: không đụng tới editMessageText/deleteMessage của tin trạng thái',
        'editMessageText' not in methods and 'deleteMessage' not in methods,
    )
    report(
        "khách: vẫn có chấm 'đang nhập…' để đầu kia biết có người đang gõ",
        'sendChatAction' in methods,
    )
    report('khách: câu trả lời thật vẫn tới', posted == ['Dạ bên em còn hàng ạ.'])

    # The owner's bot is unchanged: the owner wants to watch how far Naota has got.
    owner_chat = RecordingTelegram()
    await owner_bot(answer)._handle_turn(owner_chat, '42', 'còn hàng không em')
    report(
        'chủ: vẫn gửi tin trạng thái như cũ',
        any('Naota đang xử lý' in text for text in owner_chat.texts()),
    )
    # The status message now stays as the tool-trail line instead of being deleted; the reasons
    # are in tests/python/test_tin_trang_thai_telegram.py.
    report('chủ: KHÔNG xoá tin trạng thái nữa', 'deleteMessage' not in owner_chat.methods())


# ----- 2. busy means queue, never "still working on the previous message" -------------------------


async def check_busy_queues():
    gate = asyncio.Event()
    seen = []
    telegram = RecordingTelegram()
    bot = customer_bot(gated_answer(seen, gate, lambda text: 'Dạ: ' + text))
    first_question = 'anh có nói chuyện được với em không naota an'
    for text in (first_question, ':)', 'alo'):
        await bot._dispatch(telegram, '42', text, {})

    report(
        "khách: KHÔNG có câu 'Đang xử lý câu trước'",
        not any('câu trước' in text for text in telegram.texts()),
    )
    report(
        'khách: KHÔNG dạy người lạ lệnh /stop',
        not any('/stop' in text for text in telegram.texts()),
    )
    report(
        'khách: tin tới lúc bận được giữ lại chứ không rơi mất',
        bot._cho.get('42', {}).get('texts') == [':)', 'alo'],
    )

    gate.set()
    await settle(bot, '42')
    report(
        'khách: trả lời xong lượt đầu thì gộp mấy câu chờ thành MỘT lượt',
        seen == [first_question, ':)\nalo'],
    )
    report('khách: cả hai lượt đều có câu trả lời gửi đi', len(telegram.texts()) == 2)

    # The owner's bot used to reply "busy, send /stop" and drop the message. Now the message is passed
    # to the running turn, and whatever that turn never reads runs right after (test_steer_kenh_0213.py).
    owner_gate = asyncio.Event()
    owner_seen = []
    owner_chat = RecordingTelegram()
    owner = owner_bot(gated_answer(owner_seen, owner_gate, lambda text: 'xong'))
    await owner._dispatch(owner_chat, '42', 'câu 1', {})
    await asyncio.sleep(0)
    await owner._dispatch(owner_chat, '42', 'câu 2', {})
    owner_posts = owner_chat.texts()
    report(
        "chủ: no more 'Đang xử lý câu trước', an acknowledgement instead",
        not any('câu trước' in text for text in owner_posts)
        and any(text[:1] in ('↪', '📥') for text in owner_posts),
    )
    owner_gate.set()
    await settle(owner, '42')
    report('chủ: the message sent meanwhile is not lost', owner_seen == ['câu 1', 'câu 2'])


async def check_queue_cap():
    gate = asyncio.Event()

    async def answer(text, meta, progress):
        await gate.wait()
        return 'xong'

    telegram = RecordingTelegram()
    bot = customer_bot(answer)
    await bot._dispatch(telegram, '42', 'câu đầu', {})
    for n in range(30):
        await bot._dispatch(telegram, '42', f'spam {n}', {})
    waiting = bot._cho['42']['texts']
    report('hàng chờ có TRẦN, người lạ spam không làm phình bộ nhớ', len(waiting) <= 5)
    report('giữ mấy câu ĐẦU (câu hỏi thật thường nằm ở đó)', waiting[0] == 'spam 0')
    gate.set()
    await settle(bot, '42')


# ----- 3. a crashed turn: the customer gets nothing, the owner sees the error ---------------------


async def check_crashed_turn():
    async def crash(text, meta, progress):
        raise ValueError('engine bể')

    telegram = RecordingTelegram()
    await customer_bot(crash)._handle_turn(telegram, '42', 'hỏi')
    await asyncio.sleep(0)
    posted = telegram.texts()
    report(
        'khách: không lộ tên lớp ngoại lệ',
        not any('ValueError' in text or '⚠' in text for text in posted),
    )
    report(
        'khách: trục trặc kỹ thuật không gửi gì, kể cả câu xin lỗi',
        posted == [] and CAU_LOI_NGUOI_THAT not in posted,
    )

    owner_chat = RecordingTelegram()
    await owner_bot(crash)._handle_turn(owner_chat, '42', 'hỏi')
    report(
        'chủ: vẫn thấy nguyên lỗi kỹ thuật để còn sửa',
        any('ValueError' in text for text in owner_chat.texts()),
    )


# ----- 4. an empty answer: silence, not "(không có nội dung)" -------------------------------------


async def check_empty_answer():
    telegram = RecordingTelegram()
    bot = customer_bot(None)
    for blank in ('', '   '):
        await bot._send(telegram, '42', blank)
    report('khách: câu rỗng thì không gửi gì cả', telegram.texts() == [])

    owner_chat = RecordingTelegram()
    await owner_bot(None)._send(owner_chat, '42', '')
    report(
        "chủ: giữ '(không có nội dung)' để lỗi không bị nuốt",
        owner_chat.texts() == ['(không có nội dung)'],
    )


# ----- 5. /stop also drops the queue --------------------------------------------------------------


async def check_stop_drops_queue():
    gate = asyncio.Event()
    seen = []

    async def answer(text, meta, progress):
        seen.append(text)
        await gate.wait()
        return 'xong'

    telegram = RecordingTelegram()
    bot = customer_bot(answer)
    await bot._dispatch(telegram, '42', 'câu 1', {})
    await asyncio.sleep(0)  # let turn 1 really start before it is cut
    await bot._dispatch(telegram, '42', 'câu 2', {})
    await bot._dispatch(telegram, '42', '/stop', {})
    await settle(bot, '42')
    report('bảo dừng thì dừng hẳn, không trả lời nốt phần đang chờ', seen == ['câu 1'])
    report(
        "khách: không lộ câu máy '⏹ Đã dừng.'", not any('⏹' in text for text in telegram.texts())
    )


# ----- 6. not addressed: no "typing…" and no engine turn spent ------------------------------------
# Seen in a Zalo group: once the bot joined, every message showed it typing. The cause was in
# `_dispatch`: precheck returns `{}` to mean "blocked, say nothing", but the gate tested `if chan:`,
# and an empty dict is falsy, so the turn went ahead. Besides the visible typing, every group message
# burned a real engine turn whose answer was thrown away.


async def run_in_group(precheck, text, calls):
    async def answer(message, meta, progress):
        calls.append(message)
        return 'lẽ ra không được chạy'

    telegram = RecordingTelegram()
    bot = customer_bot(answer, precheck_fn=precheck)
    await bot._dispatch(telegram, '-100', text, {})
    await settle(bot, '-100')
    return telegram


async def check_not_addressed_stays_quiet():
    calls = []
    # {} = blocked, and nothing to say.
    quiet = await run_in_group(
        lambda text, meta: {}, 'hai người trong nhóm nói chuyện với nhau', calls
    )
    report('không gọi tên bot: KHÔNG tốn lượt engine', calls == [])
    report("không gọi tên bot: KHÔNG hiện 'đang nhập…'", 'sendChatAction' not in quiet.methods())
    report('không gọi tên bot: không gửi tin nào', quiet.texts() == [])

    # Blocked WITH a sentence (group not switched on): that sentence is sent, still no engine turn.
    not_enabled = await run_in_group(
        lambda text, meta: {'reply': 'Em chưa được bật ạ.'}, 'naota ơi', calls
    )
    report(
        'nhóm chưa bật: nói đúng một câu, không gọi engine',
        calls == [] and not_enabled.texts() == ['Em chưa được bật ạ.'],
    )

    # None = go ahead, the only case allowed to show "typing…".
    addressed = await run_in_group(lambda text, meta: None, '@naota giá bao nhiêu', calls)
    report(
        "có gọi tên bot: mới chạy lượt và mới hiện 'đang nhập…'",
        calls == ['@naota giá bao nhiêu'] and 'sendChatAction' in addressed.methods(),
    )

    # A precheck that raises must let the turn run, never swallow the customer's message.
    def broken_precheck(text, meta):
        raise RuntimeError('precheck hỏng')

    await run_in_group(broken_precheck, 'câu của khách', calls)
    report(
        'precheck hỏng thì vẫn trả lời, không nuốt câu của khách',
        calls == ['@naota giá bao nhiêu', 'câu của khách'],
    )


def server_source(name):
    return (Path(SERVER) / name).read_text(encoding='utf-8')


def check_precheck_contract():
    # The precheck gate lives in `bot_gateway._dispatch`, shared by Telegram and Zalo. Only real code
    # lines are compared: a comment retelling the old truthiness bug is allowed, since a test that also
    # matched comments would forbid writing down why the fix was made.
    code_lines = [
        line.strip()
        for line in server_source('bot_gateway.py').split('\n')
        if not line.strip().startswith('#')
    ]
    report(
        'cổng precheck so với None, không so truthy (dict rỗng vẫn phải chặn)',
        'if verdict is None:' in code_lines
        and 'if verdict:' not in code_lines
        and 'if not verdict:' not in code_lines,
    )
    report(
        "bot chuyên trách vẫn dùng {} để nói 'chặn mà không nói gì'",
        'return {}  # nobody called the bot: silence' in server_source('chatbot_runtime.py'),
    )


# ----- 7. dedicated bots really get this mode -----------------------------------------------------


def check_wiring():
    report(
        'chatbot_runtime bật giau_trang_thai cho bot khách',
        "'giau_trang_thai': True" in server_source('chatbot_runtime.py'),
    )
    report(
        'mặc định của lớp TelegramBot vẫn là KHÔNG giấu (bot của chủ)',
        'giau_trang_thai=False' in server_source('telegram_bot.py'),
    )
    report(
        'không dùng em dash trong câu nói với khách (luật CLAUDE.md)',
        chr(0x2014) not in CAU_LOI_NGUOI_THAT,
    )


async def run_all():
    await check_no_status_messages()
    await check_busy_queues()
    await check_queue_cap()
    await check_crashed_turn()
    await check_empty_answer()
    await check_stop_drops_queue()
    await check_not_addressed_stays_quiet()
    check_precheck_contract()
    check_wiring()


asyncio.run(run_all())

if failures:
    raise SystemExit(f'\nFAIL - test_bot_noi_nhu_nguoi: {len(failures)} lỗi')
print('\nOK - test_bot_noi_nhu_nguoi: tất cả pass')
