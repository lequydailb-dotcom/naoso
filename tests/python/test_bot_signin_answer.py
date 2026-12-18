"""A lost sign-in printed AS the answer never reaches a customer.

    python tests/run.py bot_signin_answer     (no network, no real CLI, fake Telegram)

Seen in use, in a customer Telegram group with four members: the bot "Naota Shop" quoted a member
and posted, as its reply:

    Failed to authenticate: this login reached its time limit and cannot be renewed. Run claude auth
    login to sign in again, or use claude setup-token and set CLAUDE_CODE_OAUTH_TOKEN for unattended jobs

System notices like this must never reach a bot's chat. Claude Code prints that sentence as the
ANSWER (a `final`), not as an error, so every guard that waits for an error string let it through,
and the last gate failed as well."""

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

_failures = []


# Exactly what the bot posted in the owner's screenshot.
SHOT_TEXT = (
    'Failed to authenticate: this login reached its time limit and cannot be renewed. Run claude auth login to '
    'sign in again, or use claude setup-token and set CLAUDE_CODE_OAUTH_TOKEN for unattended jobs'
)
CLAUDE_PROV = 'anthropic-cli'


def record(label, cond, detail=''):
    print(('ok   ' if cond else 'FAIL ') + label + (f'  [{detail}]' if not cond and detail else ''))
    if not cond:
        _failures.append(label)


class _Patch:
    def __init__(self):
        self._undo = []

    def setattr(self, target, label, value):
        self._undo.append((target, label, getattr(target, label)))
        setattr(target, label, value)

    def undo(self):
        for target, label, old in reversed(self._undo):
            setattr(target, label, old)


def _reset_state():
    model_routing.clear_rest(CLAUDE_PROV, 'main')
    for store in (main._PIN_LIMITED, main._SIGNED_OUT, main._SIGNED_OUT_TOLD):
        store.clear()


# Part 1: the strict detector.
def _detector():
    is_signin = signin_loss.is_signin_answer
    record('CANARY: the sentence in the screenshot is a sign-in failure', is_signin(SHOT_TEXT))
    record(
        "Claude Code's older sentences too",
        is_signin('Not logged in · Please run /login')
        and is_signin('Failed to authenticate: OAuth session expired and could ' 'not be refreshed')
        and is_signin(
            'OAuth token has expired. Please obtain a new token or refresh your existing token.'
        ),
    )
    record(
        "Codex's refusal printed as an answer",
        is_signin(
            'Your access token could not be refreshed because your refresh token was already used. '
            'Please log out and sign in again.'
        ),
    )
    record('with a leading warning sign or spaces', is_signin('  ⚠ ' + SHOT_TEXT))
    record(
        "a support bot's real advice is still sent",
        not is_signin('Please log out and sign in again.'),
    )
    record(
        'and in Vietnamese too',
        not is_signin('Dạ anh chị đăng xuất rồi sign in again giúp em nhé ạ.'),
    )
    record(
        'an ordinary answer is left alone',
        not is_signin('Dạ bên em còn hàng, anh chị cần mấy cái ạ?'),
    )
    record(
        'a long answer that quotes the sentence is left alone',
        not is_signin(
            'Dạ khi máy báo "'
            + SHOT_TEXT
            + '" thì anh mở terminal gõ lệnh đăng nhập lại ạ. '
            + 'Ngoài ra ' * 40
        ),
    )
    record(
        "an MCP server's 401 is not the plan's sign-in",
        not is_signin('MCP server zalo: 401 Unauthorized, run /login'),
    )
    record('empty is nothing', not is_signin('') and not is_signin(None))


# Part 2: the last gate before every channel.
def _gate():
    engine_notice_fn = chatbot_runtime.engine_notice
    record(
        "CANARY: engine_notice catches the screenshot's sentence",
        engine_notice_fn(SHOT_TEXT) == SHOT_TEXT,
    )
    record(
        'engine_notice still catches the older ones',
        bool(engine_notice_fn('Not logged in · Please run /login'))
        and bool(engine_notice_fn('Invalid API key · Please run /login')),
    )
    record(
        "engine_notice catches 'API key not found' and an OAuth line",
        bool(engine_notice_fn('API key not found'))
        and bool(engine_notice_fn('OAuth token has expired.')),
    )
    record(
        'engine_notice leaves a real reply alone',
        not engine_notice_fn('Dạ còn hàng ạ, anh chị lấy size nào?'),
    )
    record(
        "engine_notice leaves a support bot's advice alone",
        not engine_notice_fn('Please log out and sign in again.'),
    )
    record(
        "engine_notice leaves a tech bot's answer about OAuth alone",
        not engine_notice_fn('OAuth token là mã truy cập tạm thời, anh chị không cần lo ạ.'),
    )


