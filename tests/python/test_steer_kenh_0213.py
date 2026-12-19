"""Sending more while Naota is still working, on chat channels (Telegram, Discord, Slack, Lark,
Messenger, Zalo).

An owner bot used to reply "busy, send /stop" and drop the new message. bot_gateway now passes it to
the turn in progress (the same steer_inbox the web dashboard uses), and anything that turn never
reads runs as the next turn.

Covered: a turn that reads mid-way (acknowledged as "live", no extra turn), a one-shot engine
(acknowledged as "after", run as the next turn), /stop discarding what was waiting, customer bots
behaving as before, the history sink, two bots sharing one chat id, the Claude Code hook during
channel turns, and the wiring in main.py.

Run:
    python tests/run.py steer_kenh
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-steer-kenh-'))

import steer_inbox as si  # noqa: E402
from telegram_bot import TelegramBot  # noqa: E402

failed_names = []
ACK_MARKS = ('↪', '📥')  # "joined the running turn" and "queued for right after"


def check(name, passed):
    print(('ok   ' if passed else 'FAIL ') + name)
    if not passed:
        failed_names.append(name)


class FakeReply:
    def __init__(self, payload=None):
        self._payload = payload or {'ok': True, 'result': {'message_id': 1}}

    def json(self):
        return self._payload


class FakeTelegramApi:
    """Records every Bot API call the bot makes."""

    def __init__(self):
        self.calls = []

    async def post(self, url, json=None, **kw):
        method = url.rsplit('/', 1)[-1]
        self.calls.append((method, json or {}))
        return FakeReply()

    async def get(self, url, params=None, **kw):
        return FakeReply({'ok': True, 'result': []})

    def texts(self):
        return [body.get('text', '') for method, body in self.calls if method == 'sendMessage']

    def acks(self):
        return [text for text in self.texts() if text[:1] in ACK_MARKS]


async def wait_until_idle(bot, chat_id, rounds=400):
    for _ in range(rounds):
        await asyncio.sleep(0.005)
        if not bot._busy(chat_id) and not bot._cho.get(chat_id):
            return


async def send_burst(bot, api, chat_id, first, *more):
    """First message starts a turn; the rest arrive while it is still running."""
    await bot._dispatch(api, chat_id, first, {})
    await asyncio.sleep(0)
    for text in more:
        await bot._dispatch(api, chat_id, text, {})


async def check_live_turn():
    """The engine reads the inbox at its next step, so the message joins the running turn."""
    release = asyncio.Event()
    prompts, notes, history = [], [], []

    async def answer(text, meta, progress):
        prompts.append(text)
        si.INBOX.set_sink(si.current_sid(), lambda texts: history.extend(texts))
        await release.wait()
        notes.append(si.INBOX.take_note_current())  # what a tool loop or the Claude hook does
        return 'xong'

    api = FakeTelegramApi()
    bot = TelegramBot('TOKEN', '', answer)
    await send_burst(bot, api, '42', 'soạn báo cáo tuần', 'thêm phần so với tuần trước')
    acks = api.acks()
    check(
        'live: the owner gets one short acknowledgement',
        len(acks) == 1 and acks[0].startswith('↪'),
    )
    check("live: no more 'busy, send /stop'", not any('/stop' in text for text in api.texts()))
    release.set()
    await wait_until_idle(bot, '42')
    check(
        'live: the running turn read the message, fenced',
        notes and 'thêm phần so với tuần trước' in notes[0] and '<<<' in notes[0],
    )
    check('live: no second turn for a message already read', prompts == ['soạn báo cáo tuần'])
    check(
        'live: the read message went to the chat history',
        history == ['thêm phần so với tuần trước'],
    )
    check('live: the inbox is closed after the turn', not si.INBOX.running(bot._steer_sid('42')))


async def check_after_turn():
    """One-shot engines (Grok, Antigravity, Codex exec) cannot read mid-way; the message runs next."""
    release = asyncio.Event()
    prompts = []

    async def answer(text, meta, progress):
        prompts.append(text)
        if len(prompts) == 1:
            si.INBOX.set_live(si.current_sid(), False)
            await release.wait()
        return 'xong'

    api = FakeTelegramApi()
    bot = TelegramBot('TOKEN', '', answer)
    await send_burst(bot, api, '7', 'viết bài đăng', 'ngắn thôi', 'kèm hashtag')
    acks = api.acks()
    check(
        'after: acknowledged as handled right after',
        len(acks) == 2 and all(text.startswith('📥') for text in acks),
    )
    release.set()
    await wait_until_idle(bot, '7')
    check(
        'after: both messages run as ONE next turn, in order',
        prompts == ['viết bài đăng', 'ngắn thôi\nkèm hashtag'],
    )


async def check_stop_discards_waiting():
    release = asyncio.Event()
    prompts = []

    async def answer(text, meta, progress):
        prompts.append(text)
        si.INBOX.set_live(si.current_sid(), False)
        await release.wait()
        return 'xong'

    api = FakeTelegramApi()
    bot = TelegramBot('TOKEN', '', answer)
    await send_burst(bot, api, '9', 'câu 1', 'câu 2', '/stop')
    release.set()
    await wait_until_idle(bot, '9')
    check('/stop: what was waiting does not run afterwards', prompts == ['câu 1'])


async def check_customer_bot_unchanged():
    release = asyncio.Event()
    prompts, inbox_ids = [], []

    async def answer(text, meta, progress):
        prompts.append(text)
        inbox_ids.append(si.current_sid())
        if len(prompts) == 1:
            await release.wait()
        return 'Dạ'

    api = FakeTelegramApi()
    bot = TelegramBot('TOKEN', '', answer, giau_trang_thai=True)
    await send_burst(bot, api, '5', 'còn hàng không', 'size M')
    check('customer bot: no acknowledgement, stays human', not api.acks())
    release.set()
    await wait_until_idle(bot, '5')
    check(
        'customer bot: no inbox, merged into the next turn as before',
        inbox_ids[0] == '' and prompts == ['còn hàng không', 'size M'],
    )


async def check_two_bots_same_chat():
    first_bot = TelegramBot('A', '', None)
    second_bot = TelegramBot('B', '', None)
    check(
        'two bots with the same chat id use different inboxes',
        first_bot._steer_sid('1') != second_bot._steer_sid('1'),
    )


async def check_claude_hook():
    import claude_sdk_engine as cse

    def bare_engine(tag):
        engine = cse.ClaudeSDK.__new__(cse.ClaudeSDK)
        engine.tag = tag
        return engine

    channel_engine = bare_engine('telegram:42')
    check(
        'claude: a channel turn without an open inbox gets no hook',
        not channel_engine._steer_on(),
    )
    inbox_id = 'kenh:test:42'
    token = si.INBOX.open(inbox_id)
    try:
        hook_enabled = channel_engine._steer_on()
        si.INBOX.put(inbox_id, 'dùng số liệu tháng 9')
        hook_out = await channel_engine._steer_hook({'hook_event_name': 'PostToolUse'}, 't1', None)
    finally:
        si.INBOX.close(inbox_id, token=token)
    check('claude: a channel turn with an open inbox gets the hook', hook_enabled)
    extra_context = hook_out.get('hookSpecificOutput', {}).get('additionalContext', '')
    check(
        'claude: the hook reads the channel inbox of this context',
        'số liệu tháng 9' in extra_context,
    )

    background_engine = bare_engine('loop:bao-cao')
    token = si.INBOX.open(inbox_id)
    try:
        check(
            'claude: a background fork never steers, even inside a turn context',
            not background_engine._steer_on(),
        )
    finally:
        si.INBOX.close(inbox_id, token=token)


async def run_all():
    for scenario in (
        check_live_turn,
        check_after_turn,
        check_stop_discards_waiting,
        check_customer_bot_unchanged,
        check_two_bots_same_chat,
        check_claude_hook,
    ):
        await scenario()


asyncio.run(run_all())

# Wiring in main.py and bot_gateway.py.
main_py = (SERVER / 'main.py').read_text(encoding='utf-8')
engine_start = main_py.index('async def _tg_answer_engine(')
engine_body = main_py[engine_start : main_py.index('\nasync def ', engine_start + 10)]
check(
    'main: a channel turn hands read messages to its stored session',
    'steer_inbox.INBOX.set_sink(steer_inbox.current_sid()' in main_py,
)
fast_start = main_py.index('async def _channel_fast_path(')
fast_body = main_py[fast_start : main_py.index('\nasync def ', fast_start + 10)]
mark_after = 'steer_inbox.INBOX.set_live(steer_inbox.current_sid(), False)'
one_shot_condition = (
    'one_shot = prov in ("grok-cli", "antigravity-cli")\n'
    '    if one_shot or (prov == "openai-oauth" and not codex_steer.enabled()):'
)
check(
    'main: one-shot engines and the fast path say after on channels (Codex only with its switch off)',
    engine_body.count(mark_after) == 1
    and one_shot_condition in engine_body
    and fast_body.count(mark_after) == 1
    and '_channel_fast_path(' in engine_body,
)
gateway_py = (SERVER / 'bot_gateway.py').read_text(encoding='utf-8')
check('gateway: no long dashes', not any(dash in gateway_py for dash in '\u2013\u2014'))

print()
print('FAIL' if failed_names else 'PASS', f'({len(failed_names)} failed)')
raise SystemExit(1 if failed_names else 0)
