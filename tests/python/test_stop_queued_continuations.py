"""Stop in a web chat drops what the stopped turn would have started by itself, and nothing else.

Before: messages typed while an answer was running started a fresh turn right after the owner
pressed Stop, a naota_job op=then instruction from the stopped turn stayed pending for up to an
hour and then latched onto a later turn's job, and a scheduled quota re-run of the chat still
fired. The first fix cleared far too much (every job's follow-up, GitHub fix rounds, earlier
jobs' follow-ups waiting for the chat), so this one is narrow:

- the stopped turn's queued typed messages do not run and the page is told (`steer_dropped`);
  a normal finish still runs them, and a message queued without a steer id is named by its
  client id;
- the chat's pending instruction goes, as does the follow-up of a running job started during
  that turn; a job from an earlier turn, another chat, a GitHub fix round and an earlier
  follow-up waiting for the chat are untouched;
- the chat's quota re-run is cancelled with the same `resume`/`cancelled` event a new message
  sends;
- Telegram and Zalo /stop behave as before.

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
import tien_trinh_nen  # noqa: E402
import turn_context  # noqa: E402
import turn_origin  # noqa: E402
import main  # noqa: E402

_FAILS = []
MAIN_SOURCE = (SERVER / 'main.py').read_text(encoding='utf-8')
MAIN_TREE = ast.parse(MAIN_SOURCE)
FAR_FUTURE = 600


def check(name, cond, detail=''):
    print(('ok   ' if cond else 'FAIL ') + name + (f'  [{detail}]' if detail and not cond else ''))
    if not cond:
        _FAILS.append(name)


def main_async_def(name):
    return next(
        node
        for node in ast.walk(MAIN_TREE)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name
    )


def load_main_functions(namespace, label, *names):
    """Compile the named async functions out of main.py into `namespace`, with fakes around them."""
    module = ast.Module(body=[main_async_def(name) for name in names], type_ignores=[])
    exec(compile(module, label, 'exec'), namespace)
    return namespace


def ignore(*_args, **_kwargs):
    return None


async def ignore_async(*_args, **_kwargs):
    return None


def held_task():
    """A task that stays pending until Stop cancels it: stands in for a turn in progress."""
    return asyncio.create_task(asyncio.Event().wait())


def wait_for_cancelled(task):
    return asyncio.gather(task, return_exceptions=True)


class _FastAsyncio:
    """asyncio for the follow-up opener, whose poll otherwise sleeps 5 s a round."""

    CancelledError = asyncio.CancelledError
    current_task = staticmethod(asyncio.current_task)
    create_task = staticmethod(asyncio.create_task)
    to_thread = staticmethod(asyncio.to_thread)

    @staticmethod
    async def sleep(_delay):
        await asyncio.sleep(0.01)


class _Runtime:
    """A real ChatRuntime with one page attached, installed as main._CHAT_RUNTIME for Stop."""

    def __init__(self):
        self.rt = chat_runtime.ChatRuntime()
        self.events = []

        async def page(event):
            self.events.append(event)

        self.rt.add_client('page', page)

    def __enter__(self):
        self._saved = main._CHAT_RUNTIME, main.cancel_all
        self.killed = []
        main._CHAT_RUNTIME = self.rt

        def record_kill(tag=None):
            self.killed.append(tag)
            return 1

        main.cancel_all = record_kill
        return self

    def __exit__(self, *_exc):
        main._CHAT_RUNTIME, main.cancel_all = self._saved

    def of(self, kind):
        return [event for event in self.events if event.get('type') == kind]

    def hold(self, sid, suffix):
        """Register a pending turn for `sid` and return its task."""
        task = held_task()
        self.rt.register_job(sid, task, f'chat:{sid[:12]}:{suffix}')
        return task


def _turn_namespace(rt, engine_calls, gates):
    """main.py's real run_turn and _start_steer_turn over a fake engine.

    gates[n], when present, holds the n-th engine call until it is set.
    """

    async def fake_do_turn(conv_sid, user_message, *_args, **_kwargs):
        engine_calls.append(user_message)
        gate = gates.get(len(engine_calls))
        if gate is not None:
            await gate.wait()
        return 'done'

    async def publish(frame):
        await rt.publish(frame)

    namespace = dict(
        asyncio=asyncio,
        sys=sys,
        time=time,
        uuid=uuid,
        nghe_sua=nghe_sua,
        localefmt=localefmt,
        turn_context=turn_context,
        luot_dang_chay=luot_dang_chay,
        steer_inbox=steer_inbox,
        WEB_CHAT_PREFIX='web:',
        _brain_root=lambda brain: brain,
        cfgmod=types.SimpleNamespace(read_settings=lambda: {'recall': {'enabled': False}}),
        store=types.SimpleNamespace(get_session=lambda _sid: None),
        send_raw=publish,
        _do_turn=fake_do_turn,
        _bao_luot_dai_xong=ignore_async,
        _resonance_turn_agent=ignore,
        _session_assistant=lambda *_args: '',
        _resonance_after_turn=ignore,
        _record_quality_shadow=ignore,
        _CHAT_RUNTIME=rt,
        tien_trinh_nen=types.SimpleNamespace(bo_tag=ignore),
        _CONTEXT_RUNTIME=types.SimpleNamespace(
            finish=ignore, note_error=ignore, start_turn=lambda *_args: None
        ),
        context_runtime=types.SimpleNamespace(
            bind_trace=ignore, reset_trace=ignore, event_fields=lambda *_args: {}
        ),
        _engine_outcome_reset=ignore,
        _engine_outcome_exception=ignore,
        _engine_outcome_turn=ignore,
        _engine_outcome_pop=lambda *_args: {},
    )
    return load_main_functions(namespace, 'main-turn', 'run_turn', '_start_steer_turn')


async def _start_turn(namespace, rt, sid, text):
    tag = f'chat:{sid[:12]}:{uuid.uuid4().hex[:8]}'
    task = asyncio.create_task(
        namespace['run_turn'](sid, text, 'brain', tag, None, user_mid=1, user_text=text)
    )
    rt.register_job(sid, task, tag)
    await asyncio.sleep(0.05)  # the turn has opened its inbox and is waiting in the engine
    return task


async def _settle(rt, sid):
    """Wait past the steer waiter's 0.5 s poll, then until every turn it started is over."""
    await asyncio.sleep(0.8)
    while rt.get_job(sid):
        await rt.get_job(sid).task
        await asyncio.sleep(0.05)


