"""Gemini Live transcription frames as documented, with user input handled apart from model turns.

The reference (https://ai.google.dev/api/live?hl=en) gives text/languageCode and no "finished"
flag. So final=True in Naota means "commit the segment just received", not "this utterance id is
complete".
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import json
import unittest
from unittest.mock import patch, AsyncMock
from voice_live import GeminiLive

TURN_DONE = {'type': 'turn_done'}


def user_line(text, final=True):
    return {'type': 'transcript', 'role': 'user', 'text': text, 'final': final}


def server_message(payload):
    return json.dumps(payload)


async def let_loop_run(passes=5):
    for _ in range(passes):
        await asyncio.sleep(0)


class GeminiTranscriptionTests(unittest.TestCase):
    def setUp(self):
        self.provider = GeminiLive('unused-test-key')

    def frame(self, **content):
        """Translate one serverContent frame and return the events it produced."""
        return self.provider.translate({'serverContent': content})

    def heard(self, text, **extra):
        return self.frame(inputTranscription={'text': text, **extra})

    def test_input_segment_is_committed_without_waiting_for_model_turn(self):
        self.assertEqual(self.heard('xin chào', languageCode='vi-VN'), [user_line('xin chào')])
        self.assertEqual(self.frame(turnComplete=True), [TURN_DONE])

    def test_late_input_after_turn_complete_is_committed_immediately(self):
        self.frame(turnComplete=True)
        self.assertEqual(self.heard('synthetic sentence'), [user_line('synthetic sentence')])

    def test_independent_input_segments_never_concatenate_across_turns(self):
        self.frame(turnComplete=True)
        both = self.heard('first sentence') + self.heard('second sentence')
        self.assertEqual([event['text'] for event in both], ['first sentence', 'second sentence'])
        self.assertTrue(all(event['final'] for event in both))

    def test_interim_updates_replace_preview_and_do_not_pollute_committed_text(self):
        self.frame(interimInputTranscription={'text': 'xin'})
        self.assertEqual(
            self.frame(interimInputTranscription={'text': 'xin chào'}),
            [user_line('xin chào', final=False)],
        )
        self.assertEqual(self.heard('xin chào'), [user_line('xin chào')])

    def test_same_frame_processes_transcripts_and_turn_without_duplicate_commit(self):
        events = self.frame(
            inputTranscription={'text': 'synthetic'},
            outputTranscription={'text': 'answer'},
            turnComplete=True,
        )
        assistant_preview = {
            'type': 'transcript',
            'role': 'assistant',
            'text': 'answer',
            'final': False,
        }
        self.assertEqual(events, [user_line('synthetic'), assistant_preview, TURN_DONE])
        self.assertEqual(self.frame(turnComplete=True), [TURN_DONE])

    def test_empty_transcription_does_not_commit_a_blank_message(self):
        self.assertEqual(self.heard(''), [])


class FakeSocket:
    """Replaces only the websocket I/O; the provider's own connect/close lifecycle runs for real."""

    def __init__(self):
        self.from_server = asyncio.Queue()
        self.to_server = []
        self.closed = False

    async def send(self, data):
        self.to_server.append(json.loads(data))

    async def recv(self):
        return await self.from_server.get()

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.recv()

    async def close(self):
        self.closed = True

    def deliver(self, payload):
        self.from_server.put_nowait(server_message(payload))


class GeminiHandshakeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.provider = GeminiLive('unused')
        self.socket = FakeSocket()

    def connect_patch(self):
        return patch('websockets.connect', new=AsyncMock(return_value=self.socket))

    async def test_connect_waits_for_setup_and_preserves_early_events(self):
        with self.connect_patch():
            connecting = asyncio.create_task(self.provider.connect())
            await let_loop_run()
            self.assertFalse(
                connecting.done(), 'connect must not report ready before setupComplete'
            )
            self.assertEqual(len(self.socket.to_server), 1)
            self.assertIn('setup', self.socket.to_server[0])
            # A transcript that beats the setup ack must still reach the caller, in order.
            self.socket.deliver({'serverContent': {'inputTranscription': {'text': 'early'}}})
            self.socket.deliver({'setupComplete': {}})
            await asyncio.wait_for(connecting, 1)
            events = self.provider.events()
            self.assertEqual(await anext(events), user_line('early'))
            self.assertEqual(await anext(events), {'type': 'ready'})
            await events.aclose()
            await self.provider.close()

    async def test_audio_waits_for_setup_ack_including_reconnect_window(self):
        with self.connect_patch():
            connecting = asyncio.create_task(self.provider.connect())
            await let_loop_run()
            sending_audio = asyncio.create_task(self.provider.send_audio(b'\x00\x00'))
            await let_loop_run()
            self.assertEqual(
                len(self.socket.to_server), 1, 'nothing but setup may go out before the ack'
            )
            self.socket.deliver({'setupComplete': {}})
            await asyncio.wait_for(connecting, 1)
            await asyncio.wait_for(sending_audio, 1)
            self.assertIn('realtimeInput', self.socket.to_server[1])
            await self.provider.close()

    async def assert_connect_fails_and_closes(self, error_type):
        with self.connect_patch():
            with self.assertRaises(error_type):
                await self.provider.connect()
        self.assertTrue(self.socket.closed)
        self.assertIsNone(self.provider.ws)

    async def test_setup_timeout_closes_socket(self):
        self.provider.SETUP_TIMEOUT = 0.01
        await self.assert_connect_fails_and_closes(TimeoutError)

    async def test_setup_rejection_closes_socket_instead_of_starting_audio(self):
        self.socket.deliver({'error': {'message': 'synthetic rejection'}})
        await self.assert_connect_fails_and_closes(RuntimeError)


if __name__ == '__main__':
    unittest.main()
