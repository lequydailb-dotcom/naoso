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

Bugs 3, 4, 5, 6, 9 and 10 are tested by calling the REAL `_tg_answer` with fake engines (measuring
behaviour). Bug 8 sits in a function nested inside `@app.websocket("/ws")` and cannot be called
directly, so it is checked through the AST: precisely the two facts that made the bug, namely that
the `response` frame is NOT inside the event loop, and that the loop accumulates streamed text so
there is something to return when the stream breaks off.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import ast
import asyncio
import os
import sys
import tempfile
import time

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-dispatch-'))

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channel_context  # noqa: E402
import main  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


BRAIN = tempfile.mkdtemp(prefix='naota-dispatch-brain-')
REAL_COLLECT_TURN_FILES = channel_context.collect_turn_files  # bug 9 needs the real filter


class MemoryStore:
    """In-memory session store with the methods _tg_answer touches."""

    def __init__(self):
        self.sessions = {}
        self.messages = []

    def _touch(self, sid):
        row = self.sessions.setdefault(sid, {'id': sid, 'msg_count': 0})
        row['updated_at'] = time.time()
        return row

    def get_or_create(self, session_id, *, brain, engine, model):
        sid = session_id or f'sid-{len(self.sessions) + 1}'
        self._touch(sid)['engine'] = engine
        return sid

    def create_session(self, *, brain=None, engine=None, model=None, channel='web', **kw):
        # The Telegram shell rotates sessions, so it opens a NEW one through this method rather
        # than through get_or_create(None, ...).
        sid = f'sid-{len(self.sessions) + 1}'
        self.sessions[sid] = {
            'id': sid,
            'engine': engine,
            'channel': channel,
            'updated_at': time.time(),
            'msg_count': 0,
        }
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
        row = self._touch(sid)
        row['msg_count'] = row.get('msg_count', 0) + 1
        return len(self.messages)

    def auto_title(self, sid, first_user_message):
        return None

    def set_cli_session_id(self, sid, value):
        pass

    def set_codex_thread_id(self, sid, value):
        pass

    def clear_codex_thread_id(self, sid):
        pass


def stub_dependencies(provider, kind, key, model, *, real_collect=False):
    """Replace _tg_answer's outside dependencies with fakes. Returns (store, usage records)."""
    store, usage = MemoryStore(), []

    async def no_schedule_cancel(message, brain):
        return None

    async def no_learning(brain, conv_sid, user, assistant):
        return None

    main.get_store = lambda: store
    main._chat_provider = lambda mcfg: (provider, kind, key, model)
    main._reasoning_level = lambda mcfg: 'off'
    main._tg_brain = lambda chat_id: BRAIN
    main._brain_root = lambda brain: BRAIN
    main.build_system_prompt = lambda brain: 'SYS'
    main._apply_mcp = lambda cli, mode='full', brain=None: None
    main._apply_codex_hub = lambda ccli, root: None
    main.openai_oauth.write_codex_auth = lambda: None
    main.usage_store.record = lambda *args, **kwargs: usage.append(args)
    main.log_conversation = lambda brain, user, reply: None
    if real_collect:
        main.channel_context.collect_turn_files = REAL_COLLECT_TURN_FILES
    else:
        main.channel_context.collect_turn_files = lambda *args, **kwargs: []
    main._schedule_cancel_action = no_schedule_cancel
    main.learn_feature.enqueue = no_learning
    return store, usage


def stub_codex(provider_model):
    store, usage = stub_dependencies('openai-oauth', 'oauth', '', provider_model)
    main._codex_safe_model = lambda requested: 'gpt-5.5'
    return store, usage


def ask(text, chat='1'):
    return asyncio.run(main._tg_answer(text, {'chat_id': chat}))


def reply_text(result):
    return result.get('text') if isinstance(result, dict) else str(result)


def final_event(content, session_id, tokens, **extra):
    return {
        'type': 'final',
        'content': content,
        'session_id': session_id,
        'tokens_in': tokens[0],
        'tokens_out': tokens[1],
        **extra,
    }


class CodexBase:
    def __init__(self, **kw):
        self.cwd = kw.get('cwd')
        self.model = kw.get('model')
        self.instructions = kw.get('instructions')
        self.session_id = None
        self.extra_config = []
        self.prompts = []

    def is_available(self):
        return True


