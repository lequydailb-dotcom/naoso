"""ChatGPT Live keeps answering while the main brain works on a long job. Offline.

    python tests/run.py voice_live_progress

From a call log: while Naota spent minutes writing a spec, every question the user asked ("is it
done yet?", "can you hear me?", "read me the titles") got the same stalling filler ("I'm on it").
A question asked at 17:45 was answered at 17:56. The cause: every `ask_naota` handoff in a call
waited on ONE lock, so a follow-up could not start until the long job was over, after which the
queued follow-ups ran one at a time and their stale answers were read out all at once.

What this file pins down:
  - a progress question during a job is answered immediately from the real state (what is running,
    for how long, at which step) and never reaches the brain;
  - a genuinely new request runs next to the running one instead of waiting behind it;
  - a long job makes Naota speak up unprompted, only while nobody is talking, and that status line
    is neither a chat bubble nor part of the saved history;
  - a status line still waiting when the real result lands is dropped, so it is never read out
    after the answer it stood in for.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import time
import unittest

import voice_live
from _live_route import LiveRouteMixin
from test_voice_live_speech_queue import FakeServer

# Real questions from the owner's call, exactly as speech-to-text produced them.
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
# Requests that only sound similar: treating one as a progress question would drop the request.
REAL_REQUESTS = (
    'Doanh thu hôm nay là bao nhiêu',
    'Thêm cả số đơn huỷ nữa',
    'Anh chưa xong bài slide, em giúp anh phần mở đầu với',
    'Mở trang việc đi',
    'Ước lượng doanh thu tháng này giúp anh',
    'Ok, xong thì báo anh nhé',
    'Kiểm tra lịch tuần này rồi nhắn cho chị Lan xem anh còn rảnh buổi nào xong chưa thì báo lại luôn nhé',
    'Send the report to Lan',
)
SPEC_JOB = 'Viết spec slide HTML'
DELTA = 'thread/realtime/transcript/delta'
DONE = 'thread/realtime/transcript/done'


def ask_naota(call_id, request):
    """The model's tool call handing `request` to the main brain."""
    return {'type': 'tool_call', 'id': call_id, 'name': 'ask_naota', 'args': {'request': request}}


def model_transcript(text):
    return {'type': 'transcript', 'role': 'assistant', 'text': text, 'final': False}


def assistant_lines(frames):
    return [f['text'] for f in frames if f['type'] == 'transcript' and f.get('role') == 'assistant']


def turn_closed(harness):
    return any(f['type'] == 'turn_done' for f in harness.frames)


class ProgressQuestionTests(unittest.TestCase):
    def test_owner_progress_questions_are_recognised(self):
        for text in PROGRESS_QUESTIONS:
            self.assertTrue(voice_live.is_progress_question(text), text)

    def test_requests_are_not_mistaken_for_progress_questions(self):
        for text in REAL_REQUESTS + ('', '   '):
            self.assertFalse(voice_live.is_progress_question(text), text)


def job(request, started, step=''):
    return {'request': request, 'started': started, 'step': step}


class StatusLineTests(unittest.TestCase):
    def test_one_job_names_the_work_the_time_and_the_step(self):
        running = job(
            'Viết spec slide HTML cho buổi học Naota', 100.0, '⚙ Đang dùng công cụ: Write'
        )
        text = voice_live.status_line([running], now=350.0)  # 250 s, roughly 4 minutes
        self.assertIn(SPEC_JOB, text)
        self.assertIn('4', text)
        self.assertIn('Write', text)
        self.assertNotIn('⚙', text, 'the step is read aloud, so no symbols')

    def test_a_short_wait_is_told_in_seconds_and_a_missing_step_is_skipped(self):
        text = voice_live.status_line([job('Doanh thu hôm nay', 10.0)], now=55.0)
        self.assertIn('45', text)
        self.assertNotIn('Đang dùng công cụ', text)

    def test_several_jobs_are_counted_and_the_oldest_sets_the_time(self):
        jobs = [job('Làm slide', 0.0), job('Tính doanh thu', 200.0)]
        text = voice_live.status_line(jobs, now=300.0)
        self.assertIn('2', text)
        self.assertIn('5', text, 'the oldest job has been running 300 s, i.e. 5 minutes')
        self.assertIn('Làm slide', text)
        self.assertIn('Tính doanh thu', text)

    def test_a_long_request_is_shortened_not_read_in_full(self):
        wordy = job('Viết ' + 'rất dài ' * 80, 0.0)
        self.assertLess(len(voice_live.status_line([wordy], now=30.0)), 400)

    def test_parallel_request_carries_the_running_work_and_the_noop_way_out(self):
        text = voice_live.parallel_request([SPEC_JOB], 'Thêm câu hỏi tự nhận thức')
        self.assertIn(SPEC_JOB, text)
        self.assertIn('Thêm câu hỏi tự nhận thức', text)
        self.assertIn(voice_live.FOLLOWUP_NOOP, text)
        self.assertIn('SONG SONG', text, 'the brain must know the other job is NOT finished')


