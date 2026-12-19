"""A plan card that lost its sign-in hands the turn on, the way an exhausted one does (2026-11-12).

    python tests/run.py signin_loss_route     (no network, no real CLI)

Reported by the owner on 12/11/2026 with a customer's screenshot: a bot whose agent ran on
ChatGPT lost that sign-in at 11:13, and from then on every turn failed ("when ChatGPT is signed
out it does not move to the other routes to answer") although another model was signed in. Up
to then only a QUOTA refusal moved a turn on (spec 6.4, tests/python/test_chat_doi_duong.py).

What this file covers:
  1. the detector `signin_loss.is_signin_error`: the CLIs' own sentences only, never an MCP
     server's 401 and never a long answer that merely quotes the words;
  2. a REAL web turn through `main.websocket_endpoint` on a fake Codex CLI: account 1 refuses
     for a lost sign-in before writing anything -> the turn runs again at once with no error
     bubble; once a tool has been called it never runs again;
  3. the mark: MAIN and a pinned chat (an agent's or bot's model) skip a signed-out card; a
     sign-in, choosing the card, or the retry window running out lifts it; the chip never calls
     it "out of quota";
  4. channel turns: their error strings are recognised and a customer bot hops as well;
  5. a workflow step runs again on a route that can run; a team member's own model falls back
     to the main model.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-signin-loss-'))

from fastapi import WebSocketDisconnect  # noqa: E402

import main  # noqa: E402
import model_routing  # noqa: E402
import plan_accounts  # noqa: E402
import signin_loss  # noqa: E402
import team_runner  # noqa: E402
from chat_runtime import ChatRuntime  # noqa: E402
from sessions import SessionStore  # noqa: E402

_fails = []
# Originals, restored once the web turns have swapped in fixed answers.
_REAL_CHAT_PROVIDER = main._chat_provider
_REAL_HAS_EXTRA = plan_accounts.has_extra
# Codex CLI's words when its refresh token is dead (connect_health.py, incident of 2026-07-30).
LOST = (
    'Your access token could not be refreshed because your refresh token was already used. '
    'Please log out and sign in again.'
)
LIMIT = "You've hit your usage limit. Upgrade to Pro or try again later."
CHATGPT = 'openai-oauth'
LUNA = 'gpt-5.6-luna'
ACC2_TEXT = 'Account 2 answers here.'
# The sentence a signed-out route line must carry, in either UI language.
SIGNIN_WORDS = ('mất đăng nhập', 'lost its sign-in')
UNAUTHORIZED = '⚠ ChatGPT 401: Unauthorized'
OAUTH_ROUTE = (CHATGPT, 'oauth', '', LUNA)


def check(name, cond, extra=''):
    failed = not cond
    tail = f'  [{extra}]' if failed and extra else ''
    print(('FAIL ' if failed else 'ok   ') + name + tail)
    if failed:
        _fails.append(name)


def says_signin(text):
    return any(w in (text or '') for w in SIGNIN_WORDS)


def _noop(*_a, **_k):
    return None


async def _none(*_a, **_k):
    return None


class _FakeSocket:
    """Delivers one JSON message, records every frame sent back, then hangs up after turn_done."""

    cookies = {}

    def __init__(self, payload):
        self._pending = json.dumps(payload)
        self.frames_out = []

    async def accept(self):
        pass

    async def close(self, code=None):
        pass

    async def send_text(self, value):
        self.frames_out.append(json.loads(value))

    async def receive_text(self):
        if self._pending is not None:
            first, self._pending = self._pending, None
            return first
        tries = 400
        while tries and not any(f.get('type') == 'turn_done' for f in self.frames_out):
            await asyncio.sleep(0.02)
            tries -= 1
        raise WebSocketDisconnect()


def _codex_double(script):
    """Build a CodexCLI stand-in: account 1 (no codex_home) plays `script`, account 2 answers."""
    turns = []
    second = (
        {'type': 'text', 'content': ACC2_TEXT},
        {'type': 'final', 'content': ACC2_TEXT, 'tokens_in': 10, 'tokens_out': 5},
    )

    class CodexDouble:
        def __init__(self, cwd=None, model=None, tag=None, instructions=None):
            self.session_id = self.profile = self.codex_home = None
            self.extra_config = []

        def is_available(self):
            return True

        async def query(self, prompt):
            who = 'acc2' if self.codex_home else 'main'
            turns.append(who)
            for ev in script if who == 'main' else second:
                yield ev

    return CodexDouble, turns


def _chatgpt_pair():
    rows = [{'id': acc, 'label': '', 'enabled': True} for acc in ('main', 'acc2')]
    return {
        'order': [CHATGPT],
        'main': {'provider': CHATGPT, 'model': LUNA},
        'accounts': {CHATGPT: rows},
    }


def _login_second_account():
    tokens = {'tokens': {'access_token': 'x', 'refresh_token': 'y'}}
    auth = plan_accounts.home(CHATGPT, 'acc2') / 'auth.json'
    auth.write_text(json.dumps(tokens), encoding='utf-8')


def _forget_marks():
    model_routing.clear_rest(CHATGPT, 'main')
    model_routing.clear_rest(CHATGPT, 'acc2')
    main._PIN_LIMITED.clear()
    main._SIGNED_OUT.clear()
    main._SIGNED_OUT_TOLD.clear()


def _web_turn(mp, tmpdir, script, sid):
    _forget_marks()
    _login_second_account()
    rt = ChatRuntime()
    store = SessionStore(tmpdir / f'{sid}.db')
    question = {'message': "Summarise this week's revenue", 'brain': 'brain', 'session_id': sid}
    ws = _FakeSocket(question)
    codex, turns = _codex_double(script)
    settings = {'model': _chatgpt_pair()}
    patches = [
        (main, '_CHAT_RUNTIME', rt),
        (main, 'get_store', lambda: store),
        (main.cfgmod, 'gate_active', lambda: False),
        (main.cfgmod, 'read_settings', lambda: settings),
        (main, '_chat_provider', lambda _cfg: OAUTH_ROUTE),
        (main, '_routing_connected_ids', lambda _s: [CHATGPT]),
        (main, '_reasoning_level', lambda _cfg: 'off'),
        (main, '_codex_safe_model', lambda m: m or LUNA),
        (main, 'build_system_prompt', lambda *a, **k: 'system'),
        (main.channel_context, 'build_channel_block', lambda *a, **k: ''),
        (main, 'claude_engine', lambda **_kw: SimpleNamespace(session_id=None)),
        (main, 'CodexCLI', codex),
        (main, '_apply_codex_hub', _noop),
        (main.openai_oauth, 'write_codex_auth', _noop),
        (main, '_schedule_registry_discovery_shadow', _noop),
        (main, 'log_conversation', _noop),
        (main.usage_store, 'record', _noop),
        (main, '_schedule_cancel_action', _none),
        (main.learn_feature, 'enqueue', _none),
    ]
    for target, name, value in patches:
        mp.setattr(target, name, value)

    async def drive():
        await main.websocket_endpoint(ws)
        for _tick in range(60):
            if rt.get_job(sid) is None:
                return
            await asyncio.sleep(0.02)

    asyncio.run(drive())
    main.limit_resume.REGISTRY.cancel(sid)
    return ws, store, turns


def _frames(ws, kind):
    return [f for f in ws.frames_out if f.get('type') == kind]


def _detector():
    hit = signin_loss.is_signin_error
    claude_line = 'Not logged in · Please run /login'
    quoting = "When the CLI prints 'Not logged in', run the login again. " * 12
    rows = (
        ("detector: Codex's dead refresh token", hit(LOST)),
        (
            "detector: Codex's error with its last log lines",
            hit('Codex lỗi (exit 1):\nstarting\n' + LOST),
        ),
        ("detector: the ChatGPT backend's 401", hit(UNAUTHORIZED)),
        (
            "detector: Naota's own 'not signed in to ChatGPT' sentences",
            hit('⚠ Chưa đăng nhập được ChatGPT nên bot không gọi được model.')
            and hit('Not signed in to ChatGPT (OAuth). Go to Models to connect.'),
        ),
        (
            "detector: Claude Code's line, as an error and as a short answer",
            hit(claude_line) and hit(claude_line, answer=True),
        ),
        (
            "detector: an MCP server's 401 is not the plan's sign-in",
            not hit('MCP client for `canva` failed to start: 401 Unauthorized'),
        ),
        (
            'detector: a quota sentence, a plain error and nothing are not a sign-in',
            not any(hit(s) for s in (LIMIT, '⚠ Engine returned nothing.', '', None)),
        ),
        (
            'detector: a long answer quoting the words is left alone',
            not hit(quoting, answer=True),
        ),
        (
            'detector: ChatGPT 403 (a region block, a challenge page) is not read as a lost sign-in',
            not hit('ChatGPT 403: Forbidden'),
        ),
    )
    for label, verdict in rows:
        check(label, verdict)
    lost_text = main._signin_lost_text
    check(
        'main: only plan cards have a sign-in to lose',
        lost_text(CHATGPT, LOST) and not lost_text('groq', '401 Unauthorized'),
    )
    check('main: a quota sentence is never a sign-in loss', not lost_text(CHATGPT, LIMIT))


def _web_turns(mp, folder):
    # Refused before a single word: the same turn runs again at once on account 2.
    ws, store, ran = _web_turn(mp, folder, [{'type': 'error', 'content': LOST}], 'sess-a')
    check(
        'web: account 1 is refused, account 2 runs the same turn',
        ran == ['main', 'acc2'],
        str(ran),
    )
    moved = _frames(ws, 'reroute')
    check('web: ONE line says the route changed', len(moved) == 1, str(moved))
    if len(moved) > 0:
        line = moved[0].get('content') or ''
        no_quota = not any(w in line for w in ('hết lượt', 'quota'))
        named = 'ChatGPT' in line and says_signin(line)
        check('web: the line names the sign-in, not quota', named and no_quota, line)
        check('web: the line has no long dash', all(d not in line for d in ('\u2014', '\u2013')))
    errors = _frames(ws, 'error')
    check('web: the owner sees no error bubble', not errors, str(errors))
    spoken = [f for f in _frames(ws, 'response') if (f.get('content') or '').strip()]
    check("web: the answer is account 2's", len(spoken) == 1 and spoken[0]['content'] == ACC2_TEXT)
    history = [(m['role'], m['content']) for m in store.get_messages('sess-a')]
    check(
        'web: the session keeps the question and the real answer only',
        history == [('user', "Summarise this week's revenue"), ('assistant', ACC2_TEXT)],
        str([(role, text[:30]) for role, text in history]),
    )
    check('web: account 1 rests', model_routing.resting_until(CHATGPT, 'main') > 0)
    check(
        'web: the card is not marked signed out while account 2 can run',
        not main._signed_out_until(CHATGPT),
    )
    check('web: nothing is marked out of quota', not main._pin_limited_until(CHATGPT))
    check("web: no 'run again' card", not _frames(ws, 'resume'))

    # Refused after a tool call: it never runs again anywhere else.
    script = [
        {'type': 'tool_call', 'name': 'zalo_send_message', 'input': {}},
        {'type': 'error', 'content': LOST},
    ]
    ws, store, ran = _web_turn(mp, folder, script, 'sess-b')
    check('web, tool already called: no second run', ran == ['main'], str(ran))
    check('web, tool already called: no route line', not _frames(ws, 'reroute'))
    errors = _frames(ws, 'error')
    readable = len(errors) == 1 and all(w in errors[0]['content'] for w in ('ChatGPT', 'Models'))
    check(
        'web, tool already called: the error says to sign in again, in words the owner reads',
        readable,
        str(errors),
    )

    # A single account and no other card: the refusal is shown and the card is marked.
    _forget_marks()
    mp.setattr(plan_accounts, 'has_extra', lambda _m, _p: False)
    try:
        main._note_signin_lost(CHATGPT)
        check(
            'one account: the card is marked signed out',
            main._signed_out_until(CHATGPT) > time.time(),
        )
        rested = model_routing.resting_until(CHATGPT, 'main') or main._pin_limited_until(CHATGPT)
        check('one account: nothing rests as if out of quota', not rested)
    finally:
        mp.setattr(plan_accounts, 'has_extra', _REAL_HAS_EXTRA)
    _forget_marks()


def _groq_settings(order):
    return {
        'order': order,
        'main': {'provider': CHATGPT, 'model': LUNA},
        'groq_api_key': 'gsk_test',
        'profiles': {'groq': {'model': 'llama-4', 'reasoning': 'off'}},
    }


def _mark(mp):
    cards = [CHATGPT, 'groq', 'anthropic-cli']
    cfg = _groq_settings(list(cards))
    mp.setattr(main.cfgmod, 'read_settings', lambda: {'model': cfg})
    mp.setattr(main, '_routing_connected_ids', lambda _s: list(cards))
    mp.setattr(main, '_chat_provider', _REAL_CHAT_PROVIDER)
    _forget_marks()
    check('mark: a card nobody marked can run', main._route_ready(cfg, CHATGPT))
    told = list()
    mp.setattr(main.inbox, 'add', lambda text, **kw: told.append((text, kw)) or {})
    for _ in range(2):
        main._note_signin_lost(CHATGPT)
    check('mark: a signed-out card cannot take a turn', not main._route_ready(cfg, CHATGPT))
    once = len(told) == 1 and all(w in told[0][0] for w in ('ChatGPT', 'Models'))
    check('mark: the owner is told once, not at every refusal', once, str(told))
    route = main._chat_provider(cfg)
    check(
        'mark: MAIN signed out -> the chat starts on the next card that can run',
        route[0] == 'groq' and route[3] == 'llama-4',
        str(route),
    )

    # An agent's (or bot's) own model is a pin: signed out, it falls back to the main route.
    pin_cfg = dict(
        cfg, order=['groq', CHATGPT, 'anthropic-cli'], main={'provider': 'groq', 'model': 'llama-4'}
    )
    pinned = {'pinned_provider': CHATGPT, 'pinned_model': LUNA}
    route = main._chat_provider_for_session(pin_cfg, pinned)
    check(
        'pin: an agent set to ChatGPT runs on the main model while ChatGPT is signed out',
        route[0] == 'groq',
        str(route),
    )
    mp.setattr(main, '_model_cua_agent', lambda _b, _s: {'provider': CHATGPT, 'model': LUNA})
    sales_bot = {'id': 'b1', 'agent': {'brain': 'brain', 'slug': 'sales'}}
    check(
        'pin: a customer bot on that agent runs on the main model too',
        main._chat_provider_bot(pin_cfg, sales_bot)[0] == 'groq',
    )

    view = main._route_view(pin_cfg, pinned)
    expect = {'fallback': True, 'reason': 'signin', 'provider': 'groq'}
    check(
        'chip: the fallback reason is the sign-in',
        all(view.get(k) == v for k, v in expect.items()),
        str(view),
    )
    check(
        "chip: the card is listed as signed out and never as 'out of quota until'",
        view.get('signed_out') == [CHATGPT] and CHATGPT not in (view.get('limited') or {}),
        str(view),
    )
    check(
        'chip: the sentence says sign-in', says_signin(view.get('content', '')), view.get('content')
    )

    nxt = main._chat_next_route(cfg, CHATGPT, reason='signin')
    check(
        'next route: the next card of the usage order',
        bool(nxt) and nxt['route'][0] == 'groq',
        str(nxt),
    )
    check(
        'next route: the status line says why',
        bool(nxt) and 'Groq' in nxt['status'] and says_signin(nxt['status']),
        str(nxt.get('status')),
    )

    # Ways the mark is lifted.
    main._plan_main_signed_in(CHATGPT)
    check(
        'lift: signing in again lifts the mark at once',
        not main._signed_out_until(CHATGPT) and main._route_ready(cfg, CHATGPT),
    )
    check(
        'lift: after a sign-in the pinned agent is back on its own model',
        main._chat_provider_for_session(pin_cfg, pinned)[0] == CHATGPT,
    )
    main._note_signin_lost(CHATGPT)
    check('lift: a loss after a fresh sign-in is told again', len(told) == 2, str(len(told)))
    check(
        'lift: choosing the card on purpose lifts it',
        main._clear_pin_limit(CHATGPT) is True and not main._signed_out_until(CHATGPT),
    )
    t0 = 1000.0
    main._note_signin_lost(CHATGPT, now=t0)
    check(
        'lift: the mark stands inside the retry window',
        main._signed_out_until(CHATGPT, now=t0 + 60) > 0,
    )
    after = t0 + signin_loss.RETRY_S + 1
    check(
        'lift: after the window one turn tries the card again',
        main._signed_out_until(CHATGPT, now=after) == 0,
    )
    check(
        'mark: an API card is never marked',
        main._note_signin_lost('groq') is None and not main._SIGNED_OUT.get('groq'),
    )
    _forget_marks()


def _channels(mp):
    cfg = _groq_settings([CHATGPT, 'groq'])
    mp.setattr(main.cfgmod, 'read_settings', lambda: {'model': cfg})
    mp.setattr(main, '_routing_connected_ids', lambda _s: [CHATGPT, 'groq'])
    mp.setattr(main.inbox, 'add', lambda text, **kw: {})
    _forget_marks()
    signed_out = main._tg_signin_out
    plain = signed_out('⚠ Codex không trả về nội dung nào.', CHATGPT)
    check(
        'channel: an ordinary error is not a sign-in loss and marks nothing',
        not plain and not main._SIGNED_OUT,
    )
    check(
        "channel: Codex's refusal is recognised and the card is marked",
        signed_out('⚠ ' + LOST, CHATGPT) and main._signed_out_until(CHATGPT) > 0,
    )
    _forget_marks()
    bot_sentence = (
        '⚠ Chưa đăng nhập được ChatGPT nên bot không gọi được model. '
        'Vào trang Models kết nối lại tài khoản ChatGPT rồi nhắn lại.'
    )
    check("channel: the bot path's own sentence is recognised", signed_out(bot_sentence, CHATGPT))
    _forget_marks()

    # A customer bot whose agent runs on ChatGPT: the next card answers the refused turn,
    # inside the same turn.
    calls, lines = [], []

    async def fake_engine(text, meta, progress, *, prov, **_kw):
        calls.append(prov)
        if prov == CHATGPT:
            return UNAUTHORIZED
        return {'text': 'Dạ, shop còn hàng ạ.', 'files': []}

    async def progress(msg):
        lines.append(msg)

    def answer(question, chat_id, channel, **extra):
        meta = {'chat_id': chat_id}
        turn = main._tg_answer(question, meta, progress, channel=channel, ghi_kho=False, **extra)
        return asyncio.run(turn)

    mp.setattr(main, '_tg_answer_engine', fake_engine)
    mp.setattr(main, '_chat_provider_bot', lambda _m, _b: OAUTH_ROUTE)
    mp.setattr(main, '_record_quality_shadow', _noop)
    shop = {
        'id': 'b1',
        'slug': 'shop',
        'brain': 'brain',
        'agent': {'brain': 'brain', 'slug': 'sales'},
    }
    out = answer('Shop còn hàng không?', 'c1', 'zalo', bot=shop)
    check(
        'bot: the turn ChatGPT refused is answered by the next card',
        calls == [CHATGPT, 'groq'],
        str(calls),
    )
    check(
        'bot: the customer gets the real answer',
        isinstance(out, dict) and out.get('text') == 'Dạ, shop còn hàng ạ.',
        str(out),
    )
    check(
        'bot: the customer never sees the routing line',
        all('↻' not in str(s) for s in lines),
        str(lines),
    )
    check(
        "bot: ChatGPT is marked, so the bot's next turns start elsewhere",
        main._signed_out_until(CHATGPT) > 0,
    )
    _forget_marks()

    # The owner's own channel turn hops too, and is told why.
    del calls[:], lines[:]
    mp.setattr(main, '_chat_provider_kenh', lambda _m, _c, _k='': OAUTH_ROUTE)

    async def quiet(*_a, **_k):
        return ''

    mp.setattr(main, '_canh_bao_hua_suong', quiet)
    out = answer('Doanh thu hôm nay?', 'owner1', 'telegram')
    check(
        'owner channel: the turn moves to the next card',
        calls == [CHATGPT, 'groq'] and isinstance(out, dict),
        str(calls),
    )
    hops = [s for s in lines if '↻' in str(s) and says_signin(s)]
    check('owner channel: one line says the sign-in was lost', len(hops) == 1, str(lines))
    _forget_marks()

    # Once a tool has run (a "⚙" line) nothing runs twice.
    del calls[:]

    async def acted_engine(text, meta, progress, *, prov, **_kw):
        calls.append(prov)
        await progress('⚙ Đang dùng công cụ: zalo_send_message')
        return UNAUTHORIZED

    mp.setattr(main, '_tg_answer_engine', acted_engine)
    out = answer('Gửi báo giá', 'c2', 'zalo', bot=shop)
    check(
        'bot, tool already called: no second run',
        calls == [CHATGPT] and isinstance(out, str),
        str(calls),
    )
    _forget_marks()


def _fake_engine(prov, script, acc='main'):
    async def query(prompt):
        for event in script:
            yield event

    return SimpleNamespace(query=query, account_provider=prov, account_id=acc)


def _run_step(builds, prompt='go'):
    """Drive main._step_run with a builder handing out `builds` in order (the last repeats)."""
    built = []

    def factory():
        engine = builds[min(len(built), len(builds) - 1)]
        built.append(engine)
        return engine

    async def collect():
        return [e async for e in main._step_run(factory, prompt)]

    return asyncio.run(collect()), built


def _kinds(events):
    return [e['type'] for e in events]


def _workflow_and_team(mp):
    mp.setattr(main.inbox, 'add', lambda text, **kw: {})
    _forget_marks()
    refused = [{'type': 'error', 'content': LOST}]
    ok = [{'type': 'text', 'content': 'Done.'}, {'type': 'final', 'content': 'Done.'}]

    evs, made = _run_step([_fake_engine(CHATGPT, refused), _fake_engine('anthropic-cli', ok)])
    check(
        'step: refused for a lost sign-in -> runs again on the engine built next',
        len(made) == 2 and _kinds(evs) == ['text', 'final'],
        str(evs),
    )
    check('step: the refusal is not shown when another route answered', 'error' not in _kinds(evs))
    check('step: the card is marked', main._signed_out_until(CHATGPT) > 0)
    _forget_marks()

    evs, made = _run_step([_fake_engine(CHATGPT, refused)])
    check(
        'step: no other route -> the refusal comes out as before',
        len(made) == 2 and _kinds(evs) == ['error'] and evs[0]['content'] == LOST,
        str(evs),
    )
    _forget_marks()

    acted = [{'type': 'tool_call', 'name': 'zalo_send_message'}] + refused
    evs, made = _run_step([_fake_engine(CHATGPT, acted), _fake_engine('anthropic-cli', ok)])
    check(
        'step: a tool already ran -> never run twice',
        len(made) == 1 and _kinds(evs) == ['tool_call', 'error'],
        str(evs),
    )
    check(
        'step: an error after a tool call marks nothing here', not main._signed_out_until(CHATGPT)
    )
    _forget_marks()

    evs, made = _run_step([_fake_engine(CHATGPT, ok)])
    check(
        'step: a healthy plan engine passes through unchanged',
        len(made) == 1 and evs == ok,
        str(evs),
    )
    bare = SimpleNamespace(query=_fake_engine('x', refused).query)
    evs, made = _run_step([bare])
    check(
        'step: an engine that is not a plan card is left alone',
        len(made) == 1 and evs[0]['type'] == 'error',
    )
    _forget_marks()

    claude_says = [{'type': 'final', 'content': 'Not logged in · Please run /login'}]
    evs, made = _run_step([_fake_engine('anthropic-cli', claude_says), _fake_engine(CHATGPT, ok)])
    check(
        "step: Claude Code's 'Not logged in' printed as the answer is a refusal too",
        len(made) == 2
        and _kinds(evs) == ['text', 'final']
        and main._signed_out_until('anthropic-cli') > 0,
        str(evs),
    )
    _forget_marks()

    # Source wiring: both step runners build engines through `_step_run`; `_mk` reads the mark.
    src = (SERVER / 'main.py').read_text(encoding='utf-8')
    check(
        'wiring: both workflow step runners go through _step_run',
        src.count('async for ev in _step_run(') == 2,
    )
    start = src.index('    def make_engine(sysprompt, model=None')
    mk = src[start : src.index('    def agent_prompt(aslug')]
    check(
        'wiring: _mk sends an ungated step off a signed-out card, and keeps a gated one on its safety rail',
        all(piece in mk for piece in ('_signed_out_until(prov)', 'if gated and not signed_out')),
    )

    # A team member's own model on a signed-out card: the turn is built on the main model,
    # together with the reason.
    main._SIGNED_OUT[CHATGPT] = time.time() + 300
    available, why = main._agent_spec_available({'provider': CHATGPT, 'model': LUNA}, {})
    check(
        "team: a signed-out card is not available for a member's own model",
        available is False and 'ChatGPT' in why,
        why,
    )
    spec = main.team_engine.choose_spec(
        LUNA,
        CHATGPT,
        {'provider': 'anthropic-cli', 'model': 'opus'},
        main._agent_model_provider,
        lambda sp: main._agent_spec_available(sp, {}),
    )
    on_main = spec['provider'] == 'anthropic-cli' and spec['source'] == 'main'
    check(
        'team: the turn runs on the main model and says why',
        on_main and 'đăng nhập' in spec['note'],
        str(spec),
    )
    _forget_marks()
    err = team_runner.EngineOutcomeError('error_event', LOST)
    nothing_next = main._team_quota_next(CHATGPT, SimpleNamespace(account_id='main'), err) == {}
    check(
        'team: a turn refused for a lost sign-in marks the card',
        nothing_next and main._signed_out_until(CHATGPT) > 0,
    )
    _forget_marks()


def run_all(mp, folder):
    _detector()
    _web_turns(mp, folder)
    for part in (_mark, _channels, _workflow_and_team):
        part(mp)


def test_signin_loss_route(monkeypatch, tmp_path):
    run_all(monkeypatch, tmp_path)
    assert not _fails, _fails


class _Patch:
    """Minimal monkeypatch for running this file directly: remembers and restores attributes."""

    def __init__(self):
        self._saved = []

    def setattr(self, obj, attr, value):
        self._saved.append((obj, attr, getattr(obj, attr)))
        setattr(obj, attr, value)

    def restore(self):
        while self._saved:
            obj, attr, before = self._saved.pop()
            setattr(obj, attr, before)


if __name__ == '__main__':
    patcher = _Patch()
    try:
        run_all(patcher, Path(tempfile.mkdtemp(prefix='naota-signin-loss-run-')))
    finally:
        patcher.restore()
    print('\nFAILED: ' + ', '.join(_fails) if _fails else '\nAll passed')
    sys.exit(1 if _fails else 0)
