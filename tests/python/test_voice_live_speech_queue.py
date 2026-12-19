"""ChatGPT Live speaks tool results one after another, never two at once. Offline, no Codex.

    python tests/run.py voice_live_speech_queue

The bug (desktop, one tab): two answers that came in close together were read over each other
and blended. Tested against Codex: pushing a second result with appendSpeech while the model is
still talking makes the model MERGE both into one spoken turn. The follow-up sentence runs after
the first job, so result two tends to land right while result one is being read. Covered here:
  - the model is quiet: the result is read immediately;
  - the model is talking (filler, its own reply, an earlier readback): the result waits its turn;
  - a result was just pushed and the model has not begun speaking: the next one still waits for a
    short grace period;
  - nothing hangs: past the ceiling it reads anyway, and send_tool_result never stalls the route;
  - hanging up discards any readback still in the queue.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import time
import unittest

import voice_live

APPEND_SPEECH = 'thread/realtime/appendSpeech'
TRANSCRIPT_DELTA = 'thread/realtime/transcript/delta'
TRANSCRIPT_DONE = 'thread/realtime/transcript/done'
THREAD = 'th-1'

# Scaled-down timings so the file runs quickly; they keep the same order as the real ones.
QUICK_TIMINGS = (
    ('SPEECH_START_GRACE', 0.3),
    ('SPEECH_GAP', 0.05),
    ('SPEECH_WAIT_MAX', 2.0),
    ('SPEECH_STALL', 1.0),
)


class FakeServer:
    """A Codex app-server double: logs every request and lets the test emit thread events."""

    def __init__(self):
        self.calls = []
        self.events = None

    async def request(self, method, params=None, timeout=30.0):
        self.calls.append((time.monotonic(), method, params or {}))
        if method == 'thread/start':
            return {'thread': {'id': THREAD}}
        return {}

    def subscribe(self, thread_id):
        self.events = asyncio.Queue()
        return self.events

    def unsubscribe(self, thread_id):
        """The queue just goes away with this object, nothing to free."""

    def push(self, method, **params):
        params.setdefault('threadId', THREAD)
        self.events.put_nowait({'method': method, 'params': params})

    def spoken(self):
        """Every text given to the model to speak, oldest first."""
        return [params['text'] for _, method, params in self.calls if method == APPEND_SPEECH]


async def wait_for(condition, timeout=2.0):
    """Check `condition` every 10 ms until it holds or time runs out; return the last answer."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        await asyncio.sleep(0.01)
    return condition()


class SpeechQueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        server = FakeServer()
        self.server = server

        async def get_server():
            return server

        self.live = voice_live.ChatGPTLive(app_server_getter=get_server)
        for name, seconds in QUICK_TIMINGS:
            setattr(self.live, name, seconds)
        await self.live.connect()
        self.seen = []
        self.drain = asyncio.ensure_future(self.drain_events())

    async def drain_events(self):
        async for event in self.live.events():
            self.seen.append(event)

    async def asyncTearDown(self):
        await self.live.close()
        self.drain.cancel()

    def spoken_now(self, expected):
        return lambda: self.server.spoken() == expected

    def assistant_partial(self, delta):
        self.server.push(TRANSCRIPT_DELTA, role='assistant', delta=delta)

    def assistant_done(self, text='x'):
        self.server.push(TRANSCRIPT_DONE, role='assistant', text=text)

    async def hand_result(self, call_id, text):
        await self.live.send_tool_result(call_id, 'ask_naota', text)

    async def hand_result_fast(self, call_id, text, message):
        """Give a tool result and check the call came back without waiting for speech."""
        began = time.monotonic()
        await self.hand_result(call_id, text)
        self.assertLess(time.monotonic() - began, 0.1, message)

    async def test_idle_model_reads_at_once(self):
        answer = 'Doanh thu hôm nay 12 triệu.'
        await self.hand_result_fast('h1', answer, 'send_tool_result must not block the route')
        self.assertTrue(await wait_for(self.spoken_now([answer]), 0.3))

    async def test_second_result_waits_for_the_current_readback(self):
        first, second = 'Kết quả một.', 'Kết quả hai.'
        await self.hand_result('h1', first)
        self.assertTrue(await wait_for(lambda: len(self.server.spoken()) == 1))
        self.assistant_partial(' Dạ, kết quả một')  # the model has begun reading result one
        await asyncio.sleep(0.05)
        await self.hand_result_fast(
            'h2', second, 'send_tool_result must not block the route mid-readback'
        )
        await asyncio.sleep(0.5)
        self.assertEqual(self.server.spoken(), [first], 'result two has to wait while one is read')
        self.assistant_done(' Dạ, kết quả một.')
        self.assertTrue(
            await wait_for(self.spoken_now([first, second])),
            'result two is read once the earlier turn is finished',
        )

    async def test_waits_while_the_model_answers_the_user(self):
        self.assistant_partial(' Dạ, để em kiểm tra luôn ạ')  # its own reply, still going
        await asyncio.sleep(0.05)
        await self.hand_result('h1', 'Kết quả.')
        await asyncio.sleep(0.3)
        self.assertEqual(self.server.spoken(), [], 'do not cut into a sentence the model is saying')
        self.assistant_done()
        self.assertTrue(await wait_for(self.spoken_now(['Kết quả.'])))

    async def test_grace_after_push_before_the_model_starts(self):
        await self.hand_result('h1', 'Một.')
        await self.hand_result('h2', 'Hai.')
        await asyncio.sleep(0.1)
        self.assertEqual(
            self.server.spoken(),
            ['Một.'],
            'result two is held back until the model has had a chance to voice result one',
        )
        self.assertTrue(
            await wait_for(self.spoken_now(['Một.', 'Hai.']), 1.0),
            'if the model stays quiet past the grace window, reading continues',
        )

    async def test_interrupted_turn_without_done_does_not_block(self):
        self.assistant_partial(' Dạ kết quả một')  # the user cut in, so no done frame follows
        await self.hand_result('h1', 'Kết quả hai.')
        await asyncio.sleep(0.5)
        self.assertEqual(
            self.server.spoken(), [], 'still inside the window where it may be talking'
        )
        self.assertTrue(
            await wait_for(self.spoken_now(['Kết quả hai.']), 1.5),
            'no new words for a while means the model is silent, so reading resumes',
        )

    async def test_never_stuck(self):
        self.live.SPEECH_STALL = 60.0  # only SPEECH_WAIT_MAX can release the result now
        self.assistant_partial(' Dạ')  # a turn whose done frame got lost
        await self.hand_result('h1', 'Kết quả.')
        await asyncio.sleep(0.3)
        self.assertEqual(self.server.spoken(), [])
        self.assertTrue(
            await wait_for(self.spoken_now(['Kết quả.']), 3.0),
            'past the ceiling the result is read regardless',
        )

    async def test_hang_up_drops_pending_speech(self):
        self.assistant_partial(' Dạ đang đọc')
        await self.hand_result('h1', 'Kết quả.')
        await self.live.close()
        await asyncio.sleep(0.5)
        self.assertEqual(self.server.spoken(), [], 'after hanging up nothing more is read')


if __name__ == '__main__':
    unittest.main()
