"""When the engine prints a lost sign-in as its answer, a customer must never receive it.

    python tests/run.py bot_signin_answer     (offline: no real CLI, Telegram is faked)

This happened for real. In a four-person customer Telegram group, the bot "Naota Shop" quoted a
member and replied with:

    Failed to authenticate: this login reached its time limit and cannot be renewed. Run claude auth
    login to sign in again, or use claude setup-token and set CLAUDE_CODE_OAUTH_TOKEN for unattended jobs

A system notice like that has no place in a bot's chat. Claude Code emits the sentence as the
ANSWER (a `final` event) rather than as an error, so every guard that looked for an error string
missed it, and so did the last gate before sending."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-bot-signin-'))
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import main  # noqa: E402
import model_routing  # noqa: E402
import signin_loss  # noqa: E402
from telegram_bot import TelegramBot  # noqa: E402

failures = []

# Word for word what the bot posted in the owner's screenshot.
SHOT_TEXT = (
    'Failed to authenticate: this login reached its time limit and cannot be renewed. Run claude auth login to '
    'sign in again, or use claude setup-token and set CLAUDE_CODE_OAUTH_TOKEN for unattended jobs'
)
CLAUDE_PROV = 'anthropic-cli'
SHOP_REPLY = 'Dạ, shop còn hàng ạ.'
SUPPORT_ADVICE = 'Please log out and sign in again.'


def record(label, passed, detail=''):
    note = f'  [{detail}]' if not passed and detail else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


class AttributePatcher:
    """A tiny stand-in for pytest's monkeypatch when the file runs on its own."""

    def __init__(self):
        self._saved = []

    def setattr(self, target, name, value):
        self._saved.append((target, name, getattr(target, name)))
        setattr(target, name, value)

    def undo(self):
        while self._saved:
            target, name, original = self._saved.pop()
            setattr(target, name, original)


def clear_routing_marks():
    model_routing.clear_rest(CLAUDE_PROV, 'main')
    for marks in (main._PIN_LIMITED, main._SIGNED_OUT, main._SIGNED_OUT_TOLD):
        marks.clear()


def check_detector():
    """signin_loss.is_signin_answer must be strict: only real sign-in notices count."""
    looks_like_signin = signin_loss.is_signin_answer
    record(
        'CANARY: the sentence in the screenshot is a sign-in failure',
        looks_like_signin(SHOT_TEXT),
    )
    older_claude_lines = (
        'Not logged in · Please run /login',
        'Failed to authenticate: OAuth session expired and could not be refreshed',
        'OAuth token has expired. Please obtain a new token or refresh your existing token.',
    )
    record(
        "Claude Code's older sentences too",
        all(looks_like_signin(line) for line in older_claude_lines),
    )
    codex_refusal = (
        'Your access token could not be refreshed because your refresh token was already used. '
        'Please log out and sign in again.'
    )
    record("Codex's refusal printed as an answer", looks_like_signin(codex_refusal))
    record('with a leading warning sign or spaces', looks_like_signin('  ⚠ ' + SHOT_TEXT))
    record("a support bot's real advice is still sent", not looks_like_signin(SUPPORT_ADVICE))
    record(
        'and in Vietnamese too',
        not looks_like_signin('Dạ anh chị đăng xuất rồi sign in again giúp em nhé ạ.'),
    )
    record(
        'an ordinary answer is left alone',
        not looks_like_signin('Dạ bên em còn hàng, anh chị cần mấy cái ạ?'),
    )
    quoting_answer = (
        'Dạ khi máy báo "'
        + SHOT_TEXT
        + '" thì anh mở terminal gõ lệnh đăng nhập lại ạ. '
        + 'Ngoài ra ' * 40
    )
    record(
        'a long answer that quotes the sentence is left alone',
        not looks_like_signin(quoting_answer),
    )
    record(
        "an MCP server's 401 is not the plan's sign-in",
        not looks_like_signin('MCP server zalo: 401 Unauthorized, run /login'),
    )
    record('empty is nothing', not looks_like_signin('') and not looks_like_signin(None))


def check_last_gate():
    """chatbot_runtime.engine_notice is the final filter in front of every channel."""
    notice = chatbot_runtime.engine_notice
    record(
        "CANARY: engine_notice catches the screenshot's sentence", notice(SHOT_TEXT) == SHOT_TEXT
    )
    record(
        'engine_notice still catches the older ones',
        bool(notice('Not logged in · Please run /login'))
        and bool(notice('Invalid API key · Please run /login')),
    )
    record(
        "engine_notice catches 'API key not found' and an OAuth line",
        bool(notice('API key not found')) and bool(notice('OAuth token has expired.')),
    )
    record(
        'engine_notice leaves a real reply alone',
        not notice('Dạ còn hàng ạ, anh chị lấy size nào?'),
    )
    record("engine_notice leaves a support bot's advice alone", not notice(SUPPORT_ADVICE))
    record(
        "engine_notice leaves a tech bot's answer about OAuth alone",
        not notice('OAuth token là mã truy cập tạm thời, anh chị không cần lo ạ.'),
    )