class CodexResumeFails(CodexBase):
    """The first query (a resume) dies because the rollout is gone; the next one must work."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.session_id = 'thread-cu'  # the session already has a thread, so this is a resume

    async def query(self, prompt):
        self.prompts.append(prompt)
        if self.session_id:
            yield {'type': 'error', 'content': 'Codex: rollout not found', 'resume_failed': True}
            return
        yield {'type': 'text', 'content': 'Đã khôi phục, doanh thu 250k.'}
        yield final_event('Đã khôi phục, doanh thu 250k.', 'thread-moi', (10, 5))


class CodexWorks(CodexBase):
    """Replays `self.tools` and then finishes with "Xong."."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.tools = []

    async def query(self, prompt):
        self.prompts.append(prompt)
        for event in self.tools:
            yield event
        yield final_event('Xong.', 'thread-1', (1, 1))


class ClaudeBase:
    def __init__(self, **kw):
        self.system_prompt, self.model, self.session_id = '', None, None

    def reset_session(self):
        self.session_id = None


class ClaudeHiccups(ClaudeBase):
    """A minor tool error mid-turn, followed by a perfectly good answer."""

    async def query(self, prompt):
        yield {'type': 'error', 'content': 'một tool lỗi vặt'}
        yield {'type': 'text', 'content': 'Doanh thu 250k.'}
        yield final_event('Doanh thu 250k.', 's1', (5, 5), cost_usd=0.001)


class ClaudeSignedOut(ClaudeBase):
    """Nothing but an error: there is no text to rescue."""

    async def query(self, prompt):
        yield {'type': 'error', 'content': 'hết hạn đăng nhập'}


def fresh_tg_session(codex):
    main._TG_SESS.clear()
    main._TG_SESS['1'] = {
        'cli': None,
        'codex': codex,
        'or': None,
        'last': None,
        'sent': set(),
        'brain': None,
    }


# (3) A broken Codex resume rebuilds context from the session store.
def check_resume_failure_recovers():
    store, _ = stub_codex('gpt-5.5')
    codex = CodexResumeFails(cwd=BRAIN, model='gpt-5.5', instructions='SYS')
    fresh_tg_session(codex)
    store.messages.append(('sid-1', 'user', 'câu hỏi cũ'))
    store.messages.append(('sid-1', 'assistant', 'câu trả lời cũ'))
    main._TG_SESS['1']['sid'] = 'sid-1'
    store.sessions['sid-1'] = {'id': 'sid-1'}

    result = ask('doanh thu hôm nay?')
    check('(3) failed resume: still produces an answer', '250k' in (reply_text(result) or ''))
    check('(3) failed resume: a second attempt is made', len(codex.prompts) == 2)
    check(
        '(3) failed resume: the retry carries context rebuilt from the store',
        len(codex.prompts) == 2
        and 'KHÔI PHỤC NGỮ CẢNH' in codex.prompts[1]
        and 'câu trả lời cũ' in codex.prompts[1],
    )


# (4) A model forced to a valid one must be SAVED and the user TOLD.
def check_forced_model_is_saved_and_announced():
    stub_codex('gpt-4o')
    main.CodexCLI = lambda **kw: CodexWorks(**kw)
    main._TG_SESS.clear()
    writes = []
    main._set_main_model = lambda settings, provider, model: writes.append((provider, model))
    main.cfgmod.write_settings = lambda settings: writes.append(('write', None))

    text = reply_text(ask('chào')) or ''
    check(
        '(4) invalid model: the forced model is WRITTEN to Settings',
        any(entry[0] == 'openai-oauth' and entry[1] == 'gpt-5.5' for entry in writes)
        and ('write', None) in writes,
    )
    check('(4) invalid model: the user is TOLD it changed', 'gpt-4o' in text and 'gpt-5.5' in text)
    check('(4) the real answer is kept as is', 'Xong.' in text)


# (5) An error mid-turn must NOT cancel the turn while the stream can still recover.
def check_mid_turn_error_is_not_fatal():
    _, usage = stub_dependencies('anthropic-cli', 'cli', '', 'opus')
    main.claude_engine = lambda **kw: ClaudeHiccups(**kw)
    main._TG_SESS.clear()
    text = reply_text(ask('doanh thu?')) or ''
    check('(5) mid-turn error: the answer is NOT swallowed', '250k' in text)
    check('(5) mid-turn error: the user still hears about the error', 'một tool lỗi vặt' in text)
    check('(5) mid-turn error: usage is still recorded', len(usage) == 1)

    # An error with no text at all must still be reported as before.
    stub_dependencies('anthropic-cli', 'cli', '', 'opus')
    main.claude_engine = lambda **kw: ClaudeSignedOut(**kw)
    main._TG_SESS.clear()
    result = ask('doanh thu?')
    check(
        '(5) error without any text: still reported as an error',
        'hết hạn đăng nhập' in reply_text(result) and not isinstance(result, dict),
    )


