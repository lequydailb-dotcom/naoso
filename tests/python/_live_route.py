"""Test harness for the /ws/voice-live route. No network and no real Codex.

The route is a big async closure inside server/main.py, so the tests cut that one function out of
the module and run it in a namespace made of fakes: a provider that records what the route says to
it, a brain (`_voice_ask_naota`) that the test releases by hand, a browser socket, and a real
SessionStore in a temp directory.

    class MyTests(LiveRouteMixin, unittest.IsolatedAsyncioTestCase):
        async def test_x(self):
            async def script(prov, h): ...
            prov, frames, asks, saved = await self.run_route(script, ["answer for ask 0"])

`script(prov, h)` plays the call. `h` offers:
  until(cond, what)   wait for a condition or fail the test
  release(n)          let the n-th brain call return its answer
  asks, keys          request text and engine key of each brain call, in call order
  langs               the reply language pinned for each brain call (what the person spoke)
  progress            n -> the `progress` callback the route gave the n-th brain call
  frames, inbox       frames sent to the browser / frames the browser sends up
  route               the running route (await it to see the call end)
  after_call          (sid, request, result, status) of each answer posted to the chat after the call
  kept                handoff tasks the route left running when the call ended
  late_sends          frames sent on the socket after the route closed it (must stay empty)"""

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


# Names the route reads from the `voice_live` module. A missing name stays None, so a route that
# has not been updated yet fails on behaviour rather than on an AttributeError in this harness.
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


# Module-level helpers of main.py that the route calls; compiled together with it.
_ROUTE_HELPERS = ('_live_call_lang',)


def route_tree():
    main_tree = ast.parse((SERVER / 'main.py').read_text(encoding='utf-8'))
    route = next(
        gate_no
        for gate_no in main_tree.body
        if isinstance(gate_no, ast.AsyncFunctionDef) and gate_no.name == 'voice_live_ws'
    )
    route.decorator_list = []
    helper_defs = [
        gate_no
        for gate_no in main_tree.body
        if isinstance(gate_no, ast.FunctionDef) and gate_no.name in _ROUTE_HELPERS
    ]
    return ast.Module(body=helper_defs + [route], type_ignores=[])


# A ChatGPT-Live-shaped provider. `status_supported=False` makes it behave like the others
# (Gemini, OpenAI Realtime), which cannot speak a status line on their own.
class FakeProvider:
    name = 'chatgpt'
    model = ''
    transport = 'webrtc'
    wants_reconnect = False

    def __init__(self, status_supported=True):
        self.q = asyncio.Queue()
        self.results, self.acks, self.status_calls, self.readbacks = [], [], [], []
        self.status_supported = status_supported
        self.quiet = True
        self.closed = False
        self.after_close = []

    def _note(self, what):
        if self.closed:
            self.after_close.append(what)

    async def connect(self):
        pass

    async def restore_history(self, history):
        pass

    def supports_async_tools(self):
        return True

    async def close(self):
        self.closed = True

    async def send_tool_running(self, call_id, name):
        self._note('send_tool_running')

    async def send_context(self, text):
        pass

    async def send_text(self, text):
        pass

    async def send_tool_result(self, call_id, name, result):
        self._note('send_tool_result')
        self.results.append((call_id, result))

    async def send_tool_ack(self, call_id, name, text):
        self._note('send_tool_ack')
        self.acks.append((call_id, text))

    async def read_result(self, text):
        self._note('read_result')
        self.readbacks.append(text)

    async def wait_quiet(self, max_s):
        return True

    async def say_status(self, text):
        self._note('say_status')
        if self.status_supported:
            self.status_calls.append(text)
        return self.status_supported

    def is_quiet(self):
        return self.quiet

    async def events(self):
        while True:
            event = await self.q.get()
            if event is None:
                return
            yield event


# A Gemini-3.1-shaped provider: tool calls must be answered at once, results arrive later.
class DeferringProvider(FakeProvider):
    name = 'gemini'
    transport = 'pcm'

    def __init__(self, status_supported=True):
        super().__init__(status_supported)
        self.late, self.waits = [], []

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
        self._note('send_late_result')
        self.late.append(text)


