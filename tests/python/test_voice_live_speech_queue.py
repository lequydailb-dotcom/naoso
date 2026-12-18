"""ChatGPT Live reads tool results ONE AT A TIME. No network, no real Codex.

    python tests/run.py voice_live_speech_queue

The bug (desktop, single tab): two answers that arrived back to back were spoken over each other
and mixed together. Measured against Codex: when a second result is pushed (`appendSpeech`) while
the model is still talking, the model MERGES both into one spoken turn. The follow-up sentence runs
after the first job, so the second result tends to arrive exactly while the first is being read.
What this file pins down:
  - model silent: the result is read straight away;
  - model talking (filler, its own answer, or an earlier readback): the result waits for that turn;
  - a result was just pushed and the model has not started speaking yet: the next one still waits
    (a grace window);
  - never stuck: past the ceiling it reads anyway, and send_tool_result never blocks the route;
  - hanging up throws away whatever readback is still queued.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import time
import unittest

import voice_live

APPEND_SPEECH = 'thread/realtime/appendSpeech'
TRANSCRIPT_DELTA = 'thread/realtime/transcript/delta'
TRANSCRIPT_DONE = 'thread/realtime/transcript/done'


class FakeServer:
    """Stands in for the Codex app server: records requests and lets a test push events."""

    THREAD_ID = 'th-1'
    CANNED_REPLIES = {'thread/start': {'thread': {'id': THREAD_ID}}}

    def __init__(self):
        self.request_log = []
        self.inbox = None

    async def request(self, method, params=None, timeout=30.0):
        self.request_log.append((time.monotonic(), method, params or {}))
        return self.CANNED_REPLIES.get(method, {})

    def subscribe(self, thread_id):
        self.inbox = asyncio.Queue()
        return self.inbox

    def unsubscribe(self, thread_id):
        """Nothing to release: the inbox is dropped with the fake."""

    def push(self, method, **params):
        params.setdefault('threadId', self.THREAD_ID)
        self.inbox.put_nowait({'method': method, 'params': params})

    def spoken(self):
        """Texts handed to the model for reading aloud, in order."""
        return [params['text'] for _, method, params in self.request_log if method == APPEND_SPEECH]


# Short timings keep the suite fast; their relative order matches production.
FAST_SPEECH_TIMINGS = {
    'SPEECH_START_GRACE': 0.3,
    'SPEECH_GAP': 0.05,
    'SPEECH_WAIT_MAX': 2.0,
    'SPEECH_STALL': 1.0,
}


class SpeechQueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fake_server = FakeServer()
        self.fake = fake_server

        async def server_getter():
            return fake_server

        self.prov = voice_live.ChatGPTLive(app_server_getter=server_getter)
        for setting, seconds in FAST_SPEECH_TIMINGS.items():
            setattr(self.prov, setting, seconds)
        await self.prov.connect()
        self.events = []
        self.reader = asyncio.ensure_future(self.collect_events())

    async def collect_events(self):
        async for event in self.prov.events():
            self.events.append(event)

    async def asyncTearDown(self):
        await self.prov.close()
        self.reader.cancel()

    async def until(self, condition, timeout=2.0):
        """Poll `condition` every 10 ms; give its final answer once `timeout` runs out."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return True
            await asyncio.sleep(0.01)
        return condition()

    def spoken_is(self, expected):
        return lambda: self.fake.spoken() == expected

    def model_says(self, delta):
        self.fake.push(TRANSCRIPT_DELTA, role='assistant', delta=delta)

    def model_finishes(self, text='x'):
        self.fake.push(TRANSCRIPT_DONE, role='assistant', text=text)

    async def send_result_quickly(self, call_id, text, message):
        """Hand over a tool result and assert the call returned without waiting on speech."""
        started = time.monotonic()
        await self.prov.send_tool_result(call_id, 'ask_naota', text)
        self.assertLess(time.monotonic() - started, 0.1, message)

    async def test_idle_model_reads_at_once(self):
        result = 'Doanh thu hôm nay 12 triệu.'
        await self.send_result_quickly('h1', result, 'send_tool_result must not block the route')
        self.assertTrue(await self.until(self.spoken_is([result]), 0.3))

    async def test_second_result_waits_for_the_current_readback(self):
        await self.prov.send_tool_result('h1', 'ask_naota', 'Kết quả một.')
        self.assertTrue(await self.until(lambda: len(self.fake.spoken()) == 1))
        self.model_says(' Dạ, kết quả một')  # the model starts reading the first result
        await asyncio.sleep(0.05)
        await self.send_result_quickly(
            'h2', 'Kết quả hai.', 'send_tool_result must not block the route mid-readback'
        )
        await asyncio.sleep(0.5)
        self.assertEqual(
            self.fake.spoken(), ['Kết quả một.'], 'result two has to wait while one is read'
        )
        self.model_finishes(' Dạ, kết quả một.')
        self.assertTrue(
            await self.until(self.spoken_is(['Kết quả một.', 'Kết quả hai.'])),
            'result two is read once the earlier turn is finished',
        )

    async def test_waits_while_the_model_answers_the_user(self):
        self.model_says(' Dạ, để em kiểm tra luôn ạ')  # the model's own reply, not finished yet
        await asyncio.sleep(0.05)
        await self.prov.send_tool_result('h1', 'ask_naota', 'Kết quả.')
        await asyncio.sleep(0.3)
        self.assertEqual(self.fake.spoken(), [], 'do not cut into a sentence the model is saying')
        self.model_finishes()
        self.assertTrue(await self.until(self.spoken_is(['Kết quả.'])))

    async def test_grace_after_push_before_the_model_starts(self):
        await self.prov.send_tool_result('h1', 'ask_naota', 'Một.')
        await self.prov.send_tool_result('h2', 'ask_naota', 'Hai.')
        await asyncio.sleep(0.1)
        self.assertEqual(
            self.fake.spoken(),
            ['Một.'],
            'result two is held back until the model has had a chance to voice result one',
        )
        self.assertTrue(
            await self.until(self.spoken_is(['Một.', 'Hai.']), 1.0),
            'if the model stays quiet past the grace window, reading continues',
        )

    async def test_interrupted_turn_without_done_does_not_block(self):
        self.model_says(' Dạ kết quả một')  # user barged in: the model goes quiet with no done
        await self.prov.send_tool_result('h1', 'ask_naota', 'Kết quả hai.')
        await asyncio.sleep(0.5)
        self.assertEqual(self.fake.spoken(), [], 'still inside the window where it may be talking')
        self.assertTrue(
            await self.until(self.spoken_is(['Kết quả hai.']), 1.5),
            'no new words for a while means the model is silent, so reading resumes',
        )

    async def test_never_stuck(self):
        self.prov.SPEECH_STALL = 60.0  # leave SPEECH_WAIT_MAX as the only way out
        self.model_says(' Dạ')  # a turn whose done frame never arrives (lost frame)
        await self.prov.send_tool_result('h1', 'ask_naota', 'Kết quả.')
        await asyncio.sleep(0.3)
        self.assertEqual(self.fake.spoken(), [])
        self.assertTrue(
            await self.until(self.spoken_is(['Kết quả.']), 3.0),
            'past the ceiling the result is read regardless',
        )

    async def test_hang_up_drops_pending_speech(self):
        self.model_says(' Dạ đang đọc')
        await self.prov.send_tool_result('h1', 'ask_naota', 'Kết quả.')
        await self.prov.close()
        await asyncio.sleep(0.5)
        self.assertEqual(self.fake.spoken(), [], 'after hanging up nothing more is read')


if __name__ == '__main__':
    unittest.main()