class StatusSpeechTests(unittest.IsolatedAsyncioTestCase):
    """ChatGPTLive.say_status: a spoken line that gives way to real results."""

    async def asyncSetUp(self):
        fake_server = FakeServer()
        self.fake = fake_server

        async def server_getter():
            return fake_server

        self.prov = voice_live.ChatGPTLive(app_server_getter=server_getter)
        self.prov.SPEECH_START_GRACE = 0.3
        self.prov.SPEECH_GAP = 0.05
        self.prov.SPEECH_WAIT_MAX = 2.0
        self.prov.SPEECH_STALL = 1.0
        await self.prov.connect()
        self.reader = asyncio.ensure_future(self.discard_events())

    async def discard_events(self):
        async for _ in self.prov.events():
            pass

    async def asyncTearDown(self):
        await self.prov.close()
        self.reader.cancel()

    async def until(self, condition, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return True
            await asyncio.sleep(0.01)
        return condition()

    async def test_status_is_spoken_when_the_model_is_idle(self):
        self.assertTrue(await self.prov.say_status('Em vẫn đang làm.'))
        self.assertTrue(await self.until(lambda: self.fake.spoken() == ['Em vẫn đang làm.']))

    async def test_a_status_still_queued_is_dropped_when_the_real_result_arrives(self):
        answer = 'Xong rồi anh, có 24 slide.'
        self.fake.push(DELTA, role='assistant', delta=' Dạ, để em')
        await asyncio.sleep(0.05)  # the model is mid-sentence, so the status must wait
        await self.prov.say_status('Em vẫn đang làm, được 2 phút.')
        await self.prov.send_tool_result('h1', 'ask_naota', answer)
        self.fake.push(DONE, role='assistant', text='x')
        self.assertTrue(await self.until(lambda: self.fake.spoken() == [answer]))
        await asyncio.sleep(0.3)
        self.assertEqual(
            self.fake.spoken(),
            [answer],
            "an outdated 'still working' line must never come after the answer",
        )

    async def test_not_quiet_while_the_user_is_mid_sentence_or_the_model_is_talking(self):
        self.assertTrue(self.prov.is_quiet())
        self.fake.push(DELTA, role='user', delta='Em xong chỗ')
        await asyncio.sleep(0.05)
        self.assertFalse(self.prov.is_quiet(), 'the user is talking')
        self.fake.push(DONE, role='user', text='Em xong chỗ đấy chưa')
        await asyncio.sleep(0.05)
        self.fake.push(DELTA, role='assistant', delta=' Dạ')
        await asyncio.sleep(0.05)
        self.assertFalse(self.prov.is_quiet(), 'the model is talking')

    async def test_no_status_after_hang_up(self):
        await self.prov.close()
        self.assertFalse(await self.prov.say_status('Em vẫn đang làm.'))
        await asyncio.sleep(0.2)
        self.assertEqual(self.fake.spoken(), [])


class LiveRouteProgressTests(LiveRouteMixin, unittest.IsolatedAsyncioTestCase):
    async def start_spec_job(self, prov, harness, request=SPEC_JOB, label='first job running'):
        await prov.q.put(ask_naota('h1', request))
        await harness.until(lambda: len(harness.asks) == 1, label)

    async def test_progress_question_is_answered_from_state_and_never_reaches_the_brain(self):
        async def script(prov, harness):
            await self.start_spec_job(prov, harness, 'Viết spec slide HTML cho buổi học Naota')
            await prov.q.put(ask_naota('h2', 'Vẫn chưa xong à'))
            await harness.until(lambda: len(prov.status_calls) == 1, 'status spoken')
            await asyncio.sleep(0.05)
            self.assertEqual(
                len(harness.asks), 1, 'a progress question must not start a second brain run'
            )
            harness.release(0)
            await harness.until(lambda: len(prov.results) == 1, 'result of the first job')

        prov, frames, asks, saved = await self.run_route(script, ['Xong, file ở exports.'])
        self.assertIn(SPEC_JOB, prov.status_calls[0], 'the status names the work in progress')
        self.assertEqual(
            [call_id for call_id, _ in prov.results], ['h1'], 'only the real job returns a result'
        )
        self.assertEqual(
            sum(f['type'] == 'tool_result' for f in frames), 1, 'one bubble: the real result'
        )
        self.assertEqual(
            [m['content'] for m in saved if m['role'] == 'assistant'],
            ['Xong, file ở exports.'],
            'answering a progress question adds no history entry of its own',
        )

    async def test_the_models_own_filler_after_a_progress_question_is_not_swallowed(self):
        # Each handoff makes the model say its own filler ("Dạ, đợi em xem ạ"), which arrives just
        # after the handoff and before the status line is read. Had the route flagged the NEXT
        # model turn as a hidden read-back at that point, it would hide the filler and show the
        # status instead.
        async def script(prov, harness):
            await self.start_spec_job(prov, harness)
            await prov.q.put(ask_naota('h2', 'Vẫn chưa xong à'))
            await harness.until(lambda: len(prov.status_calls) == 1, 'status handed to the model')
            await prov.q.put(model_transcript('Dạ, đợi em xem ạ.'))
            await prov.q.put({'type': 'turn_done'})
            await harness.until(lambda: turn_closed(harness), 'filler turn closed')

        prov, frames, asks, saved = await self.run_route(script, ['x'])
        self.assertEqual(
            assistant_lines(frames), ['Dạ, đợi em xem ạ.'], "the model's own words show as usual"
        )

    async def test_the_current_step_is_part_of_the_status(self):
        async def script(prov, harness):
            await prov.q.put(ask_naota('h1', SPEC_JOB))
            await harness.until(
                lambda: len(harness.asks) == 1 and harness.progress.get(0), 'first job running'
            )
            await harness.progress[0]('⚙ Đang dùng công cụ: Write')
            await prov.q.put(ask_naota('h2', 'Tiến độ đến đâu rồi'))
            await harness.until(lambda: len(prov.status_calls) == 1, 'status spoken')

        prov, *_ = await self.run_route(script, ['x'])
        self.assertIn('Write', prov.status_calls[0])

    async def test_a_new_request_runs_alongside_the_running_job(self):
        async def script(prov, harness):
            await self.start_spec_job(prov, harness)
            await prov.q.put(ask_naota('h2', 'Doanh thu hôm nay là bao nhiêu'))
            await harness.until(
                lambda: len(harness.asks) == 2, 'second job started WITHOUT waiting for the first'
            )
            harness.release(1)  # the short job ends first and is read out first
            await harness.until(lambda: len(prov.results) == 1, 'short job result')
            self.assertEqual(prov.results[0][0], 'h2')
            harness.release(0)
            await harness.until(lambda: len(prov.results) == 2, 'long job result')

        prov, frames, asks, saved = await self.run_route(
            script, ['Đã viết xong spec.', 'Doanh thu 12 triệu.']
        )
        self.assertIn(SPEC_JOB, asks[1], 'the second job is told what is already running')
        self.assertIn('Doanh thu hôm nay là bao nhiêu', asks[1])
        self.assertEqual(
            [call_id for call_id, _ in prov.results],
            ['h2', 'h1'],
            'each result returns to the handoff it belongs to',
        )
        self.assertEqual(
            [f['text'] for f in frames if f['type'] == 'tool_result'],
            ['Doanh thu 12 triệu.', 'Đã viết xong spec.'],
        )

    async def test_parallel_jobs_do_not_share_one_engine_session(self):
        async def script(prov, harness):
            await self.start_spec_job(prov, harness, label='first job')
            await prov.q.put(ask_naota('h2', 'Doanh thu hôm nay là bao nhiêu'))
            await harness.until(lambda: len(harness.asks) == 2, 'second job')
            # A shared engine key means a shared engine thread: the second job would then queue
            # behind the first inside the engine, the very wait this change removes.
            self.assertNotEqual(harness.keys[0], harness.keys[1])
            self.assertTrue(harness.keys[1], 'the parallel job gets a key of its own')

        await self.run_route(script, ['a', 'b'])

    async def test_acknowledgements_are_still_dropped_while_a_job_runs(self):
        async def script(prov, harness):
            await self.start_spec_job(prov, harness, label='first job')
            await prov.q.put(ask_naota('h2', 'Ok, xong thì báo anh nhé'))
            await harness.until(lambda: len(prov.acks) == 1, 'acknowledgement closed')
            await asyncio.sleep(0.05)
            self.assertEqual(
                len(harness.asks), 1, "a bare 'ok, tell me when done' is not a new job"
            )

        await self.run_route(script, ['x'])

    async def test_without_a_status_voice_the_answer_goes_back_as_the_tool_reply(self):
        async def script(prov, harness):
            await self.start_spec_job(prov, harness, label='first job')
            await prov.q.put(ask_naota('h2', 'Xong chưa em'))
            await harness.until(lambda: len(prov.acks) == 1, 'status returned as the tool reply')

        prov, *_ = await self.run_route(script, ['x'], status_supported=False)
        call_id, text = prov.acks[0]
        self.assertEqual(call_id, 'h2')
        self.assertIn(
            SPEC_JOB, text, 'providers that cannot speak a status answer through the tool reply'
        )


class LiveRouteHeartbeatTests(LiveRouteMixin, unittest.IsolatedAsyncioTestCase):
    QUICK_HEARTBEAT = dict(STATUS_FIRST_S=0.05, STATUS_EVERY_S=0.15, STATUS_TICK_S=0.01)

    async def _long_job(self, continue_script, **kw):
        """Start one long spec job, then hand over to `continue_script`."""

        async def script(prov, harness):
            await prov.q.put(ask_naota('h1', SPEC_JOB))
            await harness.until(lambda: len(harness.asks) == 1, 'job running')
            await continue_script(prov, harness)

        return await self.run_route(script, ['Xong.'], live_overrides=self.QUICK_HEARTBEAT, **kw)

    async def test_a_long_job_speaks_up_repeatedly(self):
        async def wait_for_two_lines(prov, harness):
            await harness.until(lambda: len(prov.status_calls) >= 2, 'two unprompted status lines')

        prov, *_ = await self._long_job(wait_for_two_lines)
        self.assertTrue(all(SPEC_JOB in line for line in prov.status_calls))

    async def test_it_stays_quiet_while_somebody_is_talking(self):
        async def talk_then_go_quiet(prov, harness):
            prov.quiet = False
            await asyncio.sleep(0.4)
            self.assertEqual(prov.status_calls, [], 'never talk over the user or the model')
            prov.quiet = True
            await harness.until(
                lambda: len(prov.status_calls) >= 1, 'speaks once it is quiet again'
            )

        await self._long_job(talk_then_go_quiet)

    async def test_it_stops_when_the_job_ends(self):
        async def finish_job(prov, harness):
            await harness.until(lambda: len(prov.status_calls) >= 1, 'first status line')
            harness.release(0)
            await harness.until(lambda: len(prov.results) == 1, 'job result')
            lines_so_far = len(prov.status_calls)
            await asyncio.sleep(0.4)
            self.assertEqual(
                len(prov.status_calls), lines_so_far, 'no status line for a job that is over'
            )

        await self._long_job(finish_job)

    async def test_providers_that_cannot_speak_a_status_get_nothing_unprompted(self):
        async def just_wait(prov, harness):
            await asyncio.sleep(0.4)
            self.assertEqual(prov.acks, [], 'no unprompted tool replies')

        await self._long_job(just_wait, status_supported=False)

    async def test_the_model_reading_a_status_line_is_not_a_bubble_or_history(self):
        async def model_reads_status(prov, harness):
            await harness.until(
                lambda: len(prov.status_calls) == 1, 'status line handed to the model'
            )
            # The model now reads it aloud; that turn has to stay out of the chat.
            await prov.q.put(model_transcript('Em vẫn đang viết spec.'))
            await prov.q.put({'type': 'turn_done'})
            await harness.until(lambda: turn_closed(harness), 'turn closed')

        prov, frames, asks, saved = await self._long_job(model_reads_status)
        self.assertEqual(assistant_lines(frames), [], 'the spoken status is not a chat bubble')
        self.assertFalse(
            any('vẫn đang viết spec' in m['content'] for m in saved), 'and not in the history'
        )


if __name__ == '__main__':
    unittest.main()
