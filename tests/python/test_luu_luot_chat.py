"""A chat turn must be stored the same way whether it came from the dashboard or Telegram.

    python tests/run.py luu_luot_chat        (no network)

The spec appendix lists three holes caused by two copies of the dispatch code drifting apart:

  (1) Telegram never wrote `usage_store` on the Claude CLI branch or the API branch, so the
      Usage table under counted every Telegram conversation that did not go through Codex.
  (2) Telegram never called `append_message` / `auto_title` / `log_conversation` /
      `learn.enqueue`. Its conversations were missing from `/sessions`, from
      `brain/Memory/conversations` and from self learning: the largest functional gap listed.
  (7) The dashboard skipped `strip_control_blocks` before saving, so raw
      `<!-- NAOTA_ASK ... -->` blocks leaked into the session store and the conversation log,
      which is exactly the corpus self learning reads.

The real `_tg_answer` is called with fake engines, so behaviour is measured rather than code
shape. The AST check at the end makes sure the dashboard branch uses the same save path.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import ast
import asyncio
import os
import sys
import tempfile
import time

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-luuluot-'))

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import main  # noqa: E402

_fails = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        _fails.append(label)


BRAIN = tempfile.mkdtemp(prefix='naota-luuluot-brain-')
ASK_BLOCK = (
    '<!-- NAOTA_ASK: {"question":"Xem kỳ nào?",'
    '"options":[{"label":"Tuần này","desc":"7 ngày"}]} -->'
)


class FakeStore:
    """Every session store method the save path of a single turn reaches."""

    def __init__(self):
        self.sessions = {}
        self.messages = []  # (session id, role, content)
        self.titles = []  # (session id, first user message)

    def session_ids(self):
        return {session_id for session_id, _role, _content in self.messages}

    def roles(self):
        return [role for _sid, role, _content in self.messages]

    def first_reply(self):
        return next((content for _sid, role, content in self.messages if role == 'assistant'), '')

    def get_or_create(self, session_id, *, brain, engine, model):
        session_id = session_id or f'sid-{len(self.sessions) + 1}'
        row = self.sessions.setdefault(session_id, {'id': session_id, 'msg_count': 0})
        row.update({'brain': brain, 'engine': engine, 'model': model, 'updated_at': time.time()})
        return session_id

    def create_session(self, *, brain=None, engine=None, model=None, channel='web', **kw):
        # The Telegram shell rotates sessions (after a long pause or a long thread), so new
        # sessions arrive here instead of through get_or_create(None, ...).
        session_id = f'sid-{len(self.sessions) + 1}'
        self.sessions[session_id] = {
            'id': session_id,
            'brain': brain,
            'engine': engine,
            'model': model,
            'channel': channel,
            'updated_at': time.time(),
            'msg_count': 0,
        }
        return session_id

    def archive_stale(self, channel, before_ts):
        return 0

    def get_session(self, session_id):
        return self.sessions.get(session_id)

    def get_messages(self, session_id):
        return [
            {'role': role, 'content': content}
            for owner, role, content in self.messages
            if owner == session_id
        ]

    def append_message(self, session_id, role, content, tool_calls=None):
        self.messages.append((session_id, role, content))
        row = self.sessions.setdefault(session_id, {'id': session_id, 'msg_count': 0})
        row['msg_count'] = row.get('msg_count', 0) + 1
        row['updated_at'] = time.time()
        return len(self.messages)

    def auto_title(self, session_id, first_user_message):
        self.titles.append((session_id, first_user_message))
        return None

    def set_cli_session_id(self, session_id, cli_session_id):
        self.sessions.setdefault(session_id, {})['cli_session_id'] = cli_session_id

    def set_codex_thread_id(self, session_id, thread_id):
        self.sessions.setdefault(session_id, {})['codex_thread_id'] = thread_id

    def clear_codex_thread_id(self, session_id):
        self.sessions.setdefault(session_id, {}).pop('codex_thread_id', None)


class FakeClaudeCli:
    """Fake Claude engine emitting the events the anthropic-cli branch consumes."""

    def __init__(self, **kw):
        self.system_prompt = ''
        self.model = None
        self.session_id = None

    def reset_session(self):
        self.session_id = None

    async def query(self, prompt):
        yield {'type': 'text', 'content': 'Doanh thu hôm nay 250k.'}
        yield {
            'type': 'final',
            'content': 'Doanh thu hôm nay 250k.\n\n' + ASK_BLOCK,
            'session_id': 'cli-abc',
            'tokens_in': 120,
            'tokens_out': 45,
            'cost_usd': 0.012,
        }


class Recorded:
    """What one fake run captured: store, usage rows, conversation log and learn queue."""

    def __init__(self):
        self.store = FakeStore()
        self.usage = []
        self.log = []
        self.learn = []


def install_fakes(provider, kind, key, model):
    """Swap every outside dependency of _tg_answer for a fake and return the recorder."""
    seen = Recorded()

    async def no_cancel_action(message, brain):
        return None

    async def enqueue_learning(brain, conversation_sid, user, assistant):
        seen.learn.append((brain, conversation_sid, user, assistant))

    main.get_store = lambda: seen.store
    main._chat_provider = lambda mcfg: (provider, kind, key, model)
    main._reasoning_level = lambda mcfg: 'off'
    main._tg_brain = lambda chat_id: BRAIN
    main._brain_root = lambda b: BRAIN
    main.build_system_prompt = lambda b: 'SYS'
    main._apply_mcp = lambda cli, mode='full', brain=None: None
    main._apply_codex_hub = lambda ccli, root: None
    main.claude_engine = lambda **kw: FakeClaudeCli(**kw)
    main.usage_store.record = lambda *a, **k: seen.usage.append((a, k))
    main.log_conversation = lambda brain, u, j: seen.log.append((brain, u, j))
    main.channel_context.collect_turn_files = lambda *a, **k: []
    main._schedule_cancel_action = no_cancel_action
    main.learn_feature.enqueue = enqueue_learning
    main._TG_SESS.clear()
    return seen


def telegram(text, chat_id):
    return asyncio.run(main._tg_answer(text, {'chat_id': chat_id}))


def is_clean(text):
    return 'NAOTA_ASK' not in text and '<!--' not in text


# == 1. Telegram, Claude CLI branch ==
cli = install_fakes('anthropic-cli', 'cli', '', 'opus')
answer = telegram('doanh thu hôm nay?', '555')
reply_text = answer.get('text') if isinstance(answer, dict) else str(answer)

check('cli: there is a reply', '250k' in (reply_text or ''))

# (1) usage
check('cli: usage_store.record IS called', len(cli.usage) == 1)
if cli.usage:
    usage_args, _ = cli.usage[0]
    check("cli: usage names provider 'cli'", usage_args and usage_args[0] == 'cli')
    check('cli: usage records tokens in/out (120/45)', 120 in usage_args and 45 in usage_args)

# (2) session store, title, log and learning
check('cli: the user turn is stored', 'user' in cli.store.roles())
check('cli: the assistant turn is stored', 'assistant' in cli.store.roles())
check(
    'cli: user and assistant land in ONE session',
    len(cli.store.session_ids()) == 1 and len(cli.store.messages) == 2,
)
check('cli: the session gets an automatic title', len(cli.store.titles) == 1)
check('cli: the conversation is logged to Memory', len(cli.log) == 1)
check('cli: the turn is queued for learning', len(cli.learn) == 1)

stored_reply = cli.store.first_reply()
check('cli: the stored reply has NO raw control block', is_clean(stored_reply))
check('cli: the stored reply keeps the answer', '250k' in stored_reply)
if cli.log:
    check('cli: the log is free of control blocks too', 'NAOTA_ASK' not in cli.log[0][2])
if cli.learn:
    check(
        'cli: the learning corpus is free of control blocks too', 'NAOTA_ASK' not in cli.learn[0][3]
    )

# A Telegram chat keeps one session across turns instead of opening one per message.
telegram('còn hôm qua?', '555')
check(
    'cli: the second turn goes into the SAME session',
    len(cli.store.session_ids()) == 1 and len(cli.store.messages) == 4,
)
check(
    'cli: two different chats -> two different sessions',
    (telegram('chào', '999') is not None) and len(cli.store.session_ids()) == 2,
)


# == 2. Telegram, API branch (OpenRouter) ==
api = install_fakes('openrouter', 'api', 'sk-test', 'x/y')


async def fake_api_stream(
    prov, key, model, messages, reasoning='off', brain=None, force_lazy=False, mode='full', **kw
):  # owner_sid, owner_chat, coding_row
    async def events():
        yield {'type': 'meta', 'model': 'x/y-thuc'}
        yield {'type': 'text', 'content': 'Xong rồi anh.'}
        yield {'type': 'usage', 'input': 300, 'output': 70}

    return events()


async def no_compaction(msgs, prov, key, model, streamer):
    return msgs


main._api_stream_mcp = fake_api_stream
main.compaction.compact_mem = no_compaction

api_answer = telegram('tổng kết đi', '777')
api_text = (api_answer.get('text') if isinstance(api_answer, dict) else '') or ''
check('api: there is a reply', 'Xong rồi anh.' in api_text)
check('api: usage_store.record IS called', len(api.usage) == 1)
if api.usage:
    usage_args, _ = api.usage[0]
    check("api: usage names provider 'openrouter'", usage_args and usage_args[0] == 'openrouter')
    check('api: usage records tokens in/out (300/70)', 300 in usage_args and 70 in usage_args)
    check('api: usage records the REAL model from the meta event', 'x/y-thuc' in usage_args)
check('api: both user and assistant are stored', len(api.store.messages) == 2)
check('api: logged and queued for learning', len(api.log) == 1 and len(api.learn) == 1)


# == 3. The shared save path _persist_turn strips control blocks ==
check('main._persist_turn exists', callable(getattr(main, '_persist_turn', None)))

if callable(getattr(main, '_persist_turn', None)):
    direct = install_fakes('anthropic-cli', 'cli', '', 'opus')

    def persist(user, reply):
        return asyncio.run(main._persist_turn(direct.store, 'sid-x', BRAIN, user, reply))

    persist('hỏi gì đó', 'Trả lời.\n\n' + ASK_BLOCK)
    saved = direct.store.first_reply()
    check('_persist_turn: strips control blocks before the session store', is_clean(saved))
    check('_persist_turn: keeps the answer', 'Trả lời.' in saved)
    check(
        '_persist_turn: turns the ASK block into a readable question',
        'Xem kỳ nào?' in saved and '1. Tuần này' in saved,
    )
    check('_persist_turn: the log is clean too', direct.log and 'NAOTA_ASK' not in direct.log[0][2])
    check(
        '_persist_turn: the learning corpus is clean too',
        direct.learn and 'NAOTA_ASK' not in direct.learn[0][3],
    )
    check(
        '_persist_turn: an empty reply stores NOTHING',
        (persist('u', '') is None) and len(direct.store.messages) == 1,
    )


# == 4. AST: the dashboard branch goes through that SAME save path ==
main_tree = ast.parse((SERVER / 'main.py').read_text(encoding='utf-8', errors='replace'))
do_turn = next(
    (
        node
        for node in ast.walk(main_tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == '_do_turn'
    ),
    None,
)
check('_do_turn found in main.py', do_turn is not None)

# The turn engine: `_do_turn` builds a `_ChatTurn` and hands it to `_run_chat_turn`, whose helpers sit at module
# level from `class _TurnFrames` down to `_chat_socket`. Walk all of it as one body.
if do_turn is not None:
    _first = next(n.lineno for n in main_tree.body if isinstance(n, ast.ClassDef) and n.name == '_TurnFrames')
    _last = next(n.lineno for n in main_tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == '_chat_socket')
    do_turn = ast.Module(
        body=[do_turn] + [n for n in main_tree.body if _first <= n.lineno < _last], type_ignores=[]
    )

if do_turn is not None:
    called = set()
    for node in ast.walk(do_turn):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name):
            called.add(node.func.id)
        elif isinstance(node.func, ast.Attribute):
            called.add(node.func.attr)
    check('_do_turn calls _persist_turn (shared save path)', '_persist_turn' in called)
    check('_do_turn no longer calls log_conversation itself', 'log_conversation' not in called)
    check('_do_turn no longer calls auto_title itself', 'auto_title' not in called)

print()
if _fails:
    print(f'FAIL {len(_fails)} test: ' + ', '.join(_fails))
    sys.exit(1)
print('TẤT CẢ PASS')