def queue_extra_steer(namespace, rt, sid, client_id):
    """A message past the pending cap waits on its own: no steer id, named by its client id."""
    return asyncio.create_task(
        namespace['_start_steer_turn'](
            sid, ['one more'], 'brain', [], after=rt.get_job(sid), client_ids=[client_id]
        )
    )


# ---- 1. Stop during a turn: typed messages do not run and the page is told ----
async def _stop_drops_typed_messages():
    with _Runtime() as runtime:
        engine_calls, gates = [], {1: asyncio.Event()}
        namespace = _turn_namespace(runtime.rt, engine_calls, gates)
        sid = 'sid-stop-typed'
        turn = await _start_turn(namespace, runtime.rt, sid, 'make the video')
        subtitles = steer_inbox.INBOX.put(sid, 'also add subtitles')
        send_to_lan = steer_inbox.INBOX.put(sid, 'and send it to Lan')
        overflow = queue_extra_steer(namespace, runtime.rt, sid, 'bs11-x')
        stopped = await main.stop({'session_id': sid})
        await turn
        await _settle(runtime.rt, sid)
        await overflow
        dropped = runtime.of('steer_dropped')
        check(
            'Stop: the stopped turn reports it was stopped and ends',
            any(event.get('type') == 'system' for event in runtime.events)
            and runtime.of('turn_done')
            and stopped['cancelled'] == 1,
            runtime.events,
        )
        check(
            'Stop: messages typed meanwhile start no turn of their own',
            engine_calls == ['make the video'] and not runtime.of('steer_turn'),
            engine_calls,
        )
        check(
            'Stop: the page is told which messages will not run (steer ids and the client id)',
            any(
                event.get('ids') == [subtitles['id'], send_to_lan['id']]
                and event.get('session_id') == sid
                for event in dropped
            )
            and any(event.get('client_ids') == ['bs11-x'] for event in dropped),
            dropped,
        )
        check(
            'Stop: the engine of the stopped turn is killed by its tag',
            len(runtime.killed) == 1 and str(runtime.killed[0]).startswith(f'chat:{sid[:12]}:'),
            runtime.killed,
        )
        # A voice barge-in or a dictated message mid-turn is stopCurrent() followed by a new
        # message, so the chat must be free (no self-started turn refusing it as "still answering").
        check(
            'Stop: the chat is free for what the person says next', runtime.rt.get_job(sid) is None
        )


