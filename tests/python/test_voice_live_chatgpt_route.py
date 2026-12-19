"""The /ws/voice-live route with ChatGPT Live. No network, no real Codex.

Run it alone or through tests/run.py. Only the route function is compiled out of main.py (as test_voice_live_focus.py does) and run
against a fake provider. Pinned:
  - ChatGPT Live: the token is bridged to Codex and the memory index is loaded before the
    provider is built;
  - the ready frame says transport "webrtc";
  - a webrtc_offer frame from the browser is answered with webrtc_answer;
  - handing off work: the tool_result bubble carries the FULL text and is saved to history
    before the model gets its answer.
"""

from _paths import ROOT, SERVER  # noqa: F401
import ast
import asyncio
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path

import lang
import localefmt
import sessions
import voice_live

# A short pause after the tool finishes so the route can flush its last frames.
HANGUP_DELAY_S = 0.05
BRAIN_ANSWER = '## Doanh thu hôm nay\n\n| Kênh | Tiền |\n|---|---|\n| POS | 12.500.000 |'


def compile_route(namespace):
    """Compile voice_live_ws (plus its module-level helper) from main.py into `namespace`."""
    tree = ast.parse((SERVER / 'main.py').read_text(encoding='utf-8'))
    route = next(
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == 'voice_live_ws'
    )
    route.decorator_list = []
    helpers = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == '_live_call_lang'
    ]
    module = ast.Module(body=helpers + [route], type_ignores=[])
    exec(compile(module, 'live-route', 'exec'), namespace)
    return namespace['voice_live_ws']


class RecordingProvider:
    """A WebRTC provider that asks the brain once and records what the route sends back."""

    name = 'chatgpt'
    model = ''
    transport = 'webrtc'
    wants_reconnect = False

    def __init__(self, seen):
        self.seen = seen

    async def connect(self):
        pass

    async def restore_history(self, history):
        pass

    def supports_async_tools(self):
        return True

    async def close(self):
        pass

    async def send_tool_running(self, cid, name):
        pass

    async def send_context(self, text):
        pass

    async def start_webrtc(self, offer_sdp):
        self.seen['offer'] = offer_sdp
        return 'v=0 answer'

    async def send_tool_result(self, call_id, tool_name, payload):
        self.seen['results'].append(payload)

    async def events(self):
        yield {
            'type': 'tool_call',
            'id': 'h1',
            'name': 'ask_naota',
            'args': {'request': 'Doanh thu hôm nay'},
        }
        await asyncio.Event().wait()


class BrowserSocket:
    """Sends a WebRTC offer, waits until the tool is done, then hangs up."""

    def __init__(self, frames, finished):
        self.frames = frames
        self.finished = finished
        self.offer_sent = False

    async def accept(self):
        pass

    async def send_text(self, raw_frame):
        frame = json.loads(raw_frame)
        self.frames.append(frame)
        if frame.get('type') == 'tool' and frame.get('status') == 'done':
            self.finished.set()

    async def receive(self):
        if not self.offer_sent:
            self.offer_sent = True
            return {'text': json.dumps({'type': 'webrtc_offer', 'sdp': 'v=0 offer'})}
        await self.finished.wait()
        await asyncio.sleep(HANGUP_DELAY_S)
        return {'text': '{"type":"stop"}'}

    async def close(self):
        pass


class ChatGPTLiveRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_webrtc_handshake_and_full_tool_result(self):
        with tempfile.TemporaryDirectory() as workdir:
            store = sessions.SessionStore(str(Path(workdir) / 'sessions.db'))
            sid = store.get_or_create(None, brain='brain', engine='test', model='test')
            memory_dir = Path(workdir) / 'memory'
            memory_dir.mkdir()
            (memory_dir / 'MEMORY.md').write_text(
                '- [Xưng hô](x.md) - chủ xưng anh', encoding='utf-8'
            )
            frames = []
            seen = {'auth': 0, 'memory': None, 'offer': None, 'results': []}
            finished = asyncio.Event()
            live_provider = RecordingProvider(seen)

            def make_provider(cfg, recognition_lang='vi-VN', memory_index=''):
                seen['memory'] = memory_index
                return live_provider

            async def fake_ask(req, conv_sid, brain, key='', progress=None, call_lang=''):
                seen['lang'] = call_lang
                return BRAIN_ANSWER

            def count_auth_bridge():
                seen['auth'] += 1

            def socket_class():
                return BrowserSocket(frames, finished)

            route = compile_route(
                dict(
                    asyncio=asyncio,
                    json=json,
                    sys=sys,
                    WebSocket=socket_class,
                    Query=lambda x: x,
                    lang_mod=lang,
                    localefmt=localefmt,
                    cfgmod=types.SimpleNamespace(
                        gate_active=lambda: False,
                        read_settings=lambda: {'voice': {'live_provider': 'chatgpt'}},
                    ),
                    voice_live=types.SimpleNamespace(
                        make_provider=make_provider,
                        MEMORY_CHARS=4000,
                        # read by the long-job heartbeat as soon as a job starts
                        STATUS_FIRST_S=voice_live.STATUS_FIRST_S,
                        STATUS_EVERY_S=voice_live.STATUS_EVERY_S,
                        STATUS_TICK_S=voice_live.STATUS_TICK_S,
                    ),
                    openai_oauth=types.SimpleNamespace(write_codex_auth=count_auth_bridge),
                    _brain_memory_dir=lambda root: memory_dir,
                    _brain_root=lambda b: workdir,
                    _fit_memory_index=lambda index, cap=None: index[:cap],
                    _voice_ask_naota=fake_ask,
                    get_store=lambda: store,
                    _brain_key=lambda b: b,
                    voice_call=types.SimpleNamespace(
                        live_settings=lambda c: c, select_call_engine=lambda c: {'engine': 'live'}
                    ),
                )
            )
            try:
                await asyncio.wait_for(route(socket_class(), sid, 'brain', 'vi-VN'), 5)
                ready = next(frame for frame in frames if frame['type'] == 'ready')
                self.assertEqual(ready['transport'], 'webrtc')
                self.assertEqual(seen['auth'], 1, 'token ChatGPT phải được bắc cầu sang Codex')
                self.assertIn('chủ xưng anh', seen['memory'])
                self.assertEqual(seen['offer'], 'v=0 offer')
                self.assertIn({'type': 'webrtc_answer', 'sdp': 'v=0 answer'}, frames)
                tool_sequence = [
                    frame['type'] + ':' + str(frame.get('status', ''))
                    for frame in frames
                    if frame['type'] in ('tool', 'tool_result')
                ]
                self.assertEqual(tool_sequence, ['tool:running', 'tool_result:', 'tool:done'])
                bubble = next(frame for frame in frames if frame['type'] == 'tool_result')
                self.assertIn('12.500.000', bubble['text'])
                self.assertEqual(
                    seen['lang'], 'vi', 'bộ não chính trả lời đúng thứ tiếng của cuộc gọi'
                )
                self.assertIn('| POS |', bubble['text'], 'bong bóng giữ bảng đầy đủ')
                self.assertEqual(len(seen['results']), 1)
                saved_replies = [
                    message['content']
                    for message in store.get_messages(sid)
                    if message['role'] == 'assistant'
                ]
                self.assertTrue(
                    any('12.500.000' in reply for reply in saved_replies),
                    'kết quả đầy đủ vào lịch sử',
                )
            finally:
                store._conn.close()


if __name__ == '__main__':
    unittest.main()