class LiveRouteMixin:
    provider_class = FakeProvider

    async def run_route(
        self, script, answers, status_supported=True, live_overrides=None, after_call_limit=600.0
    ):
        with tempfile.TemporaryDirectory() as directory:
            sess_store = sessions.SessionStore(str(Path(directory) / 'sessions.db'))
            try:
                return await self._run_in(
                    sess_store,
                    directory,
                    script,
                    answers,
                    status_supported,
                    live_overrides or {},
                    after_call_limit,
                )
            finally:
                sess_store._conn.close()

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
        frames, asks, keys, langs, progress = [], [], [], [], {}
        after_call, kept, late_sends = [], [], []
        inbox = asyncio.Queue()
        provider = self.provider_class(status_supported)

        class Socket:
            closed = False

            async def accept(self):
                pass

            async def send_text(self, text):
                if self.closed:
                    late_sends.append(json.loads(text))
                    raise RuntimeError('send on a closed websocket')
                frames.append(json.loads(text))

            async def receive(self):
                return {'text': json.dumps(await inbox.get())}

            async def close(self):
                self.closed = True

        gates = {}

        async def after_call_fake(conv_sid, brain, request, result, status='done'):
            after_call.append((conv_sid, request, result, status))
            return True

        async def ask(req, conv_sid, brain, key='', progress=None, call_lang=''):
            gate_no = len(asks)
            asks.append(req)
            keys.append(key)
            langs.append(call_lang)
            progress_cbs[gate_no] = progress
            latch = gates.setdefault(gate_no, asyncio.Event())
            await latch.wait()
            return answers[gate_no]

        progress_cbs = progress
        route_names = {gate_no: getattr(voice_live, gate_no, None) for gate_no in _ROUTE_NAMES}
        route_names.update(live_overrides)
        route_ns = dict(
            asyncio=asyncio,
            json=json,
            sys=sys,
            WebSocket=Socket,
            Query=lambda x: x,
            lang_mod=lang,
            localefmt=localefmt,
            cfgmod=types.SimpleNamespace(
                gate_active=lambda: False,
                read_settings=lambda: {'voice': {'live_provider': 'chatgpt'}},
            ),
            voice_live=types.SimpleNamespace(
                make_provider=lambda cfg, recognition_lang='vi-VN', memory_index='': provider,
                MEMORY_CHARS=4000,
                **route_names,
            ),
            openai_oauth=types.SimpleNamespace(write_codex_auth=lambda: None),
            _brain_memory_dir=lambda root: Path(directory),
            _brain_root=lambda b: directory,
            _fit_memory_index=lambda mem, cap=None: mem[:cap],
            _voice_ask_naota=ask,
            get_store=lambda: sess_store,
            _brain_key=lambda b: b,
            _voice_persona=lambda session_id, b: None,
            voice_call=types.SimpleNamespace(
                live_settings=lambda c: c, select_call_engine=lambda c: {'engine': 'live'}
            ),
            _voice_after_call=after_call_fake,
            # On hang-up, handoffs still running are kept and later post their answer to the chat.
            _nho_viec_nen_giong=lambda s, task: kept.append(task),
            VOICE_BG_TIMEOUT=after_call_limit,
        )
        exec(compile(route_tree(), 'live-route', 'exec'), route_ns)
        route = asyncio.ensure_future(
            route_ns['voice_live_ws'](Socket(), session_id, 'brain', 'vi-VN')
        )

        async def until(cond, what, tries=300):
            for _ in range(tries):
                if cond():
                    return
                await asyncio.sleep(0.01)
            self.fail('waited too long for: ' + what)

        def release(gate_no):
            gates.setdefault(gate_no, asyncio.Event()).set()

        try:
            await script(
                provider,
                types.SimpleNamespace(
                    until=until,
                    release=release,
                    asks=asks,
                    keys=keys,
                    langs=langs,
                    progress=progress,
                    frames=frames,
                    inbox=inbox,
                    route=route,
                    after_call=after_call,
                    kept=kept,
                    late_sends=late_sends,
                ),
            )
        finally:
            await inbox.put({'type': 'stop'})
            await provider.q.put(None)
            for latch in gates.values():
                latch.set()
            await asyncio.wait_for(route, 5)
        return provider, frames, asks, [msg for msg in sess_store.get_messages(session_id)]
