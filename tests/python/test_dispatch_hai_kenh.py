"""The seven remaining places where the two engine dispatch paths drifted apart (spec appendix).

    python tests/run.py dispatch_hai_kenh        (NO network)

Numbered exactly as in the appendix so they can be cross-checked:

  (3)  Telegram did not recover when a Codex resume failed: all context was lost and never
       rebuilt.
  (4)  `_codex_safe_model` forced a valid model but did NOT save it, nor tell the user the model
       had changed.
  (5)  The first `error` event cancelled the whole Telegram turn, even when the stream could still
       recover. The dashboard treats such errors as non-fatal.
  (6)  `compact_mem` ran inside the request path, so a long session waited for a full summary
       round before seeing its answer.
  (8)  Dashboard: the `response` frame of the Claude branch lived INSIDE the `final` handler, so no
       `final` meant no `response` and the chat bubble spun forever.
  (9)  The Codex branch passed `written=[]` to `collect_turn_files`, while the Claude branch
       collected Write/NotebookEdit paths. Files Codex wrote were attached only if their path
       happened to appear in the answer text.
  (10) There was no counterpart of `store.clear_codex_thread_id`: switching the provider to Claude
       and back resumed a Codex thread that never saw the turns in between.

Bugs 3, 4, 5, 6, 9 and 10 drive the REAL `_tg_answer` with fake engines, so they measure behaviour.
Bug 8 lives in a function nested inside `@app.websocket("/ws")` that cannot be called on its own,
so the AST is read instead, for exactly the two facts behind the bug: the `response` frame sits
OUTSIDE the event loop, and the loop keeps the streamed text so a cut-off stream still has
something to return.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import ast
import asyncio
import contextlib
import os
import sys
import time
from tempfile import mkdtemp

os.environ.setdefault('NAOTA_STATE_DIR', mkdtemp(prefix='naota-dispatch-'))

with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import channel_context  # noqa: E402
import main  # noqa: E402

BRAIN = mkdtemp(prefix='naota-dispatch-brain-')
REAL_COLLECT_TURN_FILES = channel_context.collect_turn_files  # bug 9 needs the real filter
COMPACT_SECONDS = 0.15
failures = []


def check(label, passed):
    print(f"{'ok  ' if passed else 'FAIL'} {label}")
    if not passed:
        failures.append(label)


def _answers(value):
    """A store method that ignores its arguments and gives back `value`."""
    return lambda self, *args, **kwargs: value


class MemoryStore:
    """Sessions and messages held in plain Python objects, just what _tg_answer reaches for."""

    archive_stale = _answers(0)
    auto_title = _answers(None)
    set_cli_session_id = set_codex_thread_id = clear_codex_thread_id = _answers(None)

    def __init__(self):
        self.sessions, self.messages = {}, []

    def _next_id(self):
        return f'sid-{len(self.sessions) + 1}'

    def _refresh(self, sid):
        entry = self.sessions.setdefault(sid, {'id': sid, 'msg_count': 0})
        entry['updated_at'] = time.time()
        return entry

    def get_or_create(self, session_id, **opts):
        sid = session_id or self._next_id()
        self._refresh(sid)['engine'] = opts['engine']
        return sid

    def create_session(self, *, engine=None, channel='web', **_):
        # Telegram rotates sessions, so a fresh one comes from here, not get_or_create(None, ...).
        sid = self._next_id()
        self.sessions[sid] = dict(
            id=sid, engine=engine, channel=channel, updated_at=time.time(), msg_count=0
        )
        return sid

    def get_session(self, sid):
        return self.sessions.get(sid)

    def get_messages(self, sid):
        return [dict(role=r, content=c) for owner, r, c in self.messages if owner == sid]

    def append_message(self, sid, role, content, tool_calls=None):
        self.messages += [(sid, role, content)]
        entry = self._refresh(sid)
        entry['msg_count'] = entry.get('msg_count', 0) + 1
        return len(self.messages)


async def _awaitable_nothing(*args, **kwargs):
    """Stands in for any coroutine whose result _tg_answer ignores."""


def stub_dependencies(provider, kind, key, model, *, real_collect=False):
    """Point every outside dependency of _tg_answer at a fake. Returns (store, usage rows)."""
    store, usage = MemoryStore(), []
    fakes = {
        'get_store': lambda: store,
        '_chat_provider': lambda mcfg: (provider, kind, key, model),
        '_reasoning_level': lambda mcfg: 'off',
        '_tg_brain': lambda chat_id: BRAIN,
        '_brain_root': lambda brain: BRAIN,
        'build_system_prompt': lambda brain: 'SYS',
        '_apply_mcp': lambda cli, mode='full', brain=None: None,
        '_apply_codex_hub': lambda ccli, root: None,
        'log_conversation': lambda brain, user, reply: None,
        '_schedule_cancel_action': _awaitable_nothing,
    }
    for name, fake in fakes.items():
        setattr(main, name, fake)
    main.openai_oauth.write_codex_auth = lambda: None
    main.usage_store.record = lambda *args, **kwargs: usage.append(args)
    main.learn_feature.enqueue = _awaitable_nothing
    main.channel_context.collect_turn_files = (
        REAL_COLLECT_TURN_FILES if real_collect else (lambda *args, **kwargs: [])
    )
    return store, usage


def stub_codex(provider_model):
    fakes = stub_dependencies('openai-oauth', 'oauth', '', provider_model)
    main._codex_safe_model = lambda requested: 'gpt-5.5'
    return fakes


def reset_tg(codex=None):
    """Forget every Telegram session; with `codex`, seed chat '1' with that engine."""
    main._TG_SESS.clear()
    if codex is not None:
        empty = dict.fromkeys(('cli', 'or', 'last', 'brain'))
        main._TG_SESS['1'] = empty | {'codex': codex, 'sent': set()}


def ask(text, chat='1'):
    return asyncio.run(main._tg_answer(text, {'chat_id': chat}))


def reply_text(result):
    return result.get('text') if isinstance(result, dict) else str(result)


def final_event(content, session_id, tokens, **extra):
    tokens_in, tokens_out = tokens
    event = dict(type='final', content=content, session_id=session_id)
    event.update(tokens_in=tokens_in, tokens_out=tokens_out, **extra)
    return event


class FakeCodex:
    """Plays the role of CodexCLI. `script(engine)` returns the events one query yields."""

    def __init__(self, script, thread=None, **kw):
        self.cwd, self.model = kw.get('cwd'), kw.get('model')
        self.instructions = kw.get('instructions')
        self.session_id = thread
        self.extra_config, self.prompts, self.tools = [], [], []
        self._script = script

    def is_available(self):
        return callable(self._script)

    async def query(self, prompt):
        self.prompts += [prompt]
        for event in self._script(self):
            yield event


def resume_then_recover(engine):
    # While a thread is attached the resume dies (rollout gone); a fresh start then works.
    if engine.session_id:
        return [{'type': 'error', 'content': 'Codex: rollout not found', 'resume_failed': True}]
    answer = 'Đã khôi phục, doanh thu 250k.'
    return [{'type': 'text', 'content': answer}, final_event(answer, 'thread-moi', (10, 5))]


def tools_then_done(engine):
    return [*engine.tools, final_event('Xong.', 'thread-1', (1, 1))]


def codex_engine(script=tools_then_done, thread=None):
    return FakeCodex(script, thread, cwd=BRAIN, model='gpt-5.5', instructions='SYS')


class FakeClaude:
    """Plays the role of the Claude engine, replaying the events `events()` returns."""

    def __init__(self, events, **kw):
        self.system_prompt = ''
        self.model = self.session_id = None
        self._events = events

    def reset_session(self):
        self.session_id = None

    async def query(self, prompt):
        for event in self._events():
            yield event


def claude_hiccup():
    # A small tool error in the middle, then a perfectly good answer.
    return [
        {'type': 'error', 'content': 'một tool lỗi vặt'},
        {'type': 'text', 'content': 'Doanh thu 250k.'},
        final_event('Doanh thu 250k.', 's1', (5, 5), cost_usd=0.001),
    ]


def claude_signed_out():
    # Only an error, so there is no text to rescue.
    return [{'type': 'error', 'content': 'hết hạn đăng nhập'}]


def use_claude(events):
    main.claude_engine = lambda **kw: FakeClaude(events, **kw)


# (3) A broken Codex resume rebuilds context from the session store.
def check_resume_failure_recovers():
    store, _ = stub_codex('gpt-5.5')
    codex = codex_engine(resume_then_recover, thread='thread-cu')
    reset_tg(codex)
    store.messages += [('sid-1', 'user', 'câu hỏi cũ'), ('sid-1', 'assistant', 'câu trả lời cũ')]
    main._TG_SESS['1']['sid'] = 'sid-1'
    store.sessions['sid-1'] = {'id': 'sid-1'}

    answer = reply_text(ask('doanh thu hôm nay?')) or ''
    sent = codex.prompts
    check('(3) failed resume: still produces an answer', '250k' in answer)
    check('(3) failed resume: a second attempt is made', len(sent) == 2)
    retry = sent[1] if len(sent) == 2 else ''
    check(
        '(3) failed resume: the retry carries context rebuilt from the store',
        'KHÔI PHỤC NGỮ CẢNH' in retry and 'câu trả lời cũ' in retry,
    )


# (4) A model forced to a valid one must be SAVED and the user TOLD.
def check_forced_model_is_saved_and_announced():
    stub_codex('gpt-4o')
    main.CodexCLI = lambda **kw: FakeCodex(tools_then_done, **kw)
    reset_tg()
    saved = []
    main._set_main_model = lambda settings, provider, model: saved.append((provider, model))
    main.cfgmod.write_settings = lambda settings: saved.append(('write', None))

    text = reply_text(ask('chào')) or ''
    check(
        '(4) invalid model: the forced model is WRITTEN to Settings',
        ('openai-oauth', 'gpt-5.5') in saved and ('write', None) in saved,
    )
    check(
        '(4) invalid model: the user is TOLD it changed',
        all(name in text for name in ('gpt-4o', 'gpt-5.5')),
    )
    check('(4) the real answer is kept as is', 'Xong.' in text)


# (5) An error mid-turn must NOT cancel the turn while the stream can still recover.
def check_mid_turn_error_is_not_fatal():
    _, usage = stub_dependencies('anthropic-cli', 'cli', '', 'opus')
    use_claude(claude_hiccup)
    reset_tg()
    text = reply_text(ask('doanh thu?')) or ''
    check('(5) mid-turn error: the answer is NOT swallowed', '250k' in text)
    check('(5) mid-turn error: the user still hears about the error', 'một tool lỗi vặt' in text)
    check('(5) mid-turn error: usage is still recorded', len(usage) == 1)

    # With no text at all the error must still come back as a plain error, as before.
    stub_dependencies('anthropic-cli', 'cli', '', 'opus')
    use_claude(claude_signed_out)
    reset_tg()
    outcome = ask('doanh thu?')
    check(
        '(5) error without any text: still reported as an error',
        'hết hạn đăng nhập' in reply_text(outcome) and not isinstance(outcome, dict),
    )


# (6) compact_mem runs in the BACKGROUND and does not hold the answer back.
def check_compaction_runs_in_background():
    stub_dependencies('openrouter', 'api', 'sk-x', 'x/y')
    reset_tg()
    finished = []

    async def fake_api_stream(*args, **kwargs):
        async def stream():
            yield {'type': 'text', 'content': 'Trả lời nhanh.'}
            yield {'type': 'usage', 'input': 10, 'output': 5}

        return stream()

    async def slow_compact(history, *rest, **options):
        await asyncio.sleep(COMPACT_SECONDS)
        finished.append(True)
        return [*history, {'role': 'system', 'content': 'TÓM TẮT'}]

    main._api_stream_mcp = fake_api_stream
    main.compaction.compact_mem = slow_compact

    async def turn():
        reply = await main._tg_answer('tổng kết', {'chat_id': '1'})
        early = bool(finished)
        await asyncio.sleep(0.4)  # give the background task time to end
        return reply, early, bool(finished)

    reply, early, late = asyncio.run(turn())
    check(
        '(6) the user is answered BEFORE compaction ends (request path not blocked)',
        early is False,
    )
    check('(6) compaction still runs to the end in the background', late is True)
    check('(6) the answer itself is unaffected', 'Trả lời nhanh.' in (reply_text(reply) or ''))
    history = main._TG_SESS['1']['or'] or []
    check(
        '(6) the compacted result is applied to the session history',
        'TÓM TẮT' in [msg.get('content') for msg in history],
    )


# (9) Files Codex writes get attached without being named in the answer.
def check_path_harvesting():
    harvest = getattr(channel_context, 'candidate_paths_from_tool', None)
    check('(9) a helper collects paths from a tool call payload', callable(harvest))
    if not callable(harvest):
        return
    patch = {'type': 'file_change', 'changes': [{'path': '/a/b/note.md', 'kind': 'add'}]}
    check("(9) harvest: path inside a patch's 'changes'", '/a/b/note.md' in harvest(patch))
    call = {'type': 'function_call', 'arguments': '{"file_path": "D:\\\\x\\\\y.png"}'}
    check(
        "(9) harvest: path inside 'arguments' given as a JSON string",
        'D:\\x\\y.png' in harvest(call),
    )
    copy = {'type': 'command_execution', 'command': 'cp tmp.png attachments/anh.png'}
    check(
        '(9) harvest: relative path inside a shell command',
        any(found.endswith('attachments/anh.png') for found in harvest(copy)),
    )
    listing = {'type': 'command_execution', 'command': 'ls -la'}
    check('(9) harvest: a payload without paths gives nothing', harvest(listing) == [])
    check(
        '(9) harvest: junk payloads do not crash',
        all(harvest(junk) == [] for junk in (None, 'abc')),
    )


def check_codex_written_file_is_attached():
    # End to end: Codex writes a REAL file during the turn and never names it in its answer.
    stub_dependencies('openai-oauth', 'oauth', '', 'gpt-5.5', real_collect=True)
    main._codex_safe_model = lambda requested: 'gpt-5.5'
    reset_tg()
    report = os.path.join(BRAIN, 'bao-cao-thang-6.md')
    with open(report, 'w', encoding='utf-8') as out:
        out.write('# Báo cáo\n')
    stamp = time.time()
    os.utime(report, (stamp, stamp))
    codex = codex_engine()
    change = {'type': 'file_change', 'changes': [{'path': report, 'kind': 'update'}]}
    codex.tools.append({'type': 'tool_call', 'name': 'apply_patch', 'item': change})
    main.CodexCLI = lambda **kw: codex
    result = ask('viết báo cáo giúp anh')
    attached = (result.get('files') or []) if isinstance(result, dict) else None
    check(
        '(9) a file Codex just wrote is attached even though the answer never names it',
        attached is not None
        and os.path.normcase(report) in [os.path.normcase(item) for item in attached],
    )


def constant_keys(node):
    return {key.value for key in node.keys if isinstance(key, ast.Constant)}


def has_type(node, wanted):
    def is_const(item, value=None):
        return isinstance(item, ast.Constant) and (value is None or item.value == value)

    return any(
        is_const(key, 'type') and is_const(val) and val.value == wanted
        for key, val in zip(node.keys, node.values)
    )


def check_codex_cli_forwards_raw_items():
    # The fix above works only if CodexCLI really passes the raw payload on. That happens inside an
    # async generator that spawns a process, so it is read from the AST instead of being called.
    tree = ast.parse((SERVER / 'claude_cli.py').read_text(encoding='utf-8', errors='replace'))
    dicts = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Yield) and isinstance(node.value, ast.Dict)
    ]

    def forwards(kind):
        return any(has_type(d, kind) and 'item' in constant_keys(d) for d in dicts)

    check('(9) CodexCLI attaches the raw payload to tool_call events', forwards('tool_call'))
    check(
        '(9) CodexCLI also forwards unknown items (e.g. a file patch) so the caller can find paths',
        forwards('item'),
    )


# (10) Switching to Claude and back must NOT resume the old Codex thread.
def check_provider_switch_drops_codex_thread():
    stub_codex('gpt-5.5')
    codex = codex_engine()
    main.CodexCLI = lambda **kw: codex
    reset_tg()
    ask('lượt codex')
    codex.session_id = 'thread-1'  # Codex now holds a thread for this session

    # ... then the user moves to Claude and goes on talking.
    stub_dependencies('anthropic-cli', 'cli', '', 'opus')
    use_claude(claude_hiccup)
    ask('lượt claude chen vào')

    engine = main._TG_SESS.get('1', {}).get('codex')
    check(
        '(10) a Claude turn in between clears the Codex thread link',
        not (engine and getattr(main._TG_SESS['1']['codex'], 'session_id', None)),
    )


# (8) Dashboard: the `response` frame must not live inside the event loop.
def is_claude_query_loop(node):
    """`async for ... in cli.query(...)`, or `claude_warm.query(cli, ...)` (the same turn served
    by a warm process)."""
    call = node.iter if isinstance(node, ast.AsyncFor) else None
    func = call.func if isinstance(call, ast.Call) else None
    if not (
        isinstance(func, ast.Attribute)
        and func.attr == 'query'
        and isinstance(func.value, ast.Name)
    ):
        return False
    owner, first = func.value.id, (call.args or [None])[0]
    warm_on_cli = isinstance(first, ast.Name) and first.id == 'cli'
    return owner == 'cli' or (owner == 'claude_warm' and warm_on_cli)


def turn_engine_body(tree):
    """`_do_turn` plus the module-level helpers from `class _TurnFrames` up to `_chat_socket`.

    `_do_turn` builds a `_ChatTurn` for `_run_chat_turn`, whose pieces live at module level, so
    they are walked together as one body. None when `_do_turn` is missing."""
    found = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == '_do_turn'
    ]
    if not found:
        return None

    def line_of(kind, name):
        return next(n.lineno for n in tree.body if isinstance(n, kind) and n.name == name)

    start = line_of(ast.ClassDef, '_TurnFrames')
    stop = line_of(ast.AsyncFunctionDef, '_chat_socket')
    helpers = [n for n in tree.body if start <= n.lineno < stop]
    return ast.Module(body=found[:1] + helpers, type_ignores=[])


def check_dashboard_response_frame():
    tree = ast.parse((SERVER / 'main.py').read_text(encoding='utf-8', errors='replace'))
    body = turn_engine_body(tree)
    check('(8) _do_turn is found', body is not None)
    if body is None:
        return
    loops = list(filter(is_claude_query_loop, ast.walk(body)))
    check("(8) the Claude branch's event loop is found", len(loops) == 1)
    if len(loops) == 1:
        inside = list(ast.walk(loops[0]))
        texts = {
            n.value for n in inside if isinstance(n, ast.Constant) and isinstance(n.value, str)
        }
        check(
            '(8) the `response` frame is NOT inside the loop (no `final` still yields `response`)',
            'response' not in texts,
        )
        # A stream that breaks off never sends `final`, so the streamed part must be kept.
        sums = [n for n in inside if isinstance(n, ast.AugAssign) and isinstance(n.op, ast.Add)]
        check('(8) the loop accumulates streamed text as a fallback', bool(sums))
    frames = [n for n in ast.walk(body) if isinstance(n, ast.Constant) and n.value == 'response']
    check('(8) every engine branch still sends its own response frame', len(frames) >= 4)


for scenario in (
    check_resume_failure_recovers,
    check_forced_model_is_saved_and_announced,
    check_mid_turn_error_is_not_fatal,
    check_compaction_runs_in_background,
    check_path_harvesting,
    check_codex_written_file_is_attached,
    check_codex_cli_forwards_raw_items,
    check_provider_switch_drops_codex_thread,
    check_dashboard_response_frame,
):
    scenario()

if failures:
    print(f'\nFAIL {len(failures)} test: ' + ', '.join(failures))
    raise SystemExit(1)
print('\nTẤT CẢ PASS')
