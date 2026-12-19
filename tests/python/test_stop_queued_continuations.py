"""Pressing Stop in a web chat cancels what the stopped turn would have kicked off on its own, and only that.

The old behaviour: messages typed during an answer opened a new turn the moment the owner pressed
Stop, a naota_job op=then instruction left by the stopped turn sat pending for up to an hour and
then attached itself to a later turn's job, and a scheduled quota re-run of the chat still went
off. A first fix swept far too wide (every job's follow-up, GitHub fix rounds, follow-ups of older
jobs waiting on the chat), so the current rule is narrow:

- queued typed messages of the stopped turn never run and the page hears so (`steer_dropped`);
  a turn that ends normally still runs them, and a message queued with no steer id is reported
  by its client id;
- the chat's pending instruction is dropped, and so is the follow-up of a still-running job that
  this turn started; jobs from earlier turns or other chats, GitHub fix rounds and older
  follow-ups waiting on the chat stay as they are;
- the chat's quota re-run is cancelled with the same `resume`/`cancelled` event that a new
  message produces;
- /stop on Telegram and Zalo is unchanged.

Run:
    python tests/run.py stop_queued
"""

from _paths import SERVER  # noqa: E402,F401
import ast
import asyncio
import os
import sys
import tempfile
import time
import types
import uuid

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-stop-state-'))
os.environ.setdefault('BRAINS_DIR', tempfile.mkdtemp(prefix='naota-stop-brains-'))

import bot_gateway  # noqa: E402
import chat_runtime  # noqa: E402
import limit_resume  # noqa: E402
import localefmt  # noqa: E402
import luot_dang_chay  # noqa: E402
import nghe_sua  # noqa: E402
import steer_inbox  # noqa: E402
import tien_trinh_nen as bg  # noqa: E402
import turn_context  # noqa: E402
import turn_origin  # noqa: E402
import main  # noqa: E402

failures = []
MAIN_TEXT = (SERVER / 'main.py').read_text(encoding='utf-8')
MAIN_AST = ast.parse(MAIN_TEXT)
LATER = 600  # seconds ahead for a re-run that must never fire during the test
INBOX = steer_inbox.INBOX
Stub = types.SimpleNamespace