# ---- 2. A normal finish still runs the typed messages ----
async def _finish_runs_typed_messages():
    with _Runtime() as runtime:
        engine_calls, gates = [], {1: asyncio.Event()}
        namespace = _turn_namespace(runtime.rt, engine_calls, gates)
        sid = 'sid-finish-typed'
        turn = await _start_turn(namespace, runtime.rt, sid, 'make the video')
        subtitles = steer_inbox.INBOX.put(sid, 'also add subtitles')
        overflow = queue_extra_steer(namespace, runtime.rt, sid, 'bs11-y')
        gates[1].set()
        await turn
        await _settle(runtime.rt, sid)
        await overflow
        await _settle(runtime.rt, sid)
        # Two waiters (the turn's leftovers and the one queued alone) each run once, in no
        # guaranteed order.
        follow_on = engine_calls[1:]
        check(
            'finish: the typed messages run as turns of their own',
            len(engine_calls) == 3
            and sum('also add subtitles' in call for call in follow_on) == 1
            and sum('one more' in call for call in follow_on) == 1,
            engine_calls,
        )
        check(
            'finish: the page hears it is being worked on, nothing is dropped',
            any(event.get('ids') == [subtitles['id']] for event in runtime.of('steer_turn'))
            and not runtime.of('steer_dropped'),
            runtime.events,
        )


asyncio.run(_stop_drops_typed_messages())
asyncio.run(_finish_runs_typed_messages())


# ---- 3. Follow-ups: the stopped turn's go, an earlier turn's stay ----
def _job(job_id, chat, started, then):
    return {
        'id': job_id,
        'pgid': 990000 + len(tien_trinh_nen._VIEC),
        'chat_id': chat,
        'trang_thai': 'run',
        'noi_tiep': True,
        'sau_khi_xong': then,
        'bat_dau': started,
        'mo_ta': job_id,
    }


def add_job(job_id, chat, started, then, **overrides):
    job = _job(job_id, chat, started, then)
    job.update(overrides)
    tien_trinh_nen._VIEC[job_id] = job