# Part 3: the bot's own turn.
def _bot_stream():
    async def stream(text):
        yield {'type': 'meta', 'model': 'sonnet'}
        yield {'type': 'text', 'content': text}

    async def progress(_s):
        pass

    async def run(text):
        return await main._bot_doc_stream(
            stream(text),
            progress=progress,
            runtime_trace=None,
            prov=CLAUDE_PROV,
            api_model='sonnet',
        )

    result, err_seen = asyncio.run(run(SHOT_TEXT))
    record(
        "CANARY: the bot's turn has no answer when the CLI printed a lost sign-in",
        result == '',
        result,
    )
    record(
        "the sentence is the turn's error",
        bool(err_seen) and err_seen[0] == SHOT_TEXT,
        str(err_seen),
    )
    result, err_seen = asyncio.run(run('Dạ còn hàng ạ.'))
    record(
        'an ordinary answer stays the answer',
        result == 'Dạ còn hàng ạ.' and not err_seen,
        str((result, err_seen)),
    )


# Part 4: a channel turn.
def _channel_turns(patcher):
    bot = {
        'id': 'b1',
        'slug': 'shop',
        'brain': 'brain',
        'muc_quyen': 'full',
        'agent': {'brain': 'brain', 'slug': 'sales'},
    }
    tg_fn = main._tg_signin_answer
    record(
        "a bot's dict answer that is the sentence becomes the failed turn",
        tg_fn({'text': SHOT_TEXT, 'files': []}, CLAUDE_PROV, bot=bot) == '⚠ ' + SHOT_TEXT,
    )
    record(
        'after a tool ran it is left alone',
        isinstance(tg_fn({'text': SHOT_TEXT, 'files': []}, CLAUDE_PROV, bot=bot, acted=True), dict),
    )
    record(
        'an answer with files is left alone',
        isinstance(tg_fn({'text': SHOT_TEXT, 'files': ['/x.png']}, CLAUDE_PROV, bot=bot), dict),
    )
    record(
        "a bot's real advice is left alone",
        isinstance(
            tg_fn({'text': 'Please log out and sign in again.', 'files': []}, CLAUDE_PROV, bot=bot),
            dict,
        ),
    )
    record(
        "the owner's turn is recognised too",
        tg_fn({'text': SHOT_TEXT, 'files': []}, CLAUDE_PROV) == '⚠ ' + SHOT_TEXT,
    )
    record('an error string passes through', tg_fn('⚠ boom', CLAUDE_PROV, bot=bot) == '⚠ boom')

    m = {
        'order': [CLAUDE_PROV, 'groq'],
        'main': {'provider': CLAUDE_PROV, 'model': 'sonnet'},
        'groq_api_key': 'gsk_test',
        'profiles': {'groq': {'model': 'llama-4', 'reasoning': 'off'}},
    }
    patcher.setattr(main.cfgmod, 'read_settings', lambda: {'model': m})
    connected = [CLAUDE_PROV, 'groq']
    patcher.setattr(main, '_routing_connected_ids', lambda _s: list(connected))
    patcher.setattr(main.inbox, 'add', lambda text, **kw: {})
    patcher.setattr(main, '_record_quality_shadow', lambda *a, **k: None)
    patcher.setattr(main, '_chat_provider_bot', lambda _m, _b: (CLAUDE_PROV, 'cli', '', 'sonnet'))
    patcher.setattr(
        main, '_chat_provider_kenh', lambda _m, _c, _k='': (CLAUDE_PROV, 'cli', '', 'sonnet')
    )

    async def quiet(*_a, **_k):
        return ''

    patcher.setattr(main, '_canh_bao_hua_suong', quiet)
    call_log, line_log = [], []

    async def fake_engine(text, meta, progress, *, prov, **_kw):
        call_log.append(prov)
        if prov == CLAUDE_PROV:
            # What the Claude Code branch of `_tg_answer_engine` returns: the CLI's own sentence as the answer.
            return {'text': SHOT_TEXT, 'files': []}
        return {'text': 'Dạ, shop còn hàng ạ.', 'files': []}

    async def progress(s):
        line_log.append(s)

    patcher.setattr(main, '_tg_answer_engine', fake_engine)
    _reset_state()
    result = asyncio.run(
        main._tg_answer(
            'Shop còn hàng không?',
            {'chat_id': 'c1'},
            progress,
            channel='telegram',
            bot=bot,
            ghi_kho=False,
        )
    )
    record(
        "CANARY: a Full-access bot's turn moves to the next connected model",
        call_log == [CLAUDE_PROV, 'groq'],
        str(call_log),
    )
    record(
        'the customer gets the real answer',
        isinstance(result, dict) and result.get('text') == 'Dạ, shop còn hàng ạ.',
        str(result),
    )
    record(
        'the customer never sees the sentence or a routing line',
        SHOT_TEXT not in str(result) and not any('↻' in str(s) for s in line_log),
        str(line_log),
    )
    record(
        'Claude Code is marked signed out, so the next turns start elsewhere',
        main._signed_out_until(CLAUDE_PROV) > 0,
    )

    # No other model is available: the turn fails, and a failed turn is exactly what the bot layer keeps
    # away from the customer.
    _reset_state()
    call_log.clear()
    connected[:] = [CLAUDE_PROV]
    result = asyncio.run(
        main._tg_answer(
            'Shop còn hàng không?',
            {'chat_id': 'c2'},
            progress,
            channel='telegram',
            bot=bot,
            ghi_kho=False,
        )
    )
    record(
        "CANARY: no other model -> the bot's turn is a failed turn, not an answer",
        isinstance(result, str),
        str(result),
    )

    # The owner's own channel gets a plain sentence naming the fix, not the CLI's advice about a terminal.
    _reset_state()
    result = asyncio.run(
        main._tg_answer(
            'Doanh thu hôm nay?', {'chat_id': 'owner1'}, progress, channel='telegram', ghi_kho=False
        )
    )
    record(
        'owner channel: told the sign-in was lost and where to sign in again',
        isinstance(result, str)
        and 'Models' in result
        and ('mất đăng nhập' in result or 'lost its sign-in' in result),
        str(result),
    )
    _reset_state()


