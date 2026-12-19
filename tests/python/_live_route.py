"""Offline harness for the /ws/voice-live route: no network, no real Codex.

The route is one large async closure in server/main.py. Rather than boot the server, the harness
lifts that single function (plus the helpers it calls) out of the module source and executes it in
a namespace of doubles: a provider that records everything the route tells it, a brain
(`_voice_ask_naota`) that answers only when the test lets it, a browser socket, and a real
SessionStore in a temp folder.

    class CallTests(LiveRouteMixin, unittest.IsolatedAsyncioTestCase):
        async def test_answer_is_read(self):
            async def play(prov, h): ...
            prov, frames, asks, saved = await self.run_route(play, ['reply to brain call 0'])

`script(prov, h)` acts out the call. What `h` provides:
  until(cond, what)   wait until cond() holds, or fail the test
  release(n)          allow brain call number n to return its answer
  asks, keys          the request text and engine key of each brain call, in order
  langs               the reply language fixed for each brain call (the language spoken)
  progress            n -> the `progress` callback handed to brain call n
  frames, inbox       frames the route sent to the browser / frames the browser sends up
  route               the running route task (await it to see the call finish)
  after_call          (sid, request, result, status) of every answer posted to chat afterwards
  kept                handoff jobs still running when the call ended, kept by the route
  late_sends          frames sent after the route closed the socket (must stay empty)
"""

from _paths import ROOT, SERVER  # noqa: F401
import ast
import asyncio
import json
import sys
import tempfile
import types
from pathlib import Path

import lang
import localefmt
import sessions
import voice_live

# What the route looks up on the `voice_live` module. Names the module lacks are passed as None,
# so an outdated route fails by misbehaving instead of on an AttributeError raised here.
_ROUTE_NAMES = (
    'is_followup_ack',
    'is_same_request',
    'is_noop_result',
    'FOLLOWUP_ACK',
    'parallel_request',
    'is_progress_question',
    'status_line',
    'STATUS_FIRST_S',
    'STATUS_EVERY_S',
    'STATUS_TICK_S',
    'DEFERRED_ACK',
    'LATE_RESULT_WAIT_S',
    'is_about_attachment',
    'ATTACHMENT_ACK',
    'ATTACHMENT_GUARD_S',
)

# Top-level functions of main.py the route depends on; they are compiled along with it.
_ROUTE_HELPERS = ('_live_call_lang',)


def route_tree():
    """A module AST holding the needed helpers and the undecorated `voice_live_ws` route."""
    module = ast.parse((SERVER / 'main.py').read_text(encoding='utf-8'))
    route = next(
        node
        for node in module.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == 'voice_live_ws'
    )
    helpers = [
        node
        for node in module.body
        if isinstance(node, ast.FunctionDef) and node.name in _ROUTE_HELPERS
    ]
    route.decorator_list = []
    return ast.Module(body=helpers + [route], type_ignores=[])


class FakeProvider:
    """Provider shaped like ChatGPT Live. With `status_supported=False` it acts like the others
    (Gemini, OpenAI Realtime), which cannot voice a status line themselves."""

    name = 'chatgpt'
    model = ''
    transport = 'webrtc'
    wants_reconnect = False

    def __init__(self, status_supported=True):
        self.q = asyncio.Queue()
        self.results = []
        self.acks = []
        self.status_calls = []
        self.readbacks = []
        self.status_supported = status_supported
        self.quiet = True
        self.closed = False
        self.after_close = []

    def _log_if_closed(self, what):
        # Anything the route does to a provider it already closed is a bug worth reporting.
        if self.closed:
            self.after_close.append(what)

    async def connect(self):
        return None

    async def restore_history(self, history):
        return None

    def supports_async_tools(self):
        return True

    async def close(self):
        self.closed = True

    async def send_tool_running(self, call_id, name):
        self._log_if_closed('send_tool_running')

    async def send_context(self, text):
        return None

    async def send_text(self, text):
        return None

    async def send_tool_result(self, call_id, name, result):
        self._log_if_closed('send_tool_result')
        self.results.append((call_id, result))

    async def send_tool_ack(self, call_id, name, text):
        self._log_if_closed('send_tool_ack')
        self.acks.append((call_id, text))

    async def read_result(self, text):
        self._log_if_closed('read_result')
        self.readbacks.append(text)

    async def wait_quiet(self, max_s):
        return True

    async def say_status(self, text):
        self._log_if_closed('say_status')
        spoken = self.status_supported
        if spoken:
            self.status_calls.append(text)
        return spoken

    def is_quiet(self):
        return self.quiet

    async def events(self):
        # A None on the queue ends the stream.
        while (event := await self.q.get()) is not None:
            yield event


class DeferringProvider(FakeProvider):
    """Provider shaped like Gemini 3.1: a tool call has to be answered immediately and the real
    result is delivered later."""

    name = 'gemini'
    transport = 'pcm'

    def __init__(self, status_supported=True):
        super().__init__(status_supported)
        self.late = []
        self.waits = []

    def supports_async_tools(self):
        return False

    def defers_tool_results(self):
        return True

    async def wait_quiet(self, max_s):
        self.waits.append(max_s)
        while not self.quiet:
            await asyncio.sleep(0.01)
        return True

    async def send_late_result(self, text):
        self._log_if_closed('send_late_result')
        self.late.append(text)