def check(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


def async_def_in_main(name):
    for node in ast.walk(MAIN_AST):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name:
            return node
    raise LookupError(name)


def source_of(name):
    return ast.get_source_segment(MAIN_TEXT, async_def_in_main(name))


def lift(namespace, filename, *names):
    """Compile real async functions from main.py into `namespace`, whose fakes they then call."""
    tree = ast.Module(body=[async_def_in_main(name) for name in names], type_ignores=[])
    exec(compile(tree, filename, 'exec'), namespace)
    return namespace


def nothing(*_a, **_k):
    """Stand-in for any hook the code under test calls and ignores."""


async def nothing_async(*_a, **_k):
    """Awaitable twin of `nothing`."""


async def wait_until(done, rounds, pause):
    """Poll `done()` up to `rounds` times, sleeping `pause` seconds between misses."""
    for _ in range(rounds):
        if done():
            return
        await asyncio.sleep(pause)


def blocked_turn():
    """Stands in for a turn in progress: a task that only ends when Stop cancels it."""
    return asyncio.create_task(asyncio.Event().wait())


def settled(task):
    return asyncio.gather(task, return_exceptions=True)


async def _short_sleep(_seconds):
    await asyncio.sleep(0.01)


# The asyncio the follow-up opener sees: its 5 s poll sleep is cut to 10 ms, the rest is real.
QuickAsyncio = Stub(
    CancelledError=asyncio.CancelledError,
    current_task=asyncio.current_task,
    create_task=asyncio.create_task,
    to_thread=asyncio.to_thread,
    sleep=_short_sleep,
)


class WebChat:
    """A real ChatRuntime with one listening page, swapped in as main._CHAT_RUNTIME.

    While active it also replaces main.cancel_all so engine kills are only recorded.
    """

    def __init__(self):
        self.events = []
        self.kills = []
        self.rt = chat_runtime.ChatRuntime()
        self.rt.add_client('page', self._receive)

    async def _receive(self, event):
        self.events.append(event)

    def _kill(self, tag=None):
        self.kills.append(tag)
        return 1

    def __enter__(self):
        self._previous = (main._CHAT_RUNTIME, main.cancel_all)
        main._CHAT_RUNTIME, main.cancel_all = self.rt, self._kill
        return self

    def __exit__(self, *_exc):
        main._CHAT_RUNTIME, main.cancel_all = self._previous

    def of(self, kind):
        return [event for event in self.events if event.get('type') == kind]

    def busy(self, sid, suffix):
        """Register a never-ending turn for `sid` and return it."""
        task = blocked_turn()
        self.rt.register_job(sid, task, f'chat:{sid[:12]}:{suffix}')
        return task


def turn_namespace(rt, calls, gates):
    """main.py's real run_turn and _start_steer_turn, wired to a fake engine.

    When gates has an entry for n, the n-th engine call waits on that event.
    """

    async def engine(_sid, user_message, *_a, **_k):
        calls.append(user_message)
        gate = gates.get(len(calls))
        if gate is not None:
            await gate.wait()
        return 'done'

    async def to_page(frame):
        await rt.publish(frame)

    names = {
        'asyncio': asyncio,
        'sys': sys,
        'time': time,
        'uuid': uuid,
        'nghe_sua': nghe_sua,
        'localefmt': localefmt,
        'turn_context': turn_context,
        'luot_dang_chay': luot_dang_chay,
        'steer_inbox': steer_inbox,
        'WEB_CHAT_PREFIX': 'web:',
        '_CHAT_RUNTIME': rt,
        '_do_turn': engine,
        'send_raw': to_page,
        '_brain_root': lambda root: root,
        '_session_assistant': lambda *_a: '',
        '_engine_outcome_pop': lambda *_a: {},
        '_bao_luot_dai_xong': nothing_async,
        'cfgmod': Stub(read_settings=lambda: {'recall': {'enabled': False}}),
        'store': Stub(get_session=lambda _sid: None),
        'tien_trinh_nen': Stub(bo_tag=nothing),
        '_CONTEXT_RUNTIME': Stub(finish=nothing, note_error=nothing, start_turn=lambda *_a: None),
        'context_runtime': Stub(
            bind_trace=nothing, reset_trace=nothing, event_fields=lambda *_a: {}
        ),
    }
    for hook in (
        '_resonance_turn_agent',
        '_resonance_after_turn',
        '_record_quality_shadow',
        '_engine_outcome_reset',
        '_engine_outcome_exception',
        '_engine_outcome_turn',
    ):
        names[hook] = nothing
    return lift(names, 'main-turn', 'run_turn', '_start_steer_turn')


def gated_turns(rt):
    """Turn functions whose first engine call blocks on the returned event."""
    calls = []
    hold_first = asyncio.Event()
    return turn_namespace(rt, calls, {1: hold_first}), calls, hold_first


async def open_turn(ns, rt, sid, text):
    tag = f'chat:{sid[:12]}:{uuid.uuid4().hex[:8]}'
    coro = ns['run_turn'](sid, text, 'brain', tag, None, user_mid=1, user_text=text)
    task = asyncio.create_task(coro)
    rt.register_job(sid, task, tag)
    await asyncio.sleep(0.05)  # long enough for the turn to open its inbox and sit in the engine
    return task


async def drain(rt, sid):
    """Outwait the steer waiter's 0.5 s poll, then every turn it went on to start."""
    await asyncio.sleep(0.8)
    while job := rt.get_job(sid):
        await job.task
        await asyncio.sleep(0.05)


def lone_steer(ns, rt, sid, client_id):
    """A message beyond the pending cap queues alone: it has no steer id, only a client id."""
    starter = ns['_start_steer_turn']
    coro = starter(sid, ['one more'], 'brain', [], after=rt.get_job(sid), client_ids=[client_id])
    return asyncio.create_task(coro)


# Part 1: Stop mid-turn; typed messages are dropped and the page is told.
async def stop_drops_typed():
    with WebChat() as chat:
        ns, calls, first_gate = gated_turns(chat.rt)
        sid = 'sid-stop-typed'
        turn = await open_turn(ns, chat.rt, sid, 'make the video')
        first = INBOX.put(sid, 'also add subtitles')
        second = INBOX.put(sid, 'and send it to Lan')
        extra = lone_steer(ns, chat.rt, sid, 'bs11-x')
        reply = await main.stop({'session_id': sid})
        await turn
        await drain(chat.rt, sid)
        await extra
        dropped = chat.of('steer_dropped')
        saw_system = any(event.get('type') == 'system' for event in chat.events)
        check(
            'Stop: the stopped turn reports it was stopped and ends',
            saw_system and chat.of('turn_done') and reply['cancelled'] == 1,
            chat.events,
        )
        no_new_turn = calls == ['make the video'] and not chat.of('steer_turn')
        check('Stop: messages typed meanwhile start no turn of their own', no_new_turn, calls)
        wanted_ids = [first['id'], second['id']]
        by_steer = any(e.get('ids') == wanted_ids and e.get('session_id') == sid for e in dropped)
        by_client = any(e.get('client_ids') == ['bs11-x'] for e in dropped)
        check(
            'Stop: the page is told which messages will not run (steer ids and the client id)',
            by_steer and by_client,
            dropped,
        )
        one_kill = len(chat.kills) == 1 and str(chat.kills[0]).startswith(f'chat:{sid[:12]}:')
        check('Stop: the engine of the stopped turn is killed by its tag', one_kill, chat.kills)
        # Voice barge-in and dictation mid-turn are stopCurrent() plus a new message, so nothing
        # may still hold the chat (a self-started turn would refuse it as "still answering").
        check('Stop: the chat is free for what the person says next', chat.rt.get_job(sid) is None)


# Part 2: a turn that ends normally still runs the typed messages.
async def finish_runs_typed():
    with WebChat() as chat:
        ns, calls, first_gate = gated_turns(chat.rt)
        sid = 'sid-finish-typed'
        turn = await open_turn(ns, chat.rt, sid, 'make the video')
        queued = INBOX.put(sid, 'also add subtitles')
        extra = lone_steer(ns, chat.rt, sid, 'bs11-y')
        first_gate.set()
        await turn
        await drain(chat.rt, sid)
        await extra
        await drain(chat.rt, sid)
        # Two waiters run once each (leftovers of the turn, and the lone one) in either order.
        later_calls = calls[1:]

        def runs_of(fragment):
            return sum(fragment in call for call in later_calls)

        check(
            'finish: the typed messages run as turns of their own',
            len(calls) == 3 and runs_of('also add subtitles') == 1 and runs_of('one more') == 1,
            calls,
        )
        announced = any(e.get('ids') == [queued['id']] for e in chat.of('steer_turn'))
        check(
            'finish: the page hears it is being worked on, nothing is dropped',
            announced and not chat.of('steer_dropped'),
            chat.events,
        )


asyncio.run(stop_drops_typed())
asyncio.run(finish_runs_typed())


# Part 3: follow-ups of the stopped turn go, those of an earlier turn stay.
def put_job(job_id, chat_id, started, then, **changes):
    record = dict(
        id=job_id,
        pgid=990000 + len(bg._VIEC),
        chat_id=chat_id,
        trang_thai='run',
        noi_tiep=True,
        sau_khi_xong=then,
        bat_dau=started,
        mo_ta=job_id,
    )
    record.update(changes)
    bg._VIEC[job_id] = record


async def stop_followups():
    with bg._KHOA:
        bg._LOI_DAN.clear()
        bg._VIEC.clear()
    sid = 'sid-followups'
    mine, theirs = f'web:{sid}', 'web:sid-other'
    with WebChat() as chat:
        put_job('j-earlier', mine, time.time() - 120, 'add audio and send')
        turn = chat.busy(sid, 't2')
        just_after = chat.rt.get_job(sid).started + 0.01
        put_job('j-this', mine, just_after, 'upload it')
        put_job('j-other', theirs, just_after, 'keep mine')
        put_job('j-done', mine, just_after, 'already done', trang_thai='xong')
        bg.dat_loi_dan(mine, 'then send the summary')
        bg.dat_loi_dan(theirs, 'other chat')
        await main.stop({'session_id': sid})
        await settled(turn)
    with bg._KHOA:
        bg._VIEC.clear()
    bg._nap()  # reload from disk: a dropped follow-up must be gone there as well
    jobs = bg._VIEC
    check(
        "Stop: the chat's pending naota_job op=then instruction is gone",
        bg._lay_loi_dan(mine) == '',
    )
    check("Stop: another chat's pending instruction stays", bg._lay_loi_dan(theirs) == 'other chat')
    current = jobs['j-this']
    check(
        'Stop: a job started during the stopped turn keeps running but drops its follow-up',
        current['trang_thai'] == 'run'
        and not current['noi_tiep']
        and current['sau_khi_xong'] == '',
    )
    older = jobs['j-earlier']
    check(
        'Stop: a job started in an earlier turn keeps its follow-up',
        older['noi_tiep'] and older['sau_khi_xong'] == 'add audio and send',
    )
    untouched = (jobs['j-other']['sau_khi_xong'], jobs['j-done']['sau_khi_xong'])
    check(
        "Stop: another chat's job and a finished job are untouched",
        untouched == ('keep mine', 'already done'),
    )
    # /stop while idle: only the pending instruction can go, since no job is inside a turn.
    idle = 'web:sid-idle'
    bg.dat_loi_dan(idle, 'x')
    put_job('j-idle', idle, time.time(), 'keep')
    count = bg.drop_stopped_followups(idle, since=None)
    check(
        'Stop with no running turn: the pending instruction only',
        count == 1 and bg._VIEC['j-idle']['sau_khi_xong'] == 'keep',
    )
    check('empty chat id is a no-op', bg.drop_stopped_followups('', since=0) == 0)


asyncio.run(stop_followups())


def followup_namespace(rt, run_turn, **more):
    """Globals for lifting the self-opened turn starters out of main.py."""
    base = {
        'asyncio': QuickAsyncio,
        'uuid': uuid,
        '_CHAT_RUNTIME': rt,
        '_DO_SAU_NOI_TIEP': {},
        'run_turn': run_turn,
        '_CONTEXT_RUNTIME': Stub(start_turn=lambda *_a: None),
        'push_to_chat': nothing_async,
    }
    base.update(more)
    return base


# Part 4: a GitHub fix round and an older job's waiting follow-up survive Stop.
async def waiters_untouched():
    sid = 'sid-github-round'
    with WebChat() as chat:
        started = []

        async def recording_run_turn(_session, message, *_a, **_k):
            started.append(message)

        ns = lift(
            followup_namespace(chat.rt, recording_run_turn, store=Stub(append_message=nothing)),
            'main-followup',
            '_start_followup_turn',
        )

        def opener(text, delay, session=sid):
            return ns['_start_followup_turn'](session, text, 'brain', delay)

        previous = main._NOI_TIEP_WEB.get(sid)
        main._NOI_TIEP_WEB[sid] = opener
        try:
            turn = chat.busy(sid, 't3')
            github_ok = await main._github_start_turn(sid, 'GitHub fix round: CI failed')
            pending = asyncio.create_task(
                opener('Background job done: render. Continue: add audio', 1)
            )
            await asyncio.sleep(0.05)
            await main.stop({'session_id': sid})
            await settled(turn)
            await wait_until(lambda: len(started) == 2, 200, 0.02)
            await pending
            check(
                'GitHub fix round: still opens its turn after the stopped one',
                github_ok and 'GitHub fix round: CI failed' in started,
                started,
            )
            check(
                'GitHub fix round: the chat keeps its follow-up opener',
                main._NOI_TIEP_WEB.get(sid) is opener,
            )
            check(
                "an earlier job's follow-up waiting for the chat still runs",
                any('add audio' in text for text in started),
                started,
            )
        finally:
            main._NOI_TIEP_WEB.pop(sid, None)
            if previous is not None:
                main._NOI_TIEP_WEB[sid] = previous


asyncio.run(waiters_untouched())


# Part 5: the chat's quota re-run is cancelled with the event the page already understands.
async def quota_rerun_cancelled():
    sid, bystander = 'sid-quota', 'sid-quota-other'
    registry = limit_resume.REGISTRY
    with WebChat() as chat:
        fired = []

        async def rerun(attempt):
            fired.append(attempt)

        for session in (sid, bystander):
            registry.schedule(session, time.time() + LATER, rerun, auto_default=True)
        turn = chat.busy(sid, 't4')
        for _ in range(2):  # the page stops over the socket AND over HTTP
            await main.stop({'session_id': sid})
        await settled(turn)
        resumes = chat.of('resume')
        check("Stop: the chat's quota re-run is cancelled", registry.get(sid) is None and not fired)
        expected = [dict(type='resume', session_id=sid, state='cancelled', reason='stopped')]
        check('Stop: the page gets resume/cancelled once, with why', resumes == expected, resumes)
        check("Stop: another chat's re-run stays", registry.get(bystander) is not None)
        registry.cancel(bystander)


asyncio.run(quota_rerun_cancelled())


# Part 6: Telegram and Zalo /stop work as they always did.
class ChannelBot(bot_gateway.HangLuot):
    """Enough of a bot for HangLuot's queue and /stop handling; turns never finish."""

    def __init__(self):
        self.__dict__.update(
            precheck_fn=None, giau_trang_thai=False, _current={}, _cho={}, _stop=False
        )
        self.sent = []
        self.commands = []
        self.command_fn = self._command

    async def _command(self, cmd, _arg, chat, _meta):
        self.commands.append((cmd, chat))
        return {'reply': 'stopped'}

    async def _send(self, _client, _chat, text, markup=None):
        self.sent.append(text)

    async def _handle_turn(self, _client, _chat, _text, meta=None):
        await asyncio.Event().wait()


async def channel_stop():
    bot = ChannelBot()
    bot._chay_luot(None, '42', 'first')
    await asyncio.sleep(0.02)
    INBOX.put(bot._steer_sid('42'), 'typed meanwhile')
    bot._xep_hang('42', 'queued')
    turn = bot._current['42']
    await bot._dispatch(None, '42', '/stop')
    await settled(turn)
    await asyncio.sleep(0.02)
    cleared = (
        turn.cancelled()
        and '42' not in bot._cho
        and not bot._current.get('42')
        and INBOX.drop(bot._steer_sid('42')) == []
    )
    check(
        'channel /stop: the turn is cancelled, its queue and typed messages dropped, nothing runs after',
        cleared and bot.commands == [('stop', '42')],
    )

    kills = []

    def note_kill(tag=None):
        kills.append(tag)
        return 1

    web_sid = 'sid-web-untouched'
    limit_resume.REGISTRY.schedule(web_sid, time.time() + LATER, nothing_async, auto_default=True)
    bg.dat_loi_dan(f'web:{web_sid}', 'web follow-up')
    real_cancel_all, main.cancel_all = main.cancel_all, note_kill
    try:
        tg_reply = await main._tg_command('stop', '', chat='12345')
        zalo_reply = await main._zalo_command('stop', '', chat='z1')
    finally:
        main.cancel_all = real_cancel_all
    check(
        "Telegram and Zalo /stop kill only their own chat's engine, as before",
        kills == ['telegram:12345', 'telegram:zalo:z1']
        and tg_reply.get('reply')
        and zalo_reply.get('reply'),
        (kills, tg_reply, zalo_reply),
    )
    web_left_alone = limit_resume.REGISTRY.get(web_sid) is not None
    check(
        'Telegram and Zalo /stop leave web chats alone',
        web_left_alone and bg._lay_loi_dan(f'web:{web_sid}') == 'web follow-up',
    )
    limit_resume.REGISTRY.cancel(web_sid)


asyncio.run(channel_stop())


# Part 7: who opened a turn, for self-learning (learn.py ignores turns Naota opened itself).
async def who_opened():
    with WebChat() as chat:
        marks = {}

        async def marking_run_turn(session, _message, *_a, **_k):
            marks[session] = turn_origin.SELF_STARTED_TURN.get()

        ns = lift(
            followup_namespace(
                chat.rt,
                marking_run_turn,
                sys=sys,
                send_raw=nothing_async,
                steer_inbox=steer_inbox,
                store=Stub(append_message=nothing, pop_last_message=nothing),
            ),
            'main-who-opened',
            '_start_followup_turn',
            '_start_resumed_turn',
            '_start_steer_turn',
        )
        await ns['_start_followup_turn']('sid-follow', 'Background job done', 'brain', 1)
        await ns['_start_resumed_turn']('sid-rerun', 'the original message', 'brain', 1, None)
        # A message typed during a self-opened turn: the steer turn is born inside that context.
        mark = turn_origin.SELF_STARTED_TURN.set(True)
        try:
            await ns['_start_steer_turn']('sid-steer', ['ghi nhớ giúp: X'], 'brain', [])
        finally:
            turn_origin.SELF_STARTED_TURN.reset(mark)
        await wait_until(lambda: len(marks) == 3, 100, 0.01)
        for label, session, expected in (
            ('a follow-up after background work is a turn Naota opened', 'sid-follow', True),
            ('a quota or restart re-run is a turn Naota opened', 'sid-rerun', True),
            ('messages typed during such a turn are the owner writing', 'sid-steer', False),
        ):
            check(label, marks.get(session) is expected, marks)
        check(
            'the mark does not leak to the code that opened the turn',
            turn_origin.SELF_STARTED_TURN.get() is False,
        )


asyncio.run(who_opened())


# Wiring and hygiene of the production code.
def is_stop_branch(node):
    """Matches `if action == 'stop':` in the socket handler."""
    if not (isinstance(node, ast.If) and isinstance(node.test, ast.Compare)):
        return False
    if getattr(node.test.left, 'id', None) != 'action':
        return False
    return any(isinstance(c, ast.Constant) and c.value == 'stop' for c in node.test.comparators)


branch = next(filter(is_stop_branch, ast.walk(MAIN_AST)))
branch_text = ast.get_source_segment(MAIN_TEXT, branch) or ''
check(
    "the socket's stop action goes through the same Stop as POST /stop",
    'await _stop_web_chat(chat_sid)' in branch_text
    and 'job_tag = await _stop_web_chat(session_id)' in MAIN_TEXT,
)
stop_text = source_of('_stop_web_chat') or ''
check(
    'Stop leaves _NOI_TIEP_WEB (GitHub fix rounds, follow-up openers) alone',
    '_NOI_TIEP_WEB' not in stop_text,
)
runtime_fields = set(vars(chat_runtime.ChatRuntime()))
check(
    'no per-session bookkeeping added to the chat runtime', runtime_fields == {'_clients', '_jobs'}
)
fresh_code = source_of('_start_steer_turn') + stop_text
check(
    'no test-only guards in the new production code',
    all(marker not in fresh_code for marker in ('hasattr(', 'globals()')),
)
for module_file in ('main.py', 'chat_runtime.py', 'tien_trinh_nen.py'):
    body = (SERVER / module_file).read_text(encoding='utf-8')
    check(f'no long dashes in {module_file}', '\u2013' not in body and '\u2014' not in body)

verdict = 'FAIL' if failures else 'PASS'
print(f'\n{verdict} ({len(failures)} failed)')
raise SystemExit(1 if failures else 0)
