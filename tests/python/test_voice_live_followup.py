"""ChatGPT Live must not answer the same work twice. No network and no real Codex.

Run it alone or through tests/run.py.

The bug this guards against was seen on the real dashboard. While Naota was still working, the
person added "Ok, xem xong kiểm tra xong thì báo anh nhé". The talking model treated that as a
second hand-off (Codex reads a mid-turn hand-off as a CHANGE OF COURSE for the running job), so
the main brain ran again, two result bubbles with different wording appeared, and the model's
spoken summary turned into a third bubble. The rules pinned here:
  - a follow-up that only acknowledges or asks to be told: no second brain run, no bubble;
  - a follow-up with a real request runs ALONGSIDE the running job (it used to wait for the first
    job, leaving the call silent for minutes) and gets that job as context; a NAOTA_NOOP answer
    makes no bubble and is not spoken;
  - the model reading a result aloud (the full bubble is already shown) is not a second bubble
    and is not saved to history;
  - what Naota says after the person speaks again shows up as usual.
Progress questions and the unprompted "still working" lines live in test_voice_live_progress.py.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import unittest

import voice_live
from _live_route import LiveRouteMixin

ACK_PHRASE = 'Ok, xem xong kiểm tra xong thì báo anh nhé'


def handoff(call_id, request):
    """A tool call from the talking model that hands a request to Naota."""
    return {'type': 'tool_call', 'id': call_id, 'name': 'ask_naota', 'args': {'request': request}}


def speech(role, text, final=False):
    return {'type': 'transcript', 'role': role, 'text': text, 'final': final}


def turn_done():
    return {'type': 'turn_done'}


def was_acked(provider, call_id):
    return any(acked_id == call_id for acked_id, _ in provider.acks)


def assistant_speech(frames):
    return [
        frame['text']
        for frame in frames
        if frame['type'] == 'transcript' and frame.get('role') == 'assistant'
    ]


def result_bubbles(frames):
    return [frame['text'] for frame in frames if frame['type'] == 'tool_result']


def answered_ids(provider):
    return [call_id for call_id, _ in provider.results]


class FollowupWordsTests(unittest.TestCase):
    def test_ack_words(self):
        acknowledgements = (
            ACK_PHRASE,
            'ok em',
            'Dạ được rồi, cảm ơn em nhé',
            'Xong thì báo anh nha',
            'ok Naota, làm luôn đi',
            'okay let me know when done',
        )
        new_requests = (
            '',
            'thêm cả số đơn huỷ nữa',
            'kiểm tra cả email nữa',
            'thôi không cần nữa',
            'à mà doanh thu tháng trước bao nhiêu',
            'Ok, xem lịch tuần này luôn',
        )
        for phrase in acknowledgements:
            self.assertTrue(voice_live.is_followup_ack(phrase), phrase)
        for phrase in new_requests:
            self.assertFalse(voice_live.is_followup_ack(phrase), phrase)

    def test_same_request(self):
        notes_request = (
            'Naota ơi, xem giúp anh trong Brain có những ghi chú nào, liệt kê 5 cái mới nhất'
        )
        same = voice_live.is_same_request
        self.assertTrue(same(notes_request, notes_request))
        self.assertTrue(same(notes_request, 'liệt kê 5 cái mới nhất'))
        self.assertFalse(
            same(notes_request, notes_request + ' và cả lịch tuần này'),
            'thêm ý mới thì không phải lặp',
        )
        self.assertFalse(same('xem anh', 'an'), 'khớp theo từ, không theo mảnh chữ')
        self.assertFalse(same('', 'xem lịch'))

    def test_noop_result(self):
        noop = voice_live.is_noop_result
        self.assertTrue(noop('NAOTA_NOOP'))
        self.assertTrue(noop('`NAOTA_NOOP`\n'))
        self.assertFalse(noop('Số đơn huỷ hôm nay là 3. ' * 10 + 'NAOTA_NOOP'))
        self.assertFalse(noop('Số đơn huỷ hôm nay là 3.'))

    def test_chatgpt_ack_is_silent_and_prompt_says_no_redelegation(self):
        self.assertIn('đang chờ', voice_live.CHATGPT_LIVE_PROMPT)
        chatgpt = voice_live.ChatGPTLive(app_server_getter=lambda: None)
        # With no app-server at all, sending the ack must still go through quietly.
        asyncio.run(chatgpt.send_tool_ack('h2', 'ask_naota', 'x'))


class LiveRouteFollowupTests(LiveRouteMixin, unittest.IsolatedAsyncioTestCase):
    async def test_ack_followup_runs_brain_once_and_readback_is_not_a_bubble(self):
        async def play(provider, harness):
            events = provider.q
            await events.put(handoff('h1', 'Kiểm tra số tiền trên TTS Dropship'))
            await harness.until(lambda: len(harness.asks) == 1, 'bộ não chạy việc đầu')
            await events.put(speech('user', ACK_PHRASE, final=True))
            await events.put(handoff('h2', ACK_PHRASE))
            await harness.until(lambda: was_acked(provider, 'h2'), 'xác nhận câu nói thêm')
            harness.release(0)
            await harness.until(lambda: len(provider.results) == 1, 'trả kết quả cho model')
            # The model reads the result back; that must not become a second bubble.
            await events.put(speech('assistant', 'Dạ em đọc được rồi anh. '))
            await events.put(speech('assistant', 'Hoa hồng là 21 triệu.'))
            await events.put(turn_done())
            # The person speaks again, so the reply after that shows as usual.
            await events.put(speech('user', 'Cảm ơn em', final=True))
            await events.put(speech('assistant', 'Dạ không có gì ạ.'))
            await events.put(turn_done())
            await harness.until(
                lambda: sum(frame['type'] == 'turn_done' for frame in harness.frames) == 2,
                'hai lượt xong',
            )

        brain_answer = '- Hoa hồng đã về: **21.234.050 đ**'
        provider, frames, asks, saved = await self.run_route(play, [brain_answer])
        self.assertEqual(len(asks), 1, 'câu nói thêm kiểu xác nhận không chạy bộ não chính lần nữa')
        self.assertEqual([acked_id for acked_id, _ in provider.acks], ['h2'])
        self.assertEqual(answered_ids(provider), ['h1'])
        self.assertEqual(len(result_bubbles(frames)), 1, 'đúng một bong bóng kết quả')
        self.assertEqual(
            assistant_speech(frames),
            ['Dạ không có gì ạ.'],
            'lời đọc lại kết quả không thành bong bóng thứ hai',
        )
        saved_replies = [message['content'] for message in saved if message['role'] == 'assistant']
        self.assertEqual(saved_replies, [brain_answer, 'Dạ không có gì ạ.'])

    async def test_typed_text_after_result_shows_the_reply(self):
        async def play(provider, harness):
            await provider.q.put(handoff('h1', 'Doanh thu hôm nay'))
            await harness.until(lambda: len(harness.asks) == 1, 'việc đầu')
            harness.release(0)
            await harness.until(lambda: len(provider.results) == 1, 'kết quả')
            await harness.inbox.put({'type': 'text', 'text': 'còn tháng trước?'})
            await asyncio.sleep(0.05)
            await provider.q.put(speech('assistant', 'Để em xem nhé.'))
            await provider.q.put(turn_done())
            await harness.until(
                lambda: any(frame['type'] == 'turn_done' for frame in harness.frames), 'lượt xong'
            )

        provider, frames, asks, saved = await self.run_route(play, ['Doanh thu 12 triệu.'])
        self.assertEqual(
            assistant_speech(frames),
            ['Để em xem nhé.'],
            'gõ chữ trong lúc gọi: lời đáp sau đó vẫn hiện',
        )

    async def test_real_followup_runs_alongside_first_with_context(self):
        async def play(provider, harness):
            await provider.q.put(handoff('h1', 'Doanh thu hôm nay'))
            await harness.until(lambda: len(harness.asks) == 1, 'việc đầu')
            await provider.q.put(handoff('h2', 'thêm cả số đơn huỷ nữa'))
            # No waiting for the first job: this request used to sit idle until it finished.
            await harness.until(
                lambda: len(harness.asks) == 2, 'việc nói thêm chạy song song, không chờ việc đầu'
            )
            harness.release(0)
            harness.release(1)
            await harness.until(lambda: len(provider.results) == 2, 'hai kết quả')

        answers = ['Doanh thu 12 triệu.', 'Hôm nay có 3 đơn huỷ.']
        provider, frames, asks, saved = await self.run_route(play, answers)
        followup_prompt = asks[1]
        self.assertIn('Doanh thu hôm nay', followup_prompt)
        self.assertIn('thêm cả số đơn huỷ nữa', followup_prompt)
        self.assertIn(voice_live.FOLLOWUP_NOOP, followup_prompt)
        self.assertEqual(sorted(answered_ids(provider)), ['h1', 'h2'])
        self.assertEqual(sorted(result_bubbles(frames)), answers)

    async def test_duplicate_handoff_of_running_request_runs_brain_once(self):
        repeated = 'Naota ơi, xem giúp anh trong brain có những ghi chú nào'

        async def play(provider, harness):
            await provider.q.put(handoff('h1', repeated))
            await harness.until(lambda: len(harness.asks) == 1, 'việc đầu')
            await provider.q.put(handoff('h2', repeated))
            await harness.until(lambda: was_acked(provider, 'h2'), 'handoff lặp được đóng')
            harness.release(0)
            await harness.until(lambda: len(provider.results) == 1, 'kết quả')

        provider, frames, asks, saved = await self.run_route(play, ['Có 7 ghi chú.'])
        self.assertEqual(
            len(asks), 1, 'model bắn handoff đôi cho cùng câu: bộ não chỉ chạy một lần'
        )

    async def test_followup_noop_result_is_silent(self):
        async def play(provider, harness):
            await provider.q.put(handoff('h1', 'Doanh thu hôm nay'))
            await harness.until(lambda: len(harness.asks) == 1, 'việc đầu')
            await provider.q.put(handoff('h2', 'vậy hả, để anh ngồi chờ'))
            await harness.until(lambda: len(harness.asks) == 2, 'việc nói thêm chạy song song')
            harness.release(1)
            await harness.until(lambda: was_acked(provider, 'h2'), 'xác nhận không có việc mới')
            harness.release(0)
            await harness.until(lambda: len(provider.results) == 1, 'kết quả việc đầu')

        provider, frames, asks, saved = await self.run_route(
            play, ['Doanh thu 12 triệu.', 'NAOTA_NOOP']
        )
        self.assertEqual(answered_ids(provider), ['h1'], 'NAOTA_NOOP không được đọc ra loa')
        self.assertEqual(result_bubbles(frames), ['Doanh thu 12 triệu.'])
        self.assertFalse(
            any('NAOTA_NOOP' in message['content'] for message in saved),
            'NAOTA_NOOP không vào lịch sử',
        )
        status_frames = [frame.get('status') for frame in frames if frame['type'] == 'tool']
        self.assertEqual(
            status_frames.count('running'),
            status_frames.count('done'),
            'thanh gọi không kẹt ở Đang làm việc',
        )

    async def test_request_after_result_is_a_new_task(self):
        async def play(provider, harness):
            await provider.q.put(handoff('h1', 'Doanh thu hôm nay'))
            await harness.until(lambda: len(harness.asks) == 1, 'việc đầu')
            harness.release(0)
            await harness.until(lambda: len(provider.results) == 1, 'kết quả đầu')
            await provider.q.put(handoff('h2', 'ok báo anh nhé'))
            await harness.until(lambda: len(harness.asks) == 2, 'việc mới')
            harness.release(1)
            await harness.until(lambda: len(provider.results) == 2, 'kết quả hai')

        provider, frames, asks, saved = await self.run_route(play, ['Doanh thu 12 triệu.', 'Dạ.'])
        self.assertEqual(
            asks[1], 'ok báo anh nhé', 'việc đã xong thì câu sau là việc mới, không ghép ngữ cảnh'
        )


if __name__ == '__main__':
    unittest.main()
