"""Offline: restoring history speaks nothing, and a wake phrase is passed on as plain text."""

from _paths import ROOT, SERVER  # noqa: F401
import json
import ast
import asyncio
import tempfile
import types
from pathlib import Path
import unittest
import voice_live as vl
import sessions

WAKE_REQUEST = 'Naota tìm thông tin dự án Alpha'
PAST_TURNS = (
    {'role': 'user', 'content': 'tên dự án là Alpha'},
    {'role': 'assistant', 'content': 'Em nhớ rồi.'},
)


def record_outgoing(provider):
    """Replace the provider's socket send with a list collector and give that list back."""
    sent = []

    async def keep(message):
        sent.append(message)

    provider._send = keep
    return sent


def compile_live_route(scope):
    """Pull `voice_live_ws` out of main.py, drop its FastAPI decorator, and build it in `scope`."""
    tree = ast.parse((SERVER / 'main.py').read_text(encoding='utf-8'))
    for node in tree.body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name == 'voice_live_ws':
            route = node
            break
    route.decorator_list = []
    exec(compile(ast.Module(body=[route], type_ignores=[]), 'live-route', 'exec'), scope)
    return scope['voice_live_ws']


class OneLineProvider:
    """Speaks a single unfinished assistant line and then keeps the call open forever."""

    name = 'gpt-live'
    model = 'test'
    wants_reconnect = False

    def __init__(self, log):
        self.log = log

    async def connect(self):
        self.log.append('connect')

    async def restore_history(self, history):
        self.log.append('history')
        self.history = history

    def supports_async_tools(self):
        return True

    async def close(self):
        self.log.append('close')

    async def events(self):
        yield {'type': 'transcript', 'role': 'assistant', 'text': 'Latest answer', 'final': False}
        await asyncio.Event().wait()


def make_socket_type(log, frames, transcript_sent):
    """A WebSocket double that asks to stop right after the first transcript frame."""

    class HangUpSocket:
        async def accept(self):
            pass

        async def send_text(self, text):
            frame = json.loads(text)
            frames.append(frame)
            kind = frame['type']
            if kind == 'ready':
                log.append('ready')
            if kind == 'transcript':
                transcript_sent.set()

        async def receive(self):
            await transcript_sent.wait()
            return {'text': '{"type":"stop"}'}

        async def close(self):
            pass

    return HangUpSocket


def route_scope(socket_type, provider, store):
    """The module globals voice_live_ws expects, each replaced by a small stand-in."""
    return {
        'asyncio': asyncio,
        'json': json,
        'WebSocket': socket_type,
        'Query': lambda x: x,
        'cfgmod': types.SimpleNamespace(gate_active=lambda: False, read_settings=lambda: {}),
        'voice_live': types.SimpleNamespace(make_provider=lambda *a, **k: provider),
        'voice_call': types.SimpleNamespace(
            live_settings=lambda c: c, select_call_engine=lambda c: {'engine': 'live'}
        ),
        'get_store': lambda: store,
        '_brain_key': lambda b: b,
    }


class LiveFocusTests(unittest.IsolatedAsyncioTestCase):
    async def test_gpt_wake_text_is_the_tool_request(self):
        live = vl.GPTLive('unused')
        await live.send_text(WAKE_REQUEST)
        created = {
            'type': 'session.delegation.created',
            'delegation': {'target': 'client', 'id': 'task'},
        }
        self.assertEqual(live.translate(created)[-1]['args']['request'], WAKE_REQUEST)

    async def test_focus_close_persists_final_reply_without_provider_turn_done(self):
        with tempfile.TemporaryDirectory() as folder:
            store = sessions.SessionStore(str(Path(folder) / 'sessions.db'))
            session_id = store.get_or_create(None, brain='brain', engine='test', model='test')
            store.append_message(session_id, 'user', 'Câu hỏi trước')
            log = []
            socket_type = make_socket_type(log, [], asyncio.Event())
            route = compile_live_route(route_scope(socket_type, OneLineProvider(log), store))
            try:
                await route(socket_type(), session_id, 'brain', 'vi-VN')
                self.assertEqual(log[:3], ['connect', 'history', 'ready'])
                stored = [item['content'] for item in store.get_messages(session_id)]
                self.assertEqual(stored, ['Câu hỏi trước', 'Latest answer'])
            finally:
                store._conn.close()

    async def test_openai_wake_text_requests_exactly_one_response(self):
        live = vl.OpenAIRealtime('unused')
        sent = record_outgoing(live)
        await live.send_text('Naota, nói tiếp nhé')
        self.assertEqual(
            [item['type'] for item in sent], ['conversation.item.create', 'response.create']
        )
        self.assertEqual(sent[0]['item']['content'][0]['text'], 'Naota, nói tiếp nhé')

    async def test_restore_does_not_create_response_or_repeat_the_last_request(self):
        def gemini_frames_ok(sent):
            self.assertFalse(sent[0]['clientContent']['turnComplete'])
            self.assertEqual(sent[0]['clientContent']['turns'][1]['role'], 'model')

        def openai_frames_ok(sent):
            self.assertEqual(sent[1]['item']['role'], 'assistant')
            self.assertEqual(sent[1]['item']['content'][0]['type'], 'output_text')

        def gpt_frames_ok(sent):
            self.assertEqual(sent[0]['type'], 'session.thinking.append')

        per_provider = (
            (vl.GeminiLive, gemini_frames_ok),
            (vl.OpenAIRealtime, openai_frames_ok),
            (vl.GPTLive, gpt_frames_ok),
        )
        for provider_type, frames_ok in per_provider:
            with self.subTest(provider=provider_type.name):
                live = provider_type('unused')
                sent = record_outgoing(live)
                await live.restore_history(list(PAST_TURNS))
                as_text = json.dumps(sent, ensure_ascii=False)
                self.assertIn('Alpha', as_text)
                self.assertNotIn('response.create', as_text)
                frames_ok(sent)

    async def test_history_budget_and_roles(self):
        live = vl.OpenAIRealtime('unused')
        sent = record_outgoing(live)
        history = [{'role': 'system', 'content': 'not history'}]
        history += [{'role': 'user', 'content': 'x' * 3000}] * 30
        await live.restore_history(history)
        self.assertLessEqual(len(sent), 12)
        total_chars = sum(len(item['item']['content'][0]['text']) for item in sent)
        self.assertLessEqual(total_chars, 8000)
        self.assertTrue(all(item['item']['role'] == 'user' for item in sent))

    async def test_gpt_history_keeps_latest_turn_and_valid_bounded_frames(self):
        live = vl.GPTLive('unused')
        frames = live.history_messages(
            [
                {'role': 'user', 'content': 'old ' * 500},
                {'role': 'assistant', 'content': 'LATEST_CONTEXT'},
            ]
        )
        self.assertIn('LATEST_CONTEXT', frames[-1]['content'])
        for frame in frames:
            self.assertLessEqual(len(frame['content']), vl.GPT_LIVE_APPEND_MAX)
            # A frame is one header line, then a single turn as JSON.
            _header, body = frame['content'].split('\n', 1)
            self.assertIn(json.loads(body)['role'], ('user', 'assistant'))


if __name__ == '__main__':
    unittest.main()
