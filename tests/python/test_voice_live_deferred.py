"""With Gemini 3.1 Live the call keeps talking while the main brain is busy. Offline.

    python tests/run.py voice_live_deferred

Gemini 3.1 Flash Live has no background tools: until a tool returns, the model neither speaks
nor really listens. ask_naota is a full brain turn of 5 to 60 seconds, so calls used to go dead.
The route now replies to the tool call immediately (DEFERRED_ACK) and hands the brain's answer
over afterwards, once the conversation pauses. Gemini 2.5 (NON_BLOCKING) and the other providers
are unchanged.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import time
import unittest

import voice_live
from _live_route import DeferringProvider, LiveRouteMixin

GEMINI_31 = 'gemini-3.1-flash-live-preview'
GEMINI_25 = 'gemini-2.5-flash-native-audio-preview-12-2025'
REVENUE_ANSWER = 'Doanh thu hôm nay 12 triệu.'


def ask_naota(call_id, request):
    return {'type': 'tool_call', 'id': call_id, 'name': 'ask_naota', 'args': {'request': request}}


def gemini(model=GEMINI_31):
    return voice_live.GeminiLive('k', model=model)


def server_content(**fields):
    return {'serverContent': fields}


class GeminiProviderTests(unittest.TestCase):
    def test_only_31_defers_tool_results(self):
        v31 = gemini(GEMINI_31)
        v25 = gemini(GEMINI_25)
        self.assertTrue(v31.defers_tool_results())
        self.assertFalse(v25.defers_tool_results())
        self.assertIn(
            voice_live.LATE_RESULT_TAG, v31.system, '3.1 is told what the tagged turns are'
        )
        self.assertNotIn(voice_live.LATE_RESULT_TAG, v25.system)
        self.assertFalse(voice_live.OpenAIRealtime('k').defers_tool_results())

    def test_late_result_arrives_as_tagged_user_turn(self):
        message = gemini().late_result_messages(REVENUE_ANSWER)[0]['clientContent']
        spoken = message['turns'][0]['parts'][0]['text']
        self.assertTrue(message['turnComplete'])
        self.assertTrue(spoken.startswith(voice_live.LATE_RESULT_TAG) and '12 triệu' in spoken)

    def test_quiet_means_neither_side_is_talking(self):
        live = gemini()
        self.assertTrue(live.is_quiet(), 'nobody has spoken yet')
        live.translate(server_content(outputTranscription={'text': 'Để em xem'}))
        self.assertFalse(live.is_quiet(), 'the model is talking')
        live.translate(server_content(turnComplete=True))
        live._model_at = time.monotonic() - 5
        self.assertTrue(live.is_quiet())
        live.translate(server_content(inputTranscription={'text': 'à mà'}))
        self.assertFalse(live.is_quiet(), 'the person just spoke')

    def test_prompts_hold_no_sample_filler_phrase(self):
        # A quoted sample is repeated word for word by the model, in the sample's language too.
        self.assertNotIn('để mình xem', voice_live.ASK_NAOTA_TOOL['description'])
        self.assertIn('MỘT câu', voice_live.SYSTEM_PROMPT)


class DeferredRouteTests(LiveRouteMixin, unittest.IsolatedAsyncioTestCase):
    provider_class = DeferringProvider

    async def test_tool_call_acked_at_once_result_delivered_later(self):
        async def script(provider, harness):
            provider.quiet = False  # someone is still speaking when the answer is ready
            await provider.q.put(ask_naota('g1', 'doanh thu hôm nay'))
            await harness.until(
                lambda: provider.results, 'the tool call is answered before the brain runs'
            )
            self.assertEqual(provider.results[0], ('g1', voice_live.DEFERRED_ACK))
            await harness.until(lambda: len(harness.asks) == 1, 'the brain runs')
            harness.release(0)
            await harness.until(lambda: provider.waits, 'the result waits for a pause')
            await asyncio.sleep(0.05)
            self.assertEqual(provider.late, [], 'nothing is pushed while someone is talking')
            provider.quiet = True
            await harness.until(lambda: provider.late, 'the result is delivered once quiet')
            self.assertEqual(provider.late, [REVENUE_ANSWER])
            self.assertEqual(len(provider.results), 1, 'the call id is answered exactly once')

        _provider, frames, _asks, _saved = await self.run_route(script, [REVENUE_ANSWER])
        has_bubble = any(frame.get('type') == 'tool_result' for frame in frames)
        self.assertTrue(has_bubble, 'the full result still shows as a bubble')

    async def test_progress_question_gets_its_own_answer(self):
        async def script(provider, harness):
            await provider.q.put(ask_naota('g1', 'tổng hợp email tuần này'))
            await harness.until(lambda: len(harness.asks) == 1, 'the brain runs')
            await provider.q.put(ask_naota('g2', 'xong chưa em'))
            await harness.until(
                lambda: any(call_id == 'g2' for call_id, _ in provider.acks),
                'the progress call gets its own answer',
            )
            self.assertEqual(
                provider.status_calls, [], 'a deferring provider must not leave g2 unanswered'
            )
            harness.release(0)
            await harness.until(lambda: provider.late, 'the first job still delivers')

        await self.run_route(script, ['Có 14 email.'])


if __name__ == '__main__':
    unittest.main()