def check_bot_stream():
    """The bot's own reading of the engine stream turns the sentence into an error."""

    async def one_text_stream(text):
        yield {'type': 'meta', 'model': 'sonnet'}
        yield {'type': 'text', 'content': text}

    async def ignore_progress(_line):
        pass

    def read_stream(text):
        return asyncio.run(
            main._bot_doc_stream(
                one_text_stream(text),
                progress=ignore_progress,
                runtime_trace=None,
                prov=CLAUDE_PROV,
                api_model='sonnet',
            )
        )

    answer, errors = read_stream(SHOT_TEXT)
    record(
        "CANARY: the bot's turn has no answer when the CLI printed a lost sign-in",
        answer == '',
        answer,
    )
    record(
        "the sentence is the turn's error",
        bool(errors) and errors[0] == SHOT_TEXT,
        str(errors),
    )
    answer, errors = read_stream('Dạ còn hàng ạ.')
    record(
        'an ordinary answer stays the answer',
        answer == 'Dạ còn hàng ạ.' and not errors,
        str((answer, errors)),
    )


SALES_BOT = {
    'id': 'b1',
    'slug': 'shop',
    'brain': 'brain',
    'muc_quyen': 'full',
    'agent': {'brain': 'brain', 'slug': 'sales'},
}


def check_signin_answer_helper():
    """main._tg_signin_answer decides whether a finished answer is really a lost sign-in."""
    classify = main._tg_signin_answer
    failed_turn = '⚠ ' + SHOT_TEXT

    def as_answer(text, files=()):
        return {'text': text, 'files': list(files)}

    record(
        "a bot's dict answer that is the sentence becomes the failed turn",
        classify(as_answer(SHOT_TEXT), CLAUDE_PROV, bot=SALES_BOT) == failed_turn,
    )
    record(
        'after a tool ran it is left alone',
        isinstance(classify(as_answer(SHOT_TEXT), CLAUDE_PROV, bot=SALES_BOT, acted=True), dict),
    )
    record(
        'an answer with files is left alone',
        isinstance(classify(as_answer(SHOT_TEXT, ['/x.png']), CLAUDE_PROV, bot=SALES_BOT), dict),
    )
    record(
        "a bot's real advice is left alone",
        isinstance(classify(as_answer(SUPPORT_ADVICE), CLAUDE_PROV, bot=SALES_BOT), dict),
    )
    record(
        "the owner's turn is recognised too",
        classify(as_answer(SHOT_TEXT), CLAUDE_PROV) == failed_turn,
    )
    record(
        'an error string passes through',
        classify('⚠ boom', CLAUDE_PROV, bot=SALES_BOT) == '⚠ boom',
    )


def check_channel_turns(patcher):
    """Full channel turns through main._tg_answer, with the engine faked."""
    check_signin_answer_helper()

    settings = {
        'order': [CLAUDE_PROV, 'groq'],
        'main': {'provider': CLAUDE_PROV, 'model': 'sonnet'},
        'groq_api_key': 'gsk_test',
        'profiles': {'groq': {'model': 'llama-4', 'reasoning': 'off'}},
    }
    connected = [CLAUDE_PROV, 'groq']
    claude_route = (CLAUDE_PROV, 'cli', '', 'sonnet')

    async def no_warning(*_a, **_k):
        return ''

    patcher.setattr(main.cfgmod, 'read_settings', lambda: {'model': settings})
    patcher.setattr(main, '_routing_connected_ids', lambda _s: list(connected))
    patcher.setattr(main.inbox, 'add', lambda text, **kw: {})
    patcher.setattr(main, '_record_quality_shadow', lambda *a, **k: None)
    patcher.setattr(main, '_chat_provider_bot', lambda _m, _b: claude_route)
    patcher.setattr(main, '_chat_provider_kenh', lambda _m, _c, _k='': claude_route)
    patcher.setattr(main, '_canh_bao_hua_suong', no_warning)

    providers_tried = []
    progress_lines = []

    async def fake_engine(text, meta, progress, *, prov, **_kw):
        providers_tried.append(prov)
        if prov == CLAUDE_PROV:
            # This mirrors the Claude Code branch of `_tg_answer_engine`: the CLI's sentence comes
            # back as a normal answer.
            return {'text': SHOT_TEXT, 'files': []}
        return {'text': SHOP_REPLY, 'files': []}

    async def keep_progress(line):
        progress_lines.append(line)

    def answer(text, chat_id, bot=None):
        extra = {'bot': bot} if bot is not None else {}
        return asyncio.run(
            main._tg_answer(
                text,
                {'chat_id': chat_id},
                keep_progress,
                channel='telegram',
                ghi_kho=False,
                **extra,
            )
        )

    patcher.setattr(main, '_tg_answer_engine', fake_engine)
    clear_routing_marks()
    result = answer('Shop còn hàng không?', 'c1', SALES_BOT)
    record(
        "CANARY: a Full-access bot's turn moves to the next connected model",
        providers_tried == [CLAUDE_PROV, 'groq'],
        str(providers_tried),
    )
    record(
        'the customer gets the real answer',
        isinstance(result, dict) and result.get('text') == SHOP_REPLY,
        str(result),
    )
    record(
        'the customer never sees the sentence or a routing line',
        SHOT_TEXT not in str(result) and not any('↻' in str(line) for line in progress_lines),
        str(progress_lines),
    )
    record(
        'Claude Code is marked signed out, so the next turns start elsewhere',
        main._signed_out_until(CLAUDE_PROV) > 0,
    )

    # With nothing else connected the turn fails, and the bot layer already keeps failed turns
    # away from customers.
    clear_routing_marks()
    providers_tried.clear()
    connected[:] = [CLAUDE_PROV]
    result = answer('Shop còn hàng không?', 'c2', SALES_BOT)
    record(
        "CANARY: no other model -> the bot's turn is a failed turn, not an answer",
        isinstance(result, str),
        str(result),
    )

    # The owner's own channel gets a plain explanation of the fix instead of the CLI's terminal tip.
    clear_routing_marks()
    result = answer('Doanh thu hôm nay?', 'owner1')
    record(
        'owner channel: told the sign-in was lost and where to sign in again',
        isinstance(result, str)
        and 'Models' in result
        and ('mất đăng nhập' in result or 'lost its sign-in' in result),
        str(result),
    )
    clear_routing_marks()