async def _stop_followups():
    with tien_trinh_nen._KHOA:
        tien_trinh_nen._LOI_DAN.clear()
        tien_trinh_nen._VIEC.clear()
    sid = 'sid-followups'
    web_chat = f'web:{sid}'
    with _Runtime() as runtime:
        add_job('j-earlier', web_chat, time.time() - 120, 'add audio and send')
        turn = runtime.hold(sid, 't2')
        turn_started = runtime.rt.get_job(sid).started
        add_job('j-this', web_chat, turn_started + 0.01, 'upload it')
        add_job('j-other', 'web:sid-other', turn_started + 0.01, 'keep mine')
        add_job('j-done', web_chat, turn_started + 0.01, 'already done', trang_thai='xong')
        tien_trinh_nen.dat_loi_dan(web_chat, 'then send the summary')
        tien_trinh_nen.dat_loi_dan('web:sid-other', 'other chat')
        await main.stop({'session_id': sid})
        await wait_for_cancelled(turn)
    with tien_trinh_nen._KHOA:
        tien_trinh_nen._VIEC.clear()
    tien_trinh_nen._nap()  # what was dropped must be dropped on disk too
    jobs = tien_trinh_nen._VIEC
    check(
        "Stop: the chat's pending naota_job op=then instruction is gone",
        tien_trinh_nen._lay_loi_dan(web_chat) == '',
    )
    check(
        "Stop: another chat's pending instruction stays",
        tien_trinh_nen._lay_loi_dan('web:sid-other') == 'other chat',
    )
    this_turn = jobs['j-this']
    check(
        'Stop: a job started during the stopped turn keeps running but drops its follow-up',
        this_turn['trang_thai'] == 'run'
        and not this_turn['noi_tiep']
        and this_turn['sau_khi_xong'] == '',
    )
    check(
        'Stop: a job started in an earlier turn keeps its follow-up',
        jobs['j-earlier']['noi_tiep'] and jobs['j-earlier']['sau_khi_xong'] == 'add audio and send',
    )
    check(
        "Stop: another chat's job and a finished job are untouched",
        jobs['j-other']['sau_khi_xong'] == 'keep mine'
        and jobs['j-done']['sau_khi_xong'] == 'already done',
    )
    # /stop with no turn running: only the pending instruction can go, no job qualifies.
    tien_trinh_nen.dat_loi_dan('web:sid-idle', 'x')
    add_job('j-idle', 'web:sid-idle', time.time(), 'keep')
    removed = tien_trinh_nen.drop_stopped_followups('web:sid-idle', since=None)
    check(
        'Stop with no running turn: the pending instruction only',
        removed == 1 and tien_trinh_nen._VIEC['j-idle']['sau_khi_xong'] == 'keep',
    )
    check('empty chat id is a no-op', tien_trinh_nen.drop_stopped_followups('', since=0) == 0)


asyncio.run(_stop_followups())


# ---- 4. A GitHub fix round and an earlier job's waiting follow-up are untouched ----
async def _waiters_untouched():
    sid = 'sid-github-round'
    with _Runtime() as runtime:
        opened = []

        async def fake_run_turn(session, message, *_args, **_kwargs):
            opened.append(message)

        namespace = load_main_functions(
            dict(
                asyncio=_FastAsyncio,
                uuid=uuid,
                _CHAT_RUNTIME=runtime.rt,
                _DO_SAU_NOI_TIEP={},
                run_turn=fake_run_turn,
                _CONTEXT_RUNTIME=types.SimpleNamespace(start_turn=lambda *_args: None),
                push_to_chat=ignore_async,
                store=types.SimpleNamespace(append_message=lambda *_args: None),
            ),
            'main-followup',
            '_start_followup_turn',
        )

        def opener(text, delay, session=sid):
            return namespace['_start_followup_turn'](session, text, 'brain', delay)

        saved_opener = main._NOI_TIEP_WEB.get(sid)
        main._NOI_TIEP_WEB[sid] = opener
        try:
            turn = runtime.hold(sid, 't3')
            github_opened = await main._github_start_turn(sid, 'GitHub fix round: CI failed')
            earlier = asyncio.create_task(
                opener('Background job done: render. Continue: add audio', 1)
            )
            await asyncio.sleep(0.05)
            await main.stop({'session_id': sid})
            await wait_for_cancelled(turn)
            for _ in range(200):
                if len(opened) == 2:
                    break
                await asyncio.sleep(0.02)
            await earlier
            check(
                'GitHub fix round: still opens its turn after the stopped one',
                github_opened and 'GitHub fix round: CI failed' in opened,
                opened,
            )
            check(
                'GitHub fix round: the chat keeps its follow-up opener',
                main._NOI_TIEP_WEB.get(sid) is opener,
            )
            check(
                "an earlier job's follow-up waiting for the chat still runs",
                any('add audio' in message for message in opened),
                opened,
            )
        finally:
            if saved_opener is None:
                main._NOI_TIEP_WEB.pop(sid, None)
            else:
                main._NOI_TIEP_WEB[sid] = saved_opener


asyncio.run(_waiters_untouched())