# (6) compact_mem runs in the BACKGROUND and does not hold the answer back.
def check_compaction_runs_in_background():
    stub_dependencies('openrouter', 'api', 'sk-x', 'x/y')
    main._TG_SESS.clear()
    compaction_state = {'done': False}

    async def fake_api_stream(
        prov, key, model, messages, reasoning='off', brain=None, force_lazy=False, mode='full', **kw
    ):  # owner_sid, owner_chat, coding_row
        async def events():
            yield {'type': 'text', 'content': 'Trả lời nhanh.'}
            yield {'type': 'usage', 'input': 10, 'output': 5}

        return events()

    async def slow_compact(msgs, prov, key, model, streamer):
        await asyncio.sleep(0.15)
        compaction_state['done'] = True
        return list(msgs) + [{'role': 'system', 'content': 'TÓM TẮT'}]

    main._api_stream_mcp = fake_api_stream
    main.compaction.compact_mem = slow_compact

    async def answer_then_wait():
        result = await main._tg_answer('tổng kết', {'chat_id': '1'})
        done_when_answered = compaction_state['done']
        await asyncio.sleep(0.4)  # let the background task finish
        return result, done_when_answered, compaction_state['done']

    result, done_when_answered, done_later = asyncio.run(answer_then_wait())
    check(
        '(6) the user is answered BEFORE compaction ends (request path not blocked)',
        done_when_answered is False,
    )
    check('(6) compaction still runs to the end in the background', done_later is True)
    check('(6) the answer itself is unaffected', 'Trả lời nhanh.' in (reply_text(result) or ''))
    check(
        '(6) the compacted result is applied to the session history',
        any((msg.get('content') == 'TÓM TẮT') for msg in (main._TG_SESS['1']['or'] or [])),
    )


# (9) Files Codex writes get attached without being named in the answer.
def check_path_harvesting():
    harvest = getattr(channel_context, 'candidate_paths_from_tool', None)
    check('(9) a helper collects paths from a tool call payload', callable(harvest))
    if not callable(harvest):
        return
    check(
        "(9) harvest: path inside a patch's 'changes'",
        '/a/b/note.md'
        in harvest({'type': 'file_change', 'changes': [{'path': '/a/b/note.md', 'kind': 'add'}]}),
    )
    check(
        "(9) harvest: path inside 'arguments' given as a JSON string",
        'D:\\x\\y.png'
        in harvest({'type': 'function_call', 'arguments': '{"file_path": "D:\\\\x\\\\y.png"}'}),
    )
    copy_command = {'type': 'command_execution', 'command': 'cp tmp.png attachments/anh.png'}
    check(
        '(9) harvest: relative path inside a shell command',
        any(path.endswith('attachments/anh.png') for path in harvest(copy_command)),
    )
    check(
        '(9) harvest: a payload without paths gives nothing',
        harvest({'type': 'command_execution', 'command': 'ls -la'}) == [],
    )
    check('(9) harvest: junk payloads do not crash', harvest(None) == [] and harvest('abc') == [])


def check_codex_written_file_is_attached():
    # End to end: Codex writes a REAL file during the turn and never names it in the answer.
    stub_dependencies('openai-oauth', 'oauth', '', 'gpt-5.5', real_collect=True)
    main._codex_safe_model = lambda requested: 'gpt-5.5'
    main._TG_SESS.clear()
    report = os.path.join(BRAIN, 'bao-cao-thang-6.md')
    with open(report, 'w', encoding='utf-8') as handle:
        handle.write('# Báo cáo\n')
    os.utime(report, (time.time(), time.time()))
    codex = CodexWorks(cwd=BRAIN, model='gpt-5.5', instructions='SYS')
    codex.tools = [
        {
            'type': 'tool_call',
            'name': 'apply_patch',
            'item': {'type': 'file_change', 'changes': [{'path': report, 'kind': 'update'}]},
        }
    ]
    main.CodexCLI = lambda **kw: codex
    result = ask('viết báo cáo giúp anh')
    check(
        '(9) a file Codex just wrote is attached even though the answer never names it',
        isinstance(result, dict)
        and any(
            os.path.normcase(path) == os.path.normcase(report)
            for path in (result.get('files') or [])
        ),
    )


def dict_keys(node):
    return {key.value for key in node.keys if isinstance(key, ast.Constant)}


def has_type(node, wanted):
    for key, value in zip(node.keys, node.values):
        if (
            isinstance(key, ast.Constant)
            and key.value == 'type'
            and isinstance(value, ast.Constant)
            and value.value == wanted
        ):
            return True
    return False


