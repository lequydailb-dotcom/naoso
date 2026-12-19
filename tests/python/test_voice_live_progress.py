"""ChatGPT Live keeps talking with the user while the main brain runs a long job. Offline.

    python tests/run.py voice_live_progress

Taken from a call log: while Naota spent minutes writing a spec, every question ("done yet?",
"can you hear me?", "read me the titles") got the same stalling filler ("I'm on it"). A question
asked at 17:45 was answered at 17:56. Why: every `ask_naota` handoff in a call waited on ONE
lock, so no follow-up could start until the long job finished; then the queued follow-ups ran
one after another and their stale answers were read out in a burst.

Pinned here:
  - a progress question during a job is answered at once from the real state (what runs, for how
    long, at which step) and never reaches the brain;
  - a genuinely new request runs beside the current one instead of queueing behind it;
  - a long job makes Naota speak up by itself, only while nobody is talking, and that status
    line is neither a chat bubble nor saved history;
  - a status line still waiting when the real result arrives is thrown away, so it is never
    read after the answer it was covering for.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import time
import unittest

import voice_live
from _live_route import LiveRouteMixin
from test_voice_live_speech_queue import FakeServer

# Questions the owner really asked on a call, as speech-to-text wrote them.
PROGRESS_QUESTIONS = (
    'Tiến độ spec đến đâu rồi? Thông báo lại giúp anh nhé',
    'Vẫn chưa xong à',
    'Em xong chỗ đấy chưa',
    'Vẫn đang làm spec chi tiết đúng không',
    'Mình đang làm nhiệm vụ nào? Nghe xem nào',
    'Bao nhiêu lâu thì hoàn thiện ấy',
    'Có nghe thấy tiếng anh nói không',
    'Xong chưa em',
    'Are you done yet?',
    'Can you hear me?',
)
# Look-alike requests; reading any of them as a progress question would lose the request.
REAL_REQUESTS = (
    'Doanh thu hôm nay là bao nhiêu',
    'Thêm cả số đơn huỷ nữa',
    'Anh chưa xong bài slide, em giúp anh phần mở đầu với',
    'Mở trang việc đi',
    'Ước lượng doanh thu tháng này giúp anh',
    'Ok, xong thì báo anh nhé',
    'Kiểm tra lịch tuần này rồi nhắn cho chị Lan xem anh còn rảnh buổi nào'
    ' xong chưa thì báo lại luôn nhé',
    'Send the report to Lan',
)
SPEC_JOB = 'Viết spec slide HTML'
REVENUE_QUESTION = 'Doanh thu hôm nay là bao nhiêu'
DELTA = 'thread/realtime/transcript/delta'
DONE = 'thread/realtime/transcript/done'
WRITE_STEP = '⚙ Đang dùng công cụ: Write'
TURN_DONE = {'type': 'turn_done'}


def ask_naota(call_id, request):
    """The tool call in which the Live model hands `request` to the main brain."""
    return {'type': 'tool_call', 'id': call_id, 'name': 'ask_naota', 'args': {'request': request}}


def model_transcript(text):
    return {'type': 'transcript', 'role': 'assistant', 'text': text, 'final': False}


def assistant_lines(frames):
    return [
        frame['text']
        for frame in frames
        if frame['type'] == 'transcript' and frame.get('role') == 'assistant'
    ]


def turn_closed(harness):
    return any(frame['type'] == 'turn_done' for frame in harness.frames)


def job(request, started, step=''):
    return {'request': request, 'started': started, 'step': step}


def call_ids(results):
    return [call_id for call_id, _ in results]


class ProgressQuestionTests(unittest.TestCase):
    def test_owner_progress_questions_are_recognised(self):
        for question in PROGRESS_QUESTIONS:
            self.assertTrue(voice_live.is_progress_question(question), question)

    def test_requests_are_not_mistaken_for_progress_questions(self):
        for request in REAL_REQUESTS + ('', '   '):
            self.assertFalse(voice_live.is_progress_question(request), request)


class StatusLineTests(unittest.TestCase):
    def test_one_job_names_the_work_the_time_and_the_step(self):
        spec = job('Viết spec slide HTML cho buổi học Naota', 100.0, WRITE_STEP)
        line = voice_live.status_line([spec], now=350.0)  # 250 s, about 4 minutes
        self.assertIn(SPEC_JOB, line)
        self.assertIn('4', line)
        self.assertIn('Write', line)
        self.assertNotIn('⚙', line, 'the step is read aloud, so no symbols')

    def test_a_short_wait_is_told_in_seconds_and_a_missing_step_is_skipped(self):
        line = voice_live.status_line([job('Doanh thu hôm nay', 10.0)], now=55.0)
        self.assertIn('45', line)
        self.assertNotIn('Đang dùng công cụ', line)

    def test_several_jobs_are_counted_and_the_oldest_sets_the_time(self):
        line = voice_live.status_line(
            [job('Làm slide', 0.0), job('Tính doanh thu', 200.0)], now=300.0
        )
        self.assertIn('2', line)
        self.assertIn('5', line, 'the oldest job has been running 300 s, i.e. 5 minutes')
        for request in ('Làm slide', 'Tính doanh thu'):
            self.assertIn(request, line)

    def test_a_long_request_is_shortened_not_read_in_full(self):
        rambling = job('Viết ' + 'rất dài ' * 80, 0.0)
        self.assertLess(len(voice_live.status_line([rambling], now=30.0)), 400)

    def test_parallel_request_carries_the_running_work_and_the_noop_way_out(self):
        extra = 'Thêm câu hỏi tự nhận thức'
        handoff = voice_live.parallel_request([SPEC_JOB], extra)
        self.assertIn(SPEC_JOB, handoff)
        self.assertIn(extra, handoff)
        self.assertIn(voice_live.FOLLOWUP_NOOP, handoff)
        self.assertIn('SONG SONG', handoff, 'the brain must know the other job is NOT finished')


class StatusSpeechTests(unittest.IsolatedAsyncioTestCase):
    """ChatGPTLive.say_status speaks a line that steps aside for real results."""

    async def asyncSetUp(self):
        server = FakeServer()
        self.server = server

        async def get_server():
            return server

        self.live = voice_live.ChatGPTLive(app_server_getter=get_server)
        self.live.SPEECH_START_GRACE = 0.3
        self.live.SPEECH_GAP = 0.05
        self.live.SPEECH_WAIT_MAX = 2.0
        self.live.SPEECH_STALL = 1.0
        await self.live.connect()
        self.drain = asyncio.ensure_future(self.ignore_events())

    async def ignore_events(self):
        async for _ in self.live.events():
            pass

    async def asyncTearDown(self):
        await self.live.close()
        self.drain.cancel()

    async def wait_for(self, condition, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return True
            await asyncio.sleep(0.01)
        return condition()

    async def test_status_is_spoken_when_the_model_is_idle(self):
        line = 'Em vẫn đang làm.'
        self.assertTrue(await self.live.say_status(line))
        self.assertTrue(await self.wait_for(lambda: self.server.spoken() == [line]))

    async def test_a_status_still_queued_is_dropped_when_the_real_result_arrives(self):
        answer = 'Xong rồi anh, có 24 slide.'
        self.server.push(DELTA, role='assistant', delta=' Dạ, để em')
        await asyncio.sleep(0.05)  # the model is in mid-sentence, so the status has to wait
        await self.live.say_status('Em vẫn đang làm, được 2 phút.')
        await self.live.send_tool_result('h1', 'ask_naota', answer)
        self.server.push(DONE, role='assistant', text='x')
        self.assertTrue(await self.wait_for(lambda: self.server.spoken() == [answer]))
        await asyncio.sleep(0.3)
        self.assertEqual(
            self.server.spoken(),
            [answer],
            "an outdated 'still working' line must never come after the answer",
        )

    async def test_not_quiet_while_the_user_is_mid_sentence_or_the_model_is_talking(self):
        self.assertTrue(self.live.is_quiet())
        self.server.push(DELTA, role='user', delta='Em xong chỗ')
        await asyncio.sleep(0.05)
        self.assertFalse(self.live.is_quiet(), 'the user is talking')
        self.server.push(DONE, role='user', text='Em xong chỗ đấy chưa')
        await asyncio.sleep(0.05)
        self.server.push(DELTA, role='assistant', delta=' Dạ')
        await asyncio.sleep(0.05)
        self.assertFalse(self.live.is_quiet(), 'the model is talking')

    async def test_no_status_after_hang_up(self):
        await self.live.close()
        self.assertFalse(await self.live.say_status('Em vẫn đang làm.'))
        await asyncio.sleep(0.2)
        self.assertEqual(self.server.spoken(), [])


class LiveRouteProgressTests(LiveRouteMixin, unittest.IsolatedAsyncioTestCase):
    async def start_spec_job(self, prov, harness, request=SPEC_JOB, label='first job running'):
        await prov.q.put(ask_naota('h1', request))
        await harness.until(lambda: len(harness.asks) == 1, label)

    async def ask_second(self, prov, request):
        await prov.q.put(ask_naota('h2', request))

    async def test_progress_question_is_answered_from_state_and_never_reaches_the_brain(self):
        async def script(prov, harness):
            await self.start_spec_job(prov, harness, 'Viết spec slide HTML cho buổi học Naota')
            await self.ask_second(prov, 'Vẫn chưa xong à')
            await harness.until(lambda: len(prov.status_calls) == 1, 'status spoken')
            await asyncio.sleep(0.05)
            self.assertEqual(
                len(harness.asks), 1, 'a progress question must not start a second brain run'
            )
            harness.release(0)
            await harness.until(lambda: len(prov.results) == 1, 'result of the first job')

        prov, frames, _asks, saved = await self.run_route(script, ['Xong, file ở exports.'])
        self.assertIn(SPEC_JOB, prov.status_calls[0], 'the status names the work in progress')
        self.assertEqual(call_ids(prov.results), ['h1'], 'only the real job returns a result')
        bubbles = sum(frame['type'] == 'tool_result' for frame in frames)
        self.assertEqual(bubbles, 1, 'one bubble: the real result')
        replies = [item['content'] for item in saved if item['role'] == 'assistant']
        self.assertEqual(
            replies,
            ['Xong, file ở exports.'],
            'answering a progress question adds no history entry of its own',
        )

    async def test_the_models_own_filler_after_a_progress_question_is_not_swallowed(self):
        # Every handoff makes the model say a filler of its own ("Dạ, đợi em xem ạ") that lands
        # right after the handoff and before the status line is read. If the route marked the
        # NEXT model turn as a hidden read-back there, it would hide the filler and show the
        # status in its place.
        async def script(prov, harness):
            await self.start_spec_job(prov, harness)
            await self.ask_second(prov, 'Vẫn chưa xong à')
            await harness.until(lambda: len(prov.status_calls) == 1, 'status handed to the model')
            await prov.q.put(model_transcript('Dạ, đợi em xem ạ.'))
            await prov.q.put(TURN_DONE)
            await harness.until(lambda: turn_closed(harness), 'filler turn closed')

        _prov, frames, _asks, _saved = await self.run_route(script, ['x'])
        self.assertEqual(
            assistant_lines(frames), ['Dạ, đợi em xem ạ.'], "the model's own words show as usual"
        )

    async def test_the_current_step_is_part_of_the_status(self):
        async def script(prov, harness):
            await prov.q.put(ask_naota('h1', SPEC_JOB))
            await harness.until(
                lambda: len(harness.asks) == 1 and harness.progress.get(0), 'first job running'
            )
            await harness.progress[0](WRITE_STEP)
            await self.ask_second(prov, 'Tiến độ đến đâu rồi')
            await harness.until(lambda: len(prov.status_calls) == 1, 'status spoken')

        prov, *_ = await self.run_route(script, ['x'])
        self.assertIn('Write', prov.status_calls[0])

    async def test_a_new_request_runs_alongside_the_running_job(self):
        async def script(prov, harness):
            await self.start_spec_job(prov, harness)
            await self.ask_second(prov, REVENUE_QUESTION)
            await harness.until(
                lambda: len(harness.asks) == 2, 'second job started WITHOUT waiting for the first'
            )
            harness.release(1)  # the quick job finishes first and is read first
            await harness.until(lambda: len(prov.results) == 1, 'short job result')
            self.assertEqual(prov.results[0][0], 'h2')
            harness.release(0)
            await harness.until(lambda: len(prov.results) == 2, 'long job result')

        prov, frames, asks, _saved = await self.run_route(
            script, ['Đã viết xong spec.', 'Doanh thu 12 triệu.']
        )
        self.assertIn(SPEC_JOB, asks[1], 'the second job is told what is already running')
        self.assertIn(REVENUE_QUESTION, asks[1])
        self.assertEqual(
            call_ids(prov.results), ['h2', 'h1'], 'each result returns to the handoff it belongs to'
        )
        self.assertEqual(
            [frame['text'] for frame in frames if frame['type'] == 'tool_result'],
            ['Doanh thu 12 triệu.', 'Đã viết xong spec.'],
        )

    async def test_parallel_jobs_do_not_share_one_engine_session(self):
        async def script(prov, harness):
            await self.start_spec_job(prov, harness, label='first job')
            await self.ask_second(prov, REVENUE_QUESTION)
            await harness.until(lambda: len(harness.asks) == 2, 'second job')
            # One engine key means one engine thread, and the second job would wait behind the
            # first inside the engine: exactly the wait this change takes away.
            self.assertNotEqual(harness.keys[0], harness.keys[1])
            self.assertTrue(harness.keys[1], 'the parallel job gets a key of its own')

        await self.run_route(script, ['a', 'b'])

    async def test_acknowledgements_are_still_dropped_while_a_job_runs(self):
        async def script(prov, harness):
            await self.start_spec_job(prov, harness, label='first job')
            await self.ask_second(prov, 'Ok, xong thì báo anh nhé')
            await harness.until(lambda: len(prov.acks) == 1, 'acknowledgement closed')
            await asyncio.sleep(0.05)
            self.assertEqual(
                len(harness.asks), 1, "a bare 'ok, tell me when done' is not a new job"
            )

        await self.run_route(script, ['x'])

    async def test_without_a_status_voice_the_answer_goes_back_as_the_tool_reply(self):
        async def script(prov, harness):
            await self.start_spec_job(prov, harness, label='first job')
            await self.ask_second(prov, 'Xong chưa em')
            await harness.until(lambda: len(prov.acks) == 1, 'status returned as the tool reply')

        prov, *_ = await self.run_route(script, ['x'], status_supported=False)
        replied_id, reply = prov.acks[0]
        self.assertEqual(replied_id, 'h2')
        self.assertIn(
            SPEC_JOB, reply, 'providers that cannot speak a status answer through the tool reply'
        )


class LiveRouteHeartbeatTests(LiveRouteMixin, unittest.IsolatedAsyncioTestCase):
    QUICK_HEARTBEAT = dict(STATUS_FIRST_S=0.05, STATUS_EVERY_S=0.15, STATUS_TICK_S=0.01)

    async def _long_job(self, continue_script, **kw):
        """Start one long spec job and then run `continue_script` against it."""

        async def script(prov, harness):
            await prov.q.put(ask_naota('h1', SPEC_JOB))
            await harness.until(lambda: len(harness.asks) == 1, 'job running')
            await continue_script(prov, harness)

        return await self.run_route(script, ['Xong.'], live_overrides=self.QUICK_HEARTBEAT, **kw)

    async def test_a_long_job_speaks_up_repeatedly(self):
        async def two_lines(prov, harness):
            await harness.until(lambda: len(prov.status_calls) >= 2, 'two unprompted status lines')

        prov, *_ = await self._long_job(two_lines)
        self.assertTrue(all(SPEC_JOB in line for line in prov.status_calls))

    async def test_it_stays_quiet_while_somebody_is_talking(self):
        async def busy_then_quiet(prov, harness):
            prov.quiet = False
            await asyncio.sleep(0.4)
            self.assertEqual(prov.status_calls, [], 'never talk over the user or the model')
            prov.quiet = True
            await harness.until(
                lambda: len(prov.status_calls) >= 1, 'speaks once it is quiet again'
            )

        await self._long_job(busy_then_quiet)

    async def test_it_stops_when_the_job_ends(self):
        async def end_the_job(prov, harness):
            await harness.until(lambda: len(prov.status_calls) >= 1, 'first status line')
            harness.release(0)
            await harness.until(lambda: len(prov.results) == 1, 'job result')
            spoken_so_far = len(prov.status_calls)
            await asyncio.sleep(0.4)
            self.assertEqual(
                len(prov.status_calls), spoken_so_far, 'no status line for a job that is over'
            )

        await self._long_job(end_the_job)

    async def test_providers_that_cannot_speak_a_status_get_nothing_unprompted(self):
        async def idle(prov, harness):
            await asyncio.sleep(0.4)
            self.assertEqual(prov.acks, [], 'no unprompted tool replies')

        await self._long_job(idle, status_supported=False)

    async def test_the_model_reading_a_status_line_is_not_a_bubble_or_history(self):
        async def read_status_aloud(prov, harness):
            await harness.until(
                lambda: len(prov.status_calls) == 1, 'status line handed to the model'
            )
            # The model now speaks the line; that turn must stay out of the chat.
            await prov.q.put(model_transcript('Em vẫn đang viết spec.'))
            await prov.q.put(TURN_DONE)
            await harness.until(lambda: turn_closed(harness), 'turn closed')

        _prov, frames, _asks, saved = await self._long_job(read_status_aloud)
        self.assertEqual(assistant_lines(frames), [], 'the spoken status is not a chat bubble')
        leaked = any('vẫn đang viết spec' in item['content'] for item in saved)
        self.assertFalse(leaked, 'and not in the history')


if __name__ == '__main__':
    unittest.main()