class _Call:
    """Everything one simulated call records, plus the brain double the route talks to."""

    def __init__(self, answers):
        self.answers = answers
        self.frames = []
        self.asks = []
        self.keys = []
        self.langs = []
        self.progress = {}
        self.after_call = []
        self.kept = []
        self.late_sends = []
        self.inbox = asyncio.Queue()
        self.gates = {}

    def gate(self, number):
        return self.gates.setdefault(number, asyncio.Event())

    def release(self, number):
        self.gate(number).set()

    def open_all(self):
        for event in self.gates.values():
            event.set()

    async def ask(self, req, conv_sid, brain, key='', progress=None, call_lang=''):
        number = len(self.asks)
        self.asks.append(req)
        self.keys.append(key)
        self.langs.append(call_lang)
        self.progress[number] = progress
        await self.gate(number).wait()
        return self.answers[number]

    async def posted_after_call(self, conv_sid, brain, request, result, status='done'):
        self.after_call.append((conv_sid, request, result, status))
        return True

    def socket_class(self):
        call = self

        class Socket:
            closed = False

            async def accept(self):
                return None

            async def send_text(self, text):
                frame = json.loads(text)
                if self.closed:
                    call.late_sends.append(frame)
                    raise RuntimeError('send on a closed websocket')
                call.frames.append(frame)

            async def receive(self):
                return {'text': json.dumps(await call.inbox.get())}

            async def close(self):
                self.closed = True

        return Socket


def _route_namespace(call, socket_class, provider, store, folder, overrides, bg_timeout):
    """Globals the extracted route runs with: real stdlib and i18n modules, doubles for the rest."""
    live_names = {name: getattr(voice_live, name, None) for name in _ROUTE_NAMES}
    live_names.update(overrides)
    fake_live = types.SimpleNamespace(
        make_provider=lambda cfg, recognition_lang='vi-VN', memory_index='': provider,
        MEMORY_CHARS=4000,
        **live_names,
    )
    fake_config = types.SimpleNamespace(
        gate_active=lambda: False,
        read_settings=lambda: {'voice': {'live_provider': 'chatgpt'}},
    )
    fake_call_engine = types.SimpleNamespace(
        live_settings=lambda c: c, select_call_engine=lambda c: {'engine': 'live'}
    )
    return {
        'asyncio': asyncio,
        'json': json,
        'sys': sys,
        'WebSocket': socket_class,
        'Query': lambda x: x,
        'lang_mod': lang,
        'localefmt': localefmt,
        'cfgmod': fake_config,
        'voice_live': fake_live,
        'openai_oauth': types.SimpleNamespace(write_codex_auth=lambda: None),
        '_brain_memory_dir': lambda root: Path(folder),
        '_brain_root': lambda b: folder,
        '_fit_memory_index': lambda mem, cap=None: mem[:cap],
        '_voice_ask_naota': call.ask,
        'get_store': lambda: store,
        '_brain_key': lambda b: b,
        '_voice_persona': lambda session_id, b: None,
        'voice_call': fake_call_engine,
        '_voice_after_call': call.posted_after_call,
        # Handoffs still running at hang-up are kept; they post their answer to chat later.
        '_nho_viec_nen_giong': lambda s, task: call.kept.append(task),
        'VOICE_BG_TIMEOUT': bg_timeout,
    }


class LiveRouteMixin:
    provider_class = FakeProvider

    async def run_route(
        self, script, answers, status_supported=True, live_overrides=None, after_call_limit=600.0
    ):
        with tempfile.TemporaryDirectory() as directory:
            store = sessions.SessionStore(str(Path(directory) / 'sessions.db'))
            try:
                return await self._run_in(
                    store,
                    directory,
                    script,
                    answers,
                    status_supported,
                    live_overrides or {},
                    after_call_limit,
                )
            finally:
                store._conn.close()

    async def _run_in(
        self,
        sess_store,
        directory,
        script,
        answers,
        status_supported,
        live_overrides,
        after_call_limit,
    ):
        session_id = sess_store.get_or_create(None, brain='brain', engine='test', model='test')
        call = _Call(answers)
        provider = self.provider_class(status_supported)
        socket_class = call.socket_class()
        namespace = _route_namespace(
            call, socket_class, provider, sess_store, directory, live_overrides, after_call_limit
        )
        exec(compile(route_tree(), 'live-route', 'exec'), namespace)
        route = asyncio.ensure_future(
            namespace['voice_live_ws'](socket_class(), session_id, 'brain', 'vi-VN')
        )

        async def until(cond, what, tries=300):
            attempts = 0
            while not cond():
                attempts += 1
                if attempts >= tries:
                    self.fail('waited too long for: ' + what)
                await asyncio.sleep(0.01)

        handle = types.SimpleNamespace(
            until=until,
            release=call.release,
            asks=call.asks,
            keys=call.keys,
            langs=call.langs,
            progress=call.progress,
            frames=call.frames,
            inbox=call.inbox,
            route=route,
            after_call=call.after_call,
            kept=call.kept,
            late_sends=call.late_sends,
        )
        try:
            await script(provider, handle)
        finally:
            # Hang up from both sides and unblock every brain call so the route can finish.
            await call.inbox.put({'type': 'stop'})
            await provider.q.put(None)
            call.open_all()
            await asyncio.wait_for(route, 5)
        return provider, call.frames, call.asks, list(sess_store.get_messages(session_id))