class FakeResponse:
    status_code = 200
    text = ''

    def __init__(self, data=None):
        self._data = data if data is not None else {'ok': True, 'result': {'message_id': 7}}

    def json(self):
        return self._data


class FakeTelegramClient:
    def __init__(self):
        self.calls = []

    async def post(self, url, json=None, **kw):
        self.calls.append((url.rsplit('/', 1)[-1], json or {}))
        return FakeResponse()

    def sent(self):
        return [
            body.get('text', '').replace('\\', '')
            for method, body in self.calls
            if method == 'sendMessage'
        ]


def check_end_to_end():
    """Replay the screenshot: a Telegram bot whose engine answers with the sign-in sentence."""
    bell = []

    async def engine_before_fix(text, meta, progress, *, channel='', bot=None, **_kw):
        # How the Claude Code branch behaved before the fix: the sentence returned as the answer.
        return {'text': SHOT_TEXT, 'files': []}

    brain_dir = tempfile.mkdtemp(prefix='brain-')
    chatbot_runtime.wire(
        answer=engine_before_fix,
        brain_root=lambda b: brain_dir,
        read_agent=lambda b, slug: ({'name': 'Shop', 'role': 'Trợ lý'}, 'Ngắn gọn.'),
        notify=lambda text: bell.append(text),
    )
    bot_id, create_error = chatbot_store.create_bot(
        {
            'name': 'Naota Shop',
            'agent_slug': 'shop',
            'brain': 'b',
            'token': '1:x',
            'channel': 'telegram',
        }
    )
    record('a test bot is made', bool(bot_id) and not create_error, create_error)
    telegram = FakeTelegramClient()
    telegram_bot = TelegramBot(
        'TOKEN', '', chatbot_runtime._make_answer_fn(bot_id), giau_trang_thai=True
    )
    meta = {
        'chat_id': '-100777',
        'chat_type': 'private',
        'user_name': 'Hà My',
        'user_id': '55',
        'message_id': 901,
        'platform': 'telegram',
    }
    asyncio.run(
        telegram_bot._handle_turn(telegram, '-100777', 'Lãi hôm nay tới 10h15 khoảng 4,71tr', meta)
    )
    record('CANARY: nothing at all is sent to the chat', not telegram.sent(), str(telegram.sent()))
    record("the owner's bell rings once for the failed turn", len(bell) == 1, str(bell))
    record(
        'the bell names the fix: sign in again on the Models page',
        bool(bell) and 'Models' in bell[0] and SHOT_TEXT[:40] in bell[0],
        str(bell),
    )


def run_all(patcher):
    check_detector()
    check_last_gate()
    check_bot_stream()
    check_channel_turns(patcher)
    check_end_to_end()


def test_bot_signin_answer(monkeypatch):
    run_all(monkeypatch)
    assert not failures, failures


if __name__ == '__main__':
    patcher = AttributePatcher()
    try:
        run_all(patcher)
    finally:
        patcher.undo()
    print(('\nFAILED: ' + ', '.join(failures)) if failures else '\nAll passed')
    sys.exit(1 if failures else 0)
