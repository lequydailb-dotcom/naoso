"""Offline checks: history is restored silently, and a wake phrase is sent on as text."""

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


def capture_sends(provider):
    """Swap the provider's socket writer for a list, and return that list."""
    outgoing = []

    async def record(message):
        outgoing.append(message)

    provider._send = record
    return outgoing


def load_live_route(namespace):
    """Compile `voice_live_ws` from main.py, without its FastAPI decorator, into `namespace`."""
    tree = ast.parse((SERVER / 'main.py').read_text(encoding='utf-8'))
    route_node = next(
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == 'voice_live_ws'
    )
    route_node.decorator_list = []
    module = ast.Module(body=[route_node], type_ignores=[])
    exec(compile(module, 'live-route', 'exec'), namespace)
    return namespace['voice_live_ws']


class StubProvider:
    """A live provider that says one unfinished line and then stays open."""

    name = 'gpt-live'
    model = 'test'
    wants_reconnect = False

    def __init__(self, steps):
        self.steps = steps

    async def connect(self):
        self.steps.append('connect')

    async def restore_history(self, history):
        self.steps.append('history')
        self.history = history

    def supports_async_tools(self):
        return True

    async def close(self):
        self.steps.append('close')

    async def events(self):
        yield {'type': 'transcript', 'role': 'assistant', 'text': 'Latest answer', 'final': False}
        await asyncio.Event().wait()


def socket_class(steps, frames, transcript_seen):
    """A WebSocket stand-in that hangs up as soon as a transcript frame has gone out."""

    class StubSocket:
        async def accept(self):
            pass

        async def send_text(self, text):
            frame = json.loads(text)
            frames.append(frame)
            if frame['type'] == 'ready':
                steps.append('ready')
            if frame['type'] == 'transcript':
                transcript_seen.set()

        async def receive(self):
            await transcript_seen.wait()
            return {'text': '{"type":"stop"}'}

        async def close(self):
            pass

    return StubSocket


class LiveFocusTests(unittest.IsolatedAsyncioTestCase):
    async def test_gpt_wake_text_is_the_tool_request(self):
        provider = vl.GPTLive('unused')
        await provider.send_text(WAKE_REQUEST)
        delegation = {
            'type': 'session.delegation.created',
            'delegation': {'target': 'client', 'id': 'task'},
        }
        events = provider.translate(delegation)
        self.assertEqual(events[-1]['args']['request'], WAKE_REQUEST)

    async def test_focus_close_persists_final_reply_without_provider_turn_done(self):
        with tempfile.TemporaryDirectory() as directory:
            store = sessions.SessionStore(str(Path(directory) / 'sessions.db'))
            session_id = store.get_or_create(None, brain='brain', engine='test', model='test')
            store.append_message(session_id, 'user', 'Câu hỏi trước')
            steps = []
            frames = []
            socket_cls = socket_class(steps, frames, asyncio.Event())
            provider = StubProvider(steps)
            route_globals = {
                'asyncio': asyncio,
                'json': json,
                'WebSocket': socket_cls,
                'Query': lambda x: x,
                'cfgmod': types.SimpleNamespace(
                    gate_active=lambda: False, read_settings=lambda: {}
                ),
                'voice_live': types.SimpleNamespace(make_provider=lambda *a, **k: provider),
                'voice_call': types.SimpleNamespace(
                    live_settings=lambda c: c, select_call_engine=lambda c: {'engine': 'live'}
                ),
                'get_store': lambda: store,
                '_brain_key': lambda b: b,
            }
            voice_live_ws = load_live_route(route_globals)
            try:
                await voice_live_ws(socket_cls(), session_id, 'brain', 'vi-VN')
                self.assertEqual(steps[:3], ['connect', 'history', 'ready'])
                self.assertEqual(
                    [m['content'] for m in store.get_messages(session_id)],
                    ['Câu hỏi trước', 'Latest answer'],
                )
            finally:
                store._conn.close()

    async def test_openai_wake_text_requests_exactly_one_response(self):
        provider = vl.OpenAIRealtime('unused')
        outgoing = capture_sends(provider)
        await provider.send_text('Naota, nói tiếp nhé')
        self.assertEqual(
            [m['type'] for m in outgoing], ['conversation.item.create', 'response.create']
        )
        self.assertEqual(outgoing[0]['item']['content'][0]['text'], 'Naota, nói tiếp nhé')

    async def test_restore_does_not_create_response_or_repeat_the_last_request(self):
        past_turns = [
            {'role': 'user', 'content': 'tên dự án là Alpha'},
            {'role': 'assistant', 'content': 'Em nhớ rồi.'},
        ]

        def gemini_shape(outgoing):
            self.assertFalse(outgoing[0]['clientContent']['turnComplete'])
            self.assertEqual(outgoing[0]['clientContent']['turns'][1]['role'], 'model')

        def openai_shape(outgoing):
            self.assertEqual(outgoing[1]['item']['role'], 'assistant')
            self.assertEqual(outgoing[1]['item']['content'][0]['type'], 'output_text')

        def gpt_shape(outgoing):
            self.assertEqual(outgoing[0]['type'], 'session.thinking.append')

        shape_checks = (
            (vl.GeminiLive, gemini_shape),
            (vl.OpenAIRealtime, openai_shape),
            (vl.GPTLive, gpt_shape),
        )
        for provider_cls, check_shape in shape_checks:
            with self.subTest(provider=provider_cls.name):
                provider = provider_cls('unused')
                outgoing = capture_sends(provider)
                await provider.restore_history(past_turns)
                wire_text = json.dumps(outgoing, ensure_ascii=False)
                self.assertIn('Alpha', wire_text)
                self.assertNotIn('response.create', wire_text)
                check_shape(outgoing)

    async def test_history_budget_and_roles(self):
        provider = vl.OpenAIRealtime('unused')
        outgoing = capture_sends(provider)
        long_user_turns = [{'role': 'user', 'content': 'x' * 3000}] * 30
        await provider.restore_history(
            [{'role': 'system', 'content': 'not history'}] + long_user_turns
        )
        self.assertLessEqual(len(outgoing), 12)
        restored_chars = sum(len(m['item']['content'][0]['text']) for m in outgoing)
        self.assertLessEqual(restored_chars, 8000)
        self.assertTrue(all(m['item']['role'] == 'user' for m in outgoing))

    async def test_gpt_history_keeps_latest_turn_and_valid_bounded_frames(self):
        provider = vl.GPTLive('unused')
        frames = provider.history_messages(
            [
                {'role': 'user', 'content': 'old ' * 500},
                {'role': 'assistant', 'content': 'LATEST_CONTEXT'},
            ]
        )
        self.assertIn('LATEST_CONTEXT', frames[-1]['content'])
        for frame in frames:
            self.assertLessEqual(len(frame['content']), vl.GPT_LIVE_APPEND_MAX)
            # Each frame is a header line followed by one JSON turn.
            turn = json.loads(frame['content'].split('\n', 1)[1])
            self.assertIn(turn['role'], ('user', 'assistant'))


if __name__ == '__main__':
    unittest.main()
