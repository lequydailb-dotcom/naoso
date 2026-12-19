"""Background work started by voice stays IN the chat being spoken in, and does not pose as Telegram.

    python tests/run.py viec_nen_giong_dung_khung_chat        (no network)

Two symptoms with ONE root cause:

  1. When a background job finished, its answer carried the TG label: the conversation it
     produced showed up as Telegram in the History bar although the owner was on the dashboard.
  2. Every background job started during a voice chat produced a brand-new conversation, so the
     list filled up with conversations holding one or two messages each.

The root was `_voice_ask_naota`: it ran the main-brain turn through the shared `_tg_answer`
wrapper with a chat_id that was UNIQUE per job (`voice:<sid>:<uuid>`). The wrapper finds its
session by chat_id, an unseen chat_id means no session yet, so `_tg_conv_sid` opened a NEW
conversation record for every job. On top of that `_tg_conv_sid` hard-coded
`channel="telegram"` on every record it made, whatever the real channel was, hence the TG
label on all those stray conversations.

Two fixes, both guarded here:

  * `_tg_conv_sid` takes the real channel and labels the record with it (which also fixes
    Zalo, CLI and dedicated bots, all three were labelled telegram the same way).
  * `_tg_answer` takes `phien_kho` (use this stored session, do not open one) and `ghi_kho`
    (False = only READ that session as context, write nothing), so voice background work runs
    INSIDE the conversation being spoken in while `push_to_chat` stays the only place that
    writes the result: no new session, no double write.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import inspect
import os
import re
import sys
import tempfile
import time

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-vnkc-'))

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import main  # noqa: E402

failures = []


def check(label, passed, detail=None):
    print(
        ('ok   ' if passed else 'FAIL ')
        + label
        + ('' if passed or detail is None else f'  [{detail}]')
    )
    if not passed:
        failures.append(label)


MAIN_SOURCE = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
BRAIN = tempfile.mkdtemp(prefix='naota-vnkc-brain-')
ENGINE_REPLY = 'Xong rồi anh: doanh thu hôm nay 250k.'


class FakeSessionStore:
    """The slice of the session store that saving one turn touches (see test_luu_luot_chat)."""

    def __init__(self):
        self.sessions = {}
        self.messages = []  # (sid, role, content)
        self.titles = []
        self.created_channels = []  # channel of each NEWLY opened session, in order

    def _next_sid(self):
        return f'sid-{len(self.sessions) + 1}'

    def get_or_create(self, session_id, *, brain, engine, model):
        sid = session_id or self._next_sid()
        row = self.sessions.setdefault(sid, {'id': sid, 'msg_count': 0})
        row.update({'brain': brain, 'engine': engine, 'model': model, 'updated_at': time.time()})
        return sid

    def create_session(self, *, brain=None, engine=None, model=None, channel='web', **kw):
        sid = self._next_sid()
        self.sessions[sid] = {
            'id': sid,
            'brain': brain,
            'engine': engine,
            'model': model,
            'channel': channel,
            'updated_at': time.time(),
            'msg_count': 0,
        }
        self.created_channels.append(channel)
        return sid

    def archive_stale(self, channel, before_ts):
        return 0

    def get_session(self, sid):
        return self.sessions.get(sid)

    def get_messages(self, sid):
        return [
            {'role': role, 'content': text} for owner, role, text in self.messages if owner == sid
        ]

    def append_message(self, sid, role, content, tool_calls=None):
        self.messages.append((sid, role, content))
        row = self.sessions.setdefault(sid, {'id': sid, 'msg_count': 0})
        row['msg_count'] = row.get('msg_count', 0) + 1
        row['updated_at'] = time.time()
        return len(self.messages)

    def auto_title(self, sid, first_user_message):
        self.titles.append((sid, first_user_message))

    def set_cli_session_id(self, sid, cli_sid):
        self.sessions.setdefault(sid, {})['cli_session_id'] = cli_sid

    def set_codex_thread_id(self, sid, tid):
        self.sessions.setdefault(sid, {})['codex_thread_id'] = tid

    def clear_codex_thread_id(self, sid):
        self.sessions.setdefault(sid, {}).pop('codex_thread_id', None)

    def channel_of(self, sid):
        return self.get_session(sid)['channel']


async def return_nothing(*args, **kwargs):
    return None


def install_fakes():
    """Swap every outside dependency of `_tg_answer` for a fake.

    Returns (store, engine_view); engine_view records what the fake engine was handed."""
    store = FakeSessionStore()
    engine_view = {'lich_su': None, 'hoi': None}

    async def fake_engine(text, meta, progress, **kw):
        # Note down the context the wrapper passed in, then answer like a real engine would.
        engine_view['hoi'] = text
        engine_view['lich_su'] = main._tg_lich_su_kho(
            kw.get('store'), kw.get('conv_sid') or '', text
        )[0]
        return {'text': ENGINE_REPLY}

    async def no_promise_warning(brain, chat, text, trace):
        return ''

    main.get_store = lambda: store
    main._tg_answer_engine = fake_engine
    main._chat_provider = lambda mcfg: ('anthropic-cli', 'cli', '', 'opus')
    main._chat_provider_kenh = lambda mcfg, kenh, chat_key='': ('anthropic-cli', 'cli', '', 'opus')
    main._tg_brain = lambda chat_id: BRAIN
    main._brain_root = lambda b: BRAIN
    main.log_conversation = lambda brain, u, j: None
    main.learn_feature.enqueue = return_nothing
    main._canh_bao_hua_suong = no_promise_warning
    main._missing_file_links = lambda root, text: []

    main._TG_SESS.clear()
    main._TG_SID_MAP.clear()
    return store, engine_view


def open_web_chat(store, *messages):
    """A dashboard chat already holding `messages`, given as (role, text) pairs."""
    sid = store.create_session(brain=BRAIN, engine='codex', model='opus', channel='web')
    for role, text in messages:
        store.append_message(sid, role, text)
    return sid


def one_off_key(sid):
    return f'voice:{sid}:abcd1234'


# 1. `_tg_conv_sid` labels the record with the REAL channel. Until this change every record
# said channel="telegram", so Zalo, CLI, dedicated-bot and voice-background conversations all
# showed the TG label in History.
conv_sid_params = inspect.signature(main._tg_conv_sid).parameters
check('_tg_conv_sid nhận được kênh thật', 'channel' in conv_sid_params)
check(
    'mặc định vẫn là telegram (chỗ gọi cũ không đổi nghĩa)',
    conv_sid_params.get('channel') is not None and conv_sid_params['channel'].default == 'telegram',
)

store, _ = install_fakes()
telegram_sid = main._tg_conv_sid(store, main._tg_session('555'), BRAIN, 'cli', 'opus')
check("lượt Telegram vẫn gắn channel='telegram'", store.channel_of(telegram_sid) == 'telegram')

for channel in ('cli', 'zalo', 'bot:ban-hang'):
    store, _ = install_fakes()
    sid = main._tg_conv_sid(
        store, main._tg_session('kh-' + channel), BRAIN, 'cli', 'opus', channel=channel
    )
    check(
        f'kênh {channel!r} KHÔNG bị dán nhãn telegram',
        store.channel_of(sid) == channel,
        store.channel_of(sid),
    )


# 2. `_tg_answer` accepts an existing stored session and a read-only mode.
answer_params = inspect.signature(main._tg_answer).parameters
check('_tg_answer nhận phien_kho', 'phien_kho' in answer_params)
check('_tg_answer nhận ghi_kho', 'ghi_kho' in answer_params)
check(
    'CANARY: vỏ chung vẫn giữ nguyên bốn tham số đầu (kênh CLI canh chuỗi này)',
    'async def _tg_answer(text, meta=None, progress=None, channel="telegram"' in MAIN_SOURCE,
)

# 2a. Defaults are unchanged: it still opens its own session and stores both messages.
store, engine_view = install_fakes()
asyncio.run(main._tg_answer('doanh thu hôm nay?', {'chat_id': '555'}))
check('mặc định: vẫn tự mở một phiên', len(store.sessions) == 1)
check('mặc định: vẫn ghi đủ tin user + assistant', len(store.messages) == 2)

# 2b. With phien_kho and ghi_kho=False: no new session and nothing written.
store, engine_view = install_fakes()
spoken_chat = open_web_chat(
    store,
    ('user', 'kiểm tra giúp anh mã nguồn có nối GitHub không'),
    ('assistant', 'Ừ, để xem ngay.'),
)
sessions_before = len(store.sessions)
messages_before = len(store.messages)

asyncio.run(
    main._tg_answer(
        'kiểm tra mã nguồn có nối GitHub không',
        {'chat_id': 'voice:khung-1:abcd1234'},
        channel='cli',
        phien_kho=spoken_chat,
        ghi_kho=False,
    )
)

check(
    'việc nền KHÔNG đẻ hội thoại mới',
    len(store.sessions) == sessions_before,
    f'{len(store.sessions)} phiên',
)
check(
    'việc nền KHÔNG tự ghi tin nào (push_to_chat mới là nơi ghi)',
    len(store.messages) == messages_before,
    f'{len(store.messages)} tin',
)
check('việc nền không đặt lại tiêu đề khung chat', store.titles == [])
history = engine_view['lich_su']
check(
    'nhưng vẫn ĐỌC được lịch sử của đúng khung chat đó',
    history is not None and len(history) == 2 and 'nối GitHub' in history[0]['content'],
    history,
)
check(
    'không ghi liên kết bền chat->phiên cho khoá dùng một lần',
    not any(chat_key.startswith('voice:') for chat_key in main._TG_SID_MAP),
)


# 3. `_voice_ask_naota` pins its turn to the chat being spoken in.
store, engine_view = install_fakes()
june_chat = open_web_chat(store, ('user', 'tra doanh thu tháng 6 giúp anh'))
background_answer = asyncio.run(
    main._voice_ask_naota('tra doanh thu tháng 6', june_chat, BRAIN, key=one_off_key(june_chat))
)
check('việc nền vẫn trả về nội dung như cũ', '250k' in background_answer, background_answer)
check('và vẫn không đẻ hội thoại nào', len(store.sessions) == 1, len(store.sessions))
check('và không ghi thêm tin nào vào khung chat', len(store.messages) == 1, len(store.messages))


# 3b. What the owner actually sees after one spoken turn plus one background job: a single
# chat with three messages and nothing sprouting next to it. This replays the path that
# `run_voice_turn` and `_voice_bg_task` take.
store, engine_view = install_fakes()
github_chat = open_web_chat(
    store,
    ('user', 'kiểm tra giúp anh mã nguồn có nối GitHub không'),  # what the owner said
    ('assistant', 'Ừ, để xem ngay.'),  # the holding reply
)


async def spoken_turn_with_background_job():
    result = await main._voice_ask_naota(
        'kiểm tra mã nguồn có nối GitHub không', github_chat, BRAIN, key=one_off_key(github_chat)
    )
    # `push_to_chat` is the ONLY place that writes a background result into the store.
    main._CHAT_RUNTIME.publish = return_nothing
    await main.push_to_chat(github_chat, result)


asyncio.run(spoken_turn_with_background_job())

check(
    'cả lượt nói lẫn việc nền nằm trong ĐÚNG MỘT khung chat',
    len(store.sessions) == 1 and list(store.sessions)[0] == github_chat,
    list(store.sessions),
)
chat_messages = [(role, text) for sid, role, text in store.messages if sid == github_chat]
roles = [role for role, _text in chat_messages]
check(
    'khung chat có đúng 3 tin: người nói -> câu chờ -> kết quả',
    len(chat_messages) == 3,
    chat_messages,
)
check(
    "không có tin 'user' giả nào mang câu máy tự đặt ra",
    roles == ['user', 'assistant', 'assistant'],
    roles,
)
check(
    'kết quả việc nền ghi đúng MỘT lần, không ghi đôi',
    sum(1 for _role, text in chat_messages if '250k' in text) == 1,
    chat_messages,
)
check(
    'khung chat vẫn mang kênh web, không bị đổi thành telegram',
    store.channel_of(github_chat) == 'web',
    store.channel_of(github_chat),
)


# 4. The one-off session key must be cleaned up. Each background job adds a
# `voice:<sid>:<uuid>` key to `_TG_SESS`, which is only emptied when the Telegram bot restarts:
# an afternoon of talking leaves a hundred dead keys, each still holding a CLI engine object.
match = re.search(
    r'async def _voice_bg_task\([\s\S]*?\n        async def _start_resumed_turn', MAIN_SOURCE
)
bg_task_body = match[0] if match else ''
check('nhấc được thân _voice_bg_task', bool(bg_task_body))
check(
    'việc nền xong thì dọn khoá phiên dùng một lần khỏi _TG_SESS',
    '_TG_SESS.pop(' in bg_task_body,
    bg_task_body[-400:] if bg_task_body else '',
)
check('kết quả vẫn đi về khung chat bằng push_to_chat', 'push_to_chat(conv_sid' in bg_task_body)
check(
    'việc nền vẫn ghim vào khung chat đang nói (phien_kho=conv_sid)',
    re.search(r'_voice_ask_naota\(request, conv_sid, brain,', bg_task_body) is not None,
)
check(
    '_voice_ask_naota truyền phiên kho xuống vỏ chung',
    re.search(r'phien_kho=.{0,30}conv_sid', MAIN_SOURCE) is not None,
)

print(('\n%d FAIL' % len(failures)) if failures else '\nTat ca OK')
raise SystemExit(1 if failures else 0)