def check_codex_cli_forwards_raw_items():
    # The fix above only works if CodexCLI actually forwards the raw payload. That happens inside
    # an async generator that spawns a process, so it cannot be called directly; read the AST.
    source = (SERVER / 'claude_cli.py').read_text(encoding='utf-8', errors='replace')
    yielded_dicts = [
        node.value
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Yield) and isinstance(node.value, ast.Dict)
    ]
    check(
        '(9) CodexCLI attaches the raw payload to tool_call events',
        any(has_type(d, 'tool_call') and 'item' in dict_keys(d) for d in yielded_dicts),
    )
    check(
        '(9) CodexCLI also forwards unknown items (e.g. a file patch) so the caller can find paths',
        any(has_type(d, 'item') and 'item' in dict_keys(d) for d in yielded_dicts),
    )


# (10) Switching to Claude and back must NOT resume the old Codex thread.
def check_provider_switch_drops_codex_thread():
    stub_codex('gpt-5.5')
    codex = CodexWorks(cwd=BRAIN, model='gpt-5.5', instructions='SYS')
    main.CodexCLI = lambda **kw: codex
    main._TG_SESS.clear()
    ask('lượt codex')
    codex.session_id = 'thread-1'  # Codex has opened a thread for this session

    # ... and now the user switches to Claude and keeps talking.
    stub_dependencies('anthropic-cli', 'cli', '', 'opus')
    main.claude_engine = lambda **kw: ClaudeHiccups(**kw)
    ask('lượt claude chen vào')

    tg_session = main._TG_SESS.get('1', {})
    check(
        '(10) a Claude turn in between clears the Codex thread link',
        not (tg_session.get('codex') and getattr(main._TG_SESS['1']['codex'], 'session_id', None)),
    )


# (8) Dashboard: the `response` frame must not live inside the event loop.
def is_claude_query_loop(node):
    """`async for ... in cli.query(...)`, or `claude_warm.query(cli, ...)` (the same turn on a warm
    process)."""
    if not (
        isinstance(node, ast.AsyncFor)
        and isinstance(node.iter, ast.Call)
        and isinstance(node.iter.func, ast.Attribute)
        and node.iter.func.attr == 'query'
        and isinstance(node.iter.func.value, ast.Name)
    ):
        return False
    receiver = node.iter.func.value.id
    if receiver == 'cli':
        return True
    args = node.iter.args
    return (
        receiver == 'claude_warm'
        and bool(args)
        and isinstance(args[0], ast.Name)
        and args[0].id == 'cli'
    )


def check_dashboard_response_frame():
    tree = ast.parse((SERVER / 'main.py').read_text(encoding='utf-8', errors='replace'))
    do_turn = next(
        (
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == '_do_turn'
        ),
        None,
    )
    check('(8) _do_turn is found', do_turn is not None)
    if do_turn is None:
        return
    # The turn engine: `_do_turn` builds a `_ChatTurn` and hands it to `_run_chat_turn`, whose helpers sit at
    # module level from `class _TurnFrames` down to `_chat_socket`. Walk all of it as one body.
    first = next(n.lineno for n in tree.body if isinstance(n, ast.ClassDef) and n.name == '_TurnFrames')
    last = next(
        n.lineno for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == '_chat_socket'
    )
    do_turn = ast.Module(
        body=[do_turn] + [n for n in tree.body if first <= n.lineno < last], type_ignores=[]
    )
    loops = [node for node in ast.walk(do_turn) if is_claude_query_loop(node)]
    check("(8) the Claude branch's event loop is found", len(loops) == 1)
    if len(loops) == 1:
        loop = loops[0]
        strings = [
            node.value
            for node in ast.walk(loop)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        ]
        check(
            '(8) the `response` frame is NOT inside the loop (no `final` still yields `response`)',
            'response' not in strings,
        )
        # A stream cut short never delivers `final`, so the streamed part must be kept to return.
        accumulations = [
            node
            for node in ast.walk(loop)
            if isinstance(node, ast.AugAssign) and isinstance(node.op, ast.Add)
        ]
        check('(8) the loop accumulates streamed text as a fallback', len(accumulations) >= 1)
    response_frames = sum(
        1
        for node in ast.walk(do_turn)
        if isinstance(node, ast.Constant) and node.value == 'response'
    )
    check('(8) every engine branch still sends its own response frame', response_frames >= 4)


check_resume_failure_recovers()
check_forced_model_is_saved_and_announced()
check_mid_turn_error_is_not_fatal()
check_compaction_runs_in_background()
check_path_harvesting()
check_codex_written_file_is_attached()
check_codex_cli_forwards_raw_items()
check_provider_switch_drops_codex_thread()
check_dashboard_response_frame()

print()
if failures:
    print(f'FAIL {len(failures)} test: ' + ', '.join(failures))
    sys.exit(1)
print('TẤT CẢ PASS')