# Part 5: end to end, as in the screenshot.
class _Resp:
    status_code = 200
    text = ''

    def __init__(self, data=None):
        self._d = data if data is not None else {'ok': True, 'result': {'message_id': 7}}

    def json(self):
        return self._d


class _FakeTelegram:
    def __init__(self):
        self.calls = []

    async def post(self, url, json=None, **kw):
        self.calls.append((url.rsplit('/', 1)[-1], json or {}))
        return _Resp()

    def sent(self):
        return [j.get('text', '').replace('\\', '') for m, j in self.calls if m == 'sendMessage']


def _end_to_end():
    bell_log = []

    async def engine(text, meta, progress, *, channel='', bot=None, **_kw):
        # The Claude Code branch as it was before this fix: the sentence came back as the answer.
        return {'text': SHOT_TEXT, 'files': []}

    brain = tempfile.mkdtemp(prefix='brain-')
    chatbot_runtime.wire(
        answer=engine,
        brain_root=lambda b: brain,
        read_agent=lambda b, slug: ({'name': 'Shop', 'role': 'Trợ lý'}, 'Ngắn gọn.'),
        notify=lambda text: bell_log.append(text),
    )
    bid, err = chatbot_store.create_bot(
        {
            'name': 'Naota Shop',
            'agent_slug': 'shop',
            'brain': 'b',
            'token': '1:x',
            'channel': 'telegram',
        }
    )
    record('a test bot is made', bool(bid) and not err, err)
    tg = _FakeTelegram()
    tb = TelegramBot('TOKEN', '', chatbot_runtime._make_answer_fn(bid), giau_trang_thai=True)
    meta = {
        'chat_id': '-100777',
        'chat_type': 'private',
        'user_name': 'Hà My',
        'user_id': '55',
        'message_id': 901,
        'platform': 'telegram',
    }
    asyncio.run(tb._handle_turn(tg, '-100777', 'Lãi hôm nay tới 10h15 khoảng 4,71tr', meta))
    record('CANARY: nothing at all is sent to the chat', not tg.sent(), str(tg.sent()))
    record("the owner's bell rings once for the failed turn", len(bell_log) == 1, str(bell_log))
    record(
        'the bell names the fix: sign in again on the Models page',
        bool(bell_log) and 'Models' in bell_log[0] and SHOT_TEXT[:40] in bell_log[0],
        str(bell_log),
    )


def main_test(patcher):
    _detector()
    _gate()
    _bot_stream()
    _channel_turns(patcher)
    _end_to_end()


def test_bot_signin_answer(monkeypatch):
    main_test(monkeypatch)
    assert not _failures, _failures


if __name__ == '__main__':
    _mp = _Patch()
    try:
        main_test(_mp)
    finally:
        _mp.undo()
    print(('\nFAILED: ' + ', '.join(_failures)) if _failures else '\nAll passed')
    sys.exit(1 if _failures else 0)
