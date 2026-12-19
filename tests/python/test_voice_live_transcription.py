"""How GeminiLive turns Live API transcription frames into Naota transcript events.

Google's reference (https://ai.google.dev/api/live?hl=en) only sends text and languageCode, with
nothing that marks an utterance as finished. Naota therefore reads final=True as "store this
segment now", never as "the utterance with this id is over". What the user said is handled
separately from the model's turns.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import json
import unittest
from unittest.mock import patch, AsyncMock
from voice_live import GeminiLive

TURN_DONE = {'type': 'turn_done'}
READY = {'type': 'ready'}


def transcript(role, text, final):
    return {'type': 'transcript', 'role': role, 'text': text, 'final': final}


def user_line(text, final=True):
    return transcript('user', text, final)


async def yield_to_loop(rounds=5):
    for _ in range(rounds):
        await asyncio.sleep(0)


class TranscriptionFrames(unittest.TestCase):
    def setUp(self):
        self.live = GeminiLive('unused-test-key')

    def content(self, **fields):
        """Feed one serverContent frame and hand back the events it produced."""
        return self.live.translate({'serverContent': fields})

    def user_said(self, text, **extra):
        return self.content(inputTranscription=dict(text=text, **extra))

    def end_turn(self):
        return self.content(turnComplete=True)

    def test_user_segment_is_stored_before_the_model_finishes(self):
        self.assertEqual(self.user_said('xin chào', languageCode='vi-VN'), [user_line('xin chào')])
        self.assertEqual(self.end_turn(), [TURN_DONE])

    def test_user_segment_after_turn_end_is_stored_at_once(self):
        self.end_turn()
        self.assertEqual(self.user_said('synthetic sentence'), [user_line('synthetic sentence')])

    def test_separate_segments_stay_separate(self):
        self.end_turn()
        events = self.user_said('first sentence') + self.user_said('second sentence')
        self.assertEqual([item['text'] for item in events], ['first sentence', 'second sentence'])
        self.assertTrue(all(item['final'] for item in events))

    def test_interim_text_only_updates_the_preview(self):
        self.content(interimInputTranscription={'text': 'xin'})
        preview = self.content(interimInputTranscription={'text': 'xin chào'})
        self.assertEqual(preview, [user_line('xin chào', final=False)])
        self.assertEqual(self.user_said('xin chào'), [user_line('xin chào')])

    def test_one_frame_with_both_sides_and_turn_end_stores_once(self):
        events = self.content(
            inputTranscription={'text': 'synthetic'},
            outputTranscription={'text': 'answer'},
            turnComplete=True,
        )
        expected = [user_line('synthetic'), transcript('assistant', 'answer', False), TURN_DONE]
        self.assertEqual(events, expected)
        self.assertEqual(self.end_turn(), [TURN_DONE])

    def test_blank_transcription_produces_no_event(self):
        self.assertEqual(self.user_said(''), [])


class StubSocket:
    """Stands in for the websocket only; GeminiLive's own connect and close logic still runs."""

    def __init__(self):
        self.inbox = asyncio.Queue()
        self.sent = []
        self.closed = False

    async def send(self, data):
        self.sent.append(json.loads(data))

    async def recv(self):
        return await self.inbox.get()

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.recv()

    async def close(self):
        self.closed = True

    def push(self, payload):
        self.inbox.put_nowait(json.dumps(payload))


class SetupHandshake(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.live = GeminiLive('unused')
        self.socket = StubSocket()

    def patched_connect(self):
        return patch('websockets.connect', new=AsyncMock(return_value=self.socket))

    async def test_connect_blocks_until_setup_and_keeps_earlier_events(self):
        with self.patched_connect():
            pending = asyncio.create_task(self.live.connect())
            await yield_to_loop()
            self.assertFalse(pending.done(), 'connect must not report ready before setupComplete')
            self.assertEqual(len(self.socket.sent), 1)
            self.assertIn('setup', self.socket.sent[0])
            # A transcript arriving ahead of the setup ack is still delivered, and first.
            self.socket.push({'serverContent': {'inputTranscription': {'text': 'early'}}})
            self.socket.push({'setupComplete': {}})
            await asyncio.wait_for(pending, 1)
            stream = self.live.events()
            self.assertEqual(await anext(stream), user_line('early'))
            self.assertEqual(await anext(stream), READY)
            await stream.aclose()
            await self.live.close()

    async def test_audio_is_held_until_the_setup_ack(self):
        with self.patched_connect():
            pending = asyncio.create_task(self.live.connect())
            await yield_to_loop()
            audio = asyncio.create_task(self.live.send_audio(b'\x00\x00'))
            await yield_to_loop()
            self.assertEqual(
                len(self.socket.sent), 1, 'nothing but setup may go out before the ack'
            )
            self.socket.push({'setupComplete': {}})
            await asyncio.wait_for(pending, 1)
            await asyncio.wait_for(audio, 1)
            self.assertIn('realtimeInput', self.socket.sent[1])
            await self.live.close()

    async def expect_failed_connect(self, error_type):
        with self.patched_connect():
            with self.assertRaises(error_type):
                await self.live.connect()
        self.assertTrue(self.socket.closed)
        self.assertIsNone(self.live.ws)

    async def test_setup_timeout_closes_the_socket(self):
        self.live.SETUP_TIMEOUT = 0.01
        await self.expect_failed_connect(TimeoutError)

    async def test_setup_error_closes_the_socket_and_sends_no_audio(self):
        self.socket.push({'error': {'message': 'synthetic rejection'}})
        await self.expect_failed_connect(RuntimeError)


if __name__ == '__main__':
    unittest.main()
