"""A chat turn moves to another route by itself when it runs out of quota (model-routing-spec 6.4).

    python tests/run.py chat_doi_duong

The rule: if a turn fails on quota BEFORE it has produced any text or tool call,
it is run again at once on the next route (the next account of the same card,
then the next card in the usage order), with one line such as "Đang dùng ChatGPT
vì Claude hết lượt". A failure part-way through stops and offers a "Chạy lại"
button instead. A turn that already called a tool is never rerun automatically,
so nothing gets sent or posted twice.

This file pushes REAL turns through `main.websocket_endpoint`, backed by a fake
Codex CLI with two accounts:
  1. account 1 is out of quota from the start: the turn reruns on account 2 and
     the user never sees an error;
  2. account 1 writes part of an answer, then runs out: the partial answer stays
     and a "Chạy lại" card appears (no automatic rerun);
  3. account 1 calls a tool, then runs out: no rerun on another route.
It also checks the next-route picker, the Telegram path, and the wiring in the
source.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-doiduong-'))

from fastapi import WebSocketDisconnect  # noqa: E402

import main  # noqa: E402
import model_routing  # noqa: E402
import plan_accounts  # noqa: E402
from chat_runtime import ChatRuntime  # noqa: E402
from sessions import SessionStore  # noqa: E402

_failed_names = []
QUOTA_ERROR = "You've hit your usage limit. Upgrade to Pro or try again later."
QUESTION = 'Tóm tắt giúp anh doanh thu tuần này'
SECOND_ACCOUNT_ANSWER = 'Tài khoản 2 trả lời đây.'


def check(name, cond, detail='') -> None:
    print(('ok   ' if cond else 'FAIL ') + name + (f'  [{detail}]' if not cond and detail else ''))
    if not cond:
        _failed_names.append(name)


class OneMessageSocket:
    """A WebSocket that delivers one message, then disconnects once the turn is done."""

    cookies = {}

    def __init__(self, payload) -> None:
        self._pending = json.dumps(payload)
        self.sent = []

    async def accept(self) -> None:
        pass

    async def close(self, code=None) -> None:
        pass

    async def send_text(self, value) -> None:
        self.sent.append(json.loads(value))

    async def receive_text(self):
        if self._pending is not None:
            message, self._pending = self._pending, None
            return message
        for _ in range(400):
            if any(frame.get('type') == 'turn_done' for frame in self.sent):
                break
            await asyncio.sleep(0.02)
        raise WebSocketDisconnect()

    def frames(self, frame_type):
        return [frame for frame in self.sent if frame.get('type') == frame_type]

    def index_of(self, frame_type, last=False):
        positions = [idx for idx, frame in enumerate(self.sent) if frame.get('type') == frame_type]
        if not positions:
            return -1
        return positions[-1] if last else positions[0]


def make_codex(first_account_events):
    """A fake CodexCLI class. Account 1 (no codex_home) replays the given events;
    account 2 answers in full. Also returns the list of accounts that ran, in order."""
    accounts_run = []

    class FakeCodex:
        def __init__(self, cwd=None, model=None, tag=None, instructions=None) -> None:
            self.session_id = None
            self.profile = None
            self.extra_config = []
            self.codex_home = None

        def is_available(self):
            return True

        async def query(self, prompt):
            account = 'acc2' if self.codex_home else 'main'
            accounts_run.append(account)
            if account == 'main':
                for event in first_account_events:
                    yield event
                return
            yield {'type': 'text', 'content': SECOND_ACCOUNT_ANSWER}
            yield {
                'type': 'final',
                'content': SECOND_ACCOUNT_ANSWER,
                'tokens_in': 10,
                'tokens_out': 5,
            }

    return FakeCodex, accounts_run


def two_account_model_settings():
    return {
        'order': ['openai-oauth'],
        'main': {'provider': 'openai-oauth', 'model': 'gpt-5.6-luna'},
        'accounts': {
            'openai-oauth': [
                {'id': 'main', 'label': '', 'enabled': True},
                {'id': 'acc2', 'label': '', 'enabled': True},
            ]
        },
    }


def sign_in_second_account() -> None:
    folder = plan_accounts.home('openai-oauth', 'acc2')
    (folder / 'auth.json').write_text(
        json.dumps({'tokens': {'access_token': 'x', 'refresh_token': 'y'}}), encoding='utf-8'
    )


def clear_rests() -> None:
    model_routing.clear_rest('openai-oauth', 'main')
    model_routing.clear_rest('openai-oauth', 'acc2')
    main._PIN_LIMITED.pop('openai-oauth', None)


async def do_nothing(*_a, **_k) -> None:
    return


def run_one_turn(patcher, tmpdir, first_account_events, sid):
    """Push one real turn through websocket_endpoint. Returns (socket, store, accounts run)."""
    clear_rests()
    sign_in_second_account()
    runtime = ChatRuntime()
    store = SessionStore(tmpdir / f'{sid}.db')
    sock = OneMessageSocket({'message': QUESTION, 'brain': 'brain', 'session_id': sid})
    codex_class, accounts_run = make_codex(first_account_events)
    model_settings = two_account_model_settings()

    stubs = [
        (main, '_CHAT_RUNTIME', runtime),
        (main, 'get_store', lambda: store),
        (main.cfgmod, 'gate_active', lambda: False),
        (main.cfgmod, 'read_settings', lambda: {'model': model_settings}),
        (main, '_chat_provider', lambda _cfg: ('openai-oauth', 'oauth', '', 'gpt-5.6-luna')),
        (main, '_routing_connected_ids', lambda _s: ['openai-oauth']),
        (main, '_reasoning_level', lambda _cfg: 'off'),
        (main, '_codex_safe_model', lambda m: m or 'gpt-5.6-luna'),
        (main, 'build_system_prompt', lambda *a, **k: 'system'),
        (main.channel_context, 'build_channel_block', lambda *a, **k: ''),
        (main, 'claude_engine', lambda **_kw: SimpleNamespace(session_id=None)),
        (main, 'CodexCLI', codex_class),
        (main, '_apply_codex_hub', lambda *a, **k: None),
        (main.openai_oauth, 'write_codex_auth', lambda *a, **k: None),
        (main, '_schedule_registry_discovery_shadow', lambda *a, **k: None),
        (main, 'log_conversation', lambda *a, **k: None),
        (main.usage_store, 'record', lambda *a, **k: None),
        (main, '_schedule_cancel_action', do_nothing),
        (main.learn_feature, 'enqueue', do_nothing),
    ]
    for target, attribute, value in stubs:
        patcher.setattr(target, attribute, value)

    async def drive() -> None:
        await main.websocket_endpoint(sock)
        for _ in range(60):
            if runtime.get_job(sid) is None:
                break
            await asyncio.sleep(0.02)

    asyncio.run(drive())
    main.limit_resume.REGISTRY.cancel(sid)
    return sock, store, accounts_run


def has_text(frame):
    return bool((frame.get('content') or '').strip())


def main_test(patcher, tmp) -> None:
    # Scenario 1: out of quota before any text, so account 2 reruns the turn at once.
    sock, store, accounts_run = run_one_turn(
        patcher, tmp, [{'type': 'error', 'content': QUOTA_ERROR}], 'phien-a'
    )
    check(
        'account 1 runs first, then account 2 reruns the same turn',
        accounts_run == ['main', 'acc2'],
        str(accounts_run),
    )
    reroute_frames = sock.frames('reroute')
    check(
        'exactly ONE line announces the route change', len(reroute_frames) == 1, str(reroute_frames)
    )
    if reroute_frames:
        notice = reroute_frames[0].get('content') or ''
        check(
            'the line says what is in use now and why',
            'ChatGPT' in notice and '2' in notice and '1' in notice,
            notice,
        )
        check('the line has no long dash', '\u2014' not in notice and '–' not in notice)
    check(
        'the user sees no quota error bubble',
        not sock.frames('error'),
        str(sock.frames('error')),
    )
    check('no rerun-later card', not sock.frames('resume'))
    answers = [frame for frame in sock.frames('response') if has_text(frame)]
    check(
        "the answer is account 2's",
        len(answers) == 1 and answers[0]['content'] == SECOND_ACCOUNT_ANSWER,
    )
    check(
        'no empty response frame slips out',
        all(has_text(frame) for frame in sock.frames('response')),
    )
    history = store.get_messages('phien-a')
    check(
        'the session keeps only the real question and answer (no quota notice stored)',
        [(msg['role'], msg['content']) for msg in history]
        == [('user', QUESTION), ('assistant', SECOND_ACCOUNT_ANSWER)],
        str([(msg['role'], msg['content'][:30]) for msg in history]),
    )
    check('account 1 is resting', model_routing.resting_until('openai-oauth', 'main') > 0)
    check(
        'the ChatGPT card is not counted as out of quota (account 2 is left)',
        not main._pin_limited_until('openai-oauth'),
    )
    reroute_at = sock.index_of('reroute') if reroute_frames else -1
    first_response_at = sock.index_of('response')
    check('the route-change line comes before the answer', 0 <= reroute_at < first_response_at)
    # Every run of the turn tells the model chip where it is running (a route frame).
    route_frames = sock.frames('route')
    check(
        'one route frame per run, the rerun flagged rerouted',
        [bool(frame.get('rerouted')) for frame in route_frames] == [False, True],
        str(route_frames),
    )
    check(
        'route frames: same ChatGPT card (only the account changed), so not a fallback',
        all(
            frame.get('provider') == 'openai-oauth' and frame.get('fallback') is False
            for frame in route_frames
        ),
        str(route_frames),
    )
    last_route_at = sock.index_of('route', last=True) if route_frames else -1
    check(
        "the rerun's route frame comes after the route-change line",
        reroute_at < last_route_at < first_response_at,
    )

    # Scenario 2: part of an answer, then out of quota. Keep the partial text and
    # offer a rerun card, without rerunning on its own.
    partial_then_quota = [
        {'type': 'text', 'content': 'Doanh thu tuần này đạt '},
        {'type': 'error', 'content': QUOTA_ERROR},
    ]
    sock, store, accounts_run = run_one_turn(patcher, tmp, partial_then_quota, 'phien-b')
    check('partial answer: no rerun on another route', accounts_run == ['main'], str(accounts_run))
    check('partial answer: no route-change line', not sock.frames('reroute'))
    check('partial answer: the quota notice still shows', bool(sock.frames('error')))
    resume_cards = sock.frames('resume')
    check(
        'partial answer: a rerun card (partial, not automatic)',
        len(resume_cards) == 1
        and resume_cards[0].get('reason') == 'partial'
        and resume_cards[0].get('auto') is False,
        str(resume_cards),
    )
    history = store.get_messages('phien-b')
    check(
        'partial answer: the partial text is stored',
        bool(history)
        and history[-1]['role'] == 'assistant'
        and history[-1]['content'].startswith('Doanh thu tuần này'),
    )

    # Scenario 3: a tool was called, then out of quota. Never rerun elsewhere.
    tool_then_quota = [
        {'type': 'tool_call', 'name': 'zalo_send_message', 'input': {}},
        {'type': 'error', 'content': QUOTA_ERROR},
    ]
    sock, store, accounts_run = run_one_turn(patcher, tmp, tool_then_quota, 'phien-c')
    check('tool already called: no rerun', accounts_run == ['main'], str(accounts_run))
    check('tool already called: no route-change line', not sock.frames('reroute'))
    check('tool already called: the quota notice shows', bool(sock.frames('error')))
    clear_rests()

    # Part 4: choosing the next route.
    three_cards = {
        'order': ['openai-oauth', 'groq', 'anthropic-cli'],
        'groq_api_key': 'gsk_test',
        'profiles': {'groq': {'model': 'llama-4', 'reasoning': 'off'}},
    }
    patcher.setattr(
        main, '_routing_connected_ids', lambda _s: ['openai-oauth', 'groq', 'anthropic-cli']
    )
    main._PIN_LIMITED['openai-oauth'] = 9e12
    after_chatgpt = main._chat_next_route(three_cards, 'openai-oauth')
    check(
        'with the ChatGPT card out, the next card in the usage order is used (Groq)',
        bool(after_chatgpt)
        and after_chatgpt['route'][0] == 'groq'
        and after_chatgpt['route'][3] == 'llama-4',
        str(after_chatgpt),
    )
    check(
        'status line: now on Groq because ChatGPT is out',
        bool(after_chatgpt)
        and 'Groq' in after_chatgpt['status']
        and 'ChatGPT' in after_chatgpt['status'],
        str(after_chatgpt.get('status')),
    )
    after_groq = main._chat_next_route(three_cards, 'groq', 'gsk_test', after_chatgpt['tried'])
    check(
        'a route already tried in this turn is not picked again',
        bool(after_groq) and after_groq['route'][0] == 'anthropic-cli',
        str(after_groq.get('route')),
    )
    after_all = main._chat_next_route(three_cards, 'anthropic-cli', '', after_groq['tried'])
    check(
        'no routes left gives an empty result (the turn stops and reports as before)',
        after_all == {},
        str(after_all),
    )
    main._PIN_LIMITED.pop('openai-oauth', None)

    # Part 5: Telegram recognises a quota answer and rests that account.
    model_routing.clear_rest('groq', '-')
    groq_settings = {'groq_api_key': 'gsk_test'}
    check(
        "Telegram: an API provider's 429 counts as out of quota",
        main._tg_quota_out(
            '⚠ Error 429: rate limit reached', 'groq', 'api', 'gsk_test', groq_settings
        ),
    )
    check(
        'Telegram: an ordinary error is not out of quota',
        not main._tg_quota_out(
            '⚠ Engine không trả về nội dung nào.', 'groq', 'api', 'gsk_test', groq_settings
        ),
    )

    # Part 6: wiring in the source.
    main_src = (SERVER / 'main.py').read_text(encoding='utf-8')

    def between(start, end):
        return main_src[main_src.index(start) : main_src.index(end)]

    run_turn_src = between('        async def run_turn(', '        async def run_workflow_turn(')
    check(
        'run_turn allows at most 3 route changes',
        'hops_left=3)' in run_turn_src
        and 'engine_pass(detour["route"], detour["tried"], 3 - hops_used)' in run_turn_src,
    )
    check(
        'run_turn sends the reroute frame before rerunning',
        run_turn_src.index('turn_frame("reroute"') < run_turn_src.index('engine_pass(detour["route"]'),
    )
    do_turn_src = between('class _TurnFrames:', '        async def run_turn(')
    check(
        '_do_turn changes route only before any text or tool',
        'not t.ws.untouched()' in do_turn_src and 't.hops_left <= 0' in do_turn_src,
    )
    check(
        'the route decision sits BEFORE storing the notice and scheduling a rerun',
        do_turn_src.index('_chat_next_route(')
        < do_turn_src.index('_persist_limit_notice(t.store, t.sid'),
    )
    check('a turn that keeps its route releases the held frames', 'await t.ws.flush()' in do_turn_src)
    telegram_src = between('async def _tg_answer(text', 'async def _tg_answer_engine(')
    # Since 2026-11-12 the loop also moves on after a lost sign-in
    # (tests/python/test_signin_loss_route.py), and there a bot moves too. On
    # quota, a customer bot only moves when its own switch is on
    # (tests/python/test_bot_quota_fallback.py).
    check(
        'Telegram: a dedicated bot changes route on quota only with its switch on, and nobody changes route after a tool call',
        'bot_may_hop = not bot or chatbot_store.quota_fallback_on(bot)' in telegram_src
        and 'if bot_may_hop and _tg_quota_out(' in telegram_src
        and 'not tool_ran and len(tried) < REROUTE_MAX_HOPS' in telegram_src,
    )


def test_chat_doi_duong(monkeypatch, tmp_path) -> None:
    main_test(monkeypatch, tmp_path)
    assert not _failed_names, _failed_names


if __name__ == '__main__':

    class UndoablePatcher:
        """The small part of pytest's monkeypatch this file needs when run directly."""

        def __init__(self) -> None:
            self._originals = []

        def setattr(self, obj, name, value) -> None:
            self._originals.append((obj, name, getattr(obj, name)))
            setattr(obj, name, value)

        def undo(self) -> None:
            for obj, name, original in reversed(self._originals):
                setattr(obj, name, original)

    patcher = UndoablePatcher()
    tmp = Path(tempfile.mkdtemp(prefix='naota-doiduong-run-'))
    try:
        main_test(patcher, tmp)
    finally:
        patcher.undo()
    print(('\nFAILED: ' + ', '.join(_failed_names)) if _failed_names else '\nAll passed')
    sys.exit(1 if _failed_names else 0)