# ---- 5. The chat's quota re-run is cancelled with the event the page already knows ----
async def _quota_resume():
    sid = 'sid-quota'
    with _Runtime() as runtime:
        reruns = []

        async def rerun(attempt):
            reruns.append(attempt)

        for session in (sid, 'sid-quota-other'):
            limit_resume.REGISTRY.schedule(
                session, time.time() + FAR_FUTURE, rerun, auto_default=True
            )
        turn = runtime.hold(sid, 't4')
        await main.stop({'session_id': sid})
        await main.stop({'session_id': sid})  # the page stops over the socket AND over HTTP
        await wait_for_cancelled(turn)
        resume_events = runtime.of('resume')
        check(
            "Stop: the chat's quota re-run is cancelled",
            limit_resume.REGISTRY.get(sid) is None and not reruns,
        )
        check(
            'Stop: the page gets resume/cancelled once, with why',
            resume_events
            == [{'type': 'resume', 'session_id': sid, 'state': 'cancelled', 'reason': 'stopped'}],
            resume_events,
        )
        check(
            "Stop: another chat's re-run stays",
            limit_resume.REGISTRY.get('sid-quota-other') is not None,
        )
        limit_resume.REGISTRY.cancel('sid-quota-other')


asyncio.run(_quota_resume())


# ---- 6. Telegram and Zalo /stop behave as before ----
class _Bot(bot_gateway.HangLuot):
    def __init__(self):
        self.precheck_fn = None
        self.giau_trang_thai = False
        self._current = {}
        self._cho = {}
        self._stop = False
        self.sent = []
        self.commands = []

        async def on_command(cmd, arg, chat, meta):
            self.commands.append((cmd, chat))
            return {'reply': 'stopped'}

        self.command_fn = on_command

    async def _send(self, client, chat, text, markup=None):
        self.sent.append(text)

    async def _handle_turn(self, client, chat, text, meta=None):
        await asyncio.Event().wait()


async def _channels():
    bot = _Bot()
    bot._chay_luot(None, '42', 'first')
    await asyncio.sleep(0.02)
    steer_inbox.INBOX.put(bot._steer_sid('42'), 'typed meanwhile')
    bot._xep_hang('42', 'queued')
    turn = bot._current['42']
    await bot._dispatch(None, '42', '/stop')
    await wait_for_cancelled(turn)
    await asyncio.sleep(0.02)
    check(
        'channel /stop: the turn is cancelled, its queue and typed messages dropped, nothing runs after',
        turn.cancelled()
        and '42' not in bot._cho
        and not bot._current.get('42')
        and steer_inbox.INBOX.drop(bot._steer_sid('42')) == []
        and bot.commands == [('stop', '42')],
    )
    killed = []

    def record_kill(tag=None):
        killed.append(tag)
        return 1

    saved_cancel_all = main.cancel_all
    main.cancel_all = record_kill
    limit_resume.REGISTRY.schedule(
        'sid-web-untouched', time.time() + FAR_FUTURE, ignore_async, auto_default=True
    )
    tien_trinh_nen.dat_loi_dan('web:sid-web-untouched', 'web follow-up')
    try:
        telegram = await main._tg_command('stop', '', chat='12345')
        zalo = await main._zalo_command('stop', '', chat='z1')
    finally:
        main.cancel_all = saved_cancel_all
    check(
        "Telegram and Zalo /stop kill only their own chat's engine, as before",
        killed == ['telegram:12345', 'telegram:zalo:z1']
        and telegram.get('reply')
        and zalo.get('reply'),
        (killed, telegram, zalo),
    )
    check(
        'Telegram and Zalo /stop leave web chats alone',
        limit_resume.REGISTRY.get('sid-web-untouched') is not None
        and tien_trinh_nen._lay_loi_dan('web:sid-web-untouched') == 'web follow-up',
    )
    limit_resume.REGISTRY.cancel('sid-web-untouched')


asyncio.run(_channels())


# ---- 7. Who opened the turn, for self-learning (learn.py starts no batch from a self-opened turn) ----
async def _who_opened():
    with _Runtime() as runtime:
        self_started = {}

        async def fake_run_turn(session, message, *_args, **_kwargs):
            self_started[session] = turn_origin.SELF_STARTED_TURN.get()

        namespace = load_main_functions(
            dict(
                asyncio=_FastAsyncio,
                sys=sys,
                uuid=uuid,
                _CHAT_RUNTIME=runtime.rt,
                _DO_SAU_NOI_TIEP={},
                run_turn=fake_run_turn,
                _CONTEXT_RUNTIME=types.SimpleNamespace(start_turn=lambda *_args: None),
                push_to_chat=ignore_async,
                send_raw=ignore_async,
                steer_inbox=steer_inbox,
                store=types.SimpleNamespace(
                    append_message=lambda *_args: None, pop_last_message=lambda *_args: None
                ),
            ),
            'main-who-opened',
            '_start_followup_turn',
            '_start_resumed_turn',
            '_start_steer_turn',
        )
        await namespace['_start_followup_turn']('sid-follow', 'Background job done', 'brain', 1)
        await namespace['_start_resumed_turn'](
            'sid-rerun', 'the original message', 'brain', 1, None
        )
        # Typed while a self-opened turn runs: the steer turn is created inside that turn's context.
        token = turn_origin.SELF_STARTED_TURN.set(True)
        try:
            await namespace['_start_steer_turn']('sid-steer', ['ghi nhớ giúp: X'], 'brain', [])
        finally:
            turn_origin.SELF_STARTED_TURN.reset(token)
        for _ in range(100):
            if len(self_started) == 3:
                break
            await asyncio.sleep(0.01)
        check(
            'a follow-up after background work is a turn Naota opened',
            self_started.get('sid-follow') is True,
            self_started,
        )
        check(
            'a quota or restart re-run is a turn Naota opened',
            self_started.get('sid-rerun') is True,
            self_started,
        )
        check(
            'messages typed during such a turn are the owner writing',
            self_started.get('sid-steer') is False,
            self_started,
        )
        check(
            'the mark does not leak to the code that opened the turn',
            turn_origin.SELF_STARTED_TURN.get() is False,
        )


asyncio.run(_who_opened())


# ---- Wiring and hygiene ----
def is_stop_action_branch(node):
    """`if action == 'stop':` in the socket handler."""
    return (
        isinstance(node, ast.If)
        and isinstance(node.test, ast.Compare)
        and getattr(node.test.left, 'id', None) == 'action'
        and any(
            isinstance(candidate, ast.Constant) and candidate.value == 'stop'
            for candidate in node.test.comparators
        )
    )


stop_branch = next(node for node in ast.walk(MAIN_TREE) if is_stop_action_branch(node))
check(
    "the socket's stop action goes through the same Stop as POST /stop",
    'await _stop_web_chat(chat_sid)' in (ast.get_source_segment(MAIN_SOURCE, stop_branch) or '')
    and 'job_tag = await _stop_web_chat(session_id)' in MAIN_SOURCE,
)
stop_helper = ast.get_source_segment(MAIN_SOURCE, main_async_def('_stop_web_chat')) or ''
check(
    'Stop leaves _NOI_TIEP_WEB (GitHub fix rounds, follow-up openers) alone',
    '_NOI_TIEP_WEB' not in stop_helper,
)
check(
    'no per-session bookkeeping added to the chat runtime',
    set(vars(chat_runtime.ChatRuntime())) == {'_clients', '_jobs'},
)
new_production_code = (
    ast.get_source_segment(MAIN_SOURCE, main_async_def('_start_steer_turn')) + stop_helper
)
check(
    'no test-only guards in the new production code',
    'hasattr(' not in new_production_code and 'globals()' not in new_production_code,
)
for source_name in ('main.py', 'chat_runtime.py', 'tien_trinh_nen.py'):
    source_text = (SERVER / source_name).read_text(encoding='utf-8')
    check(
        f'no long dashes in {source_name}',
        not any(dash in source_text for dash in '\u2013\u2014'),
    )

print(f"\n{'FAIL' if _FAILS else 'PASS'} ({len(_FAILS)} failed)")
raise SystemExit(1 if _FAILS else 0)
