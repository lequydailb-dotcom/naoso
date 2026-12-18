"""Gemini 3.1 Live keeps talking while the main brain works. No network.

    python tests/run.py voice_live_deferred

Gemini 3.1 Flash Live cannot run a tool in the background: until the tool returns, the model
neither speaks nor usefully listens. ask_naota is a whole brain turn (5 to 60 seconds), so the
call used to freeze. The route now answers the tool call straight away (DEFERRED_ACK) and hands
over the brain's result later, after waiting for a pause in the conversation. Gemini 2.5
(NON_BLOCKING) and the other providers behave as before.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import time
import unittest

import voice_live
from _live_route import DeferringProvider, LiveRouteMixin

GEMINI_31 = 'gemini-3.1-flash-live-preview'
GEMINI_25 = 'gemini-2.5-flash-native-audio-preview-12-2025'


def ask_naota(call_id, request):
    return {'type': 'tool_call', 'id': call_id, 'name': 'ask_naota', 'args': {'request': request}}


def gemini(model=GEMINI_31):
    return voice_live.GeminiLive('k', model=model)


class GeminiProviderTests(unittest.TestCase):
    def test_only_31_defers_tool_results(self):
        newer = gemini(GEMINI_31)
        older = gemini(GEMINI_25)
        self.assertTrue(newer.defers_tool_results())
        self.assertFalse(older.defers_tool_results())
        self.assertIn(
            voice_live.LATE_RESULT_TAG, newer.system, '3.1 is told what the tagged turns are'
        )
        self.assertNotIn(voice_live.LATE_RESULT_TAG, older.system)
        self.assertFalse(voice_live.OpenAIRealtime('k').defers_tool_results())

    def test_late_result_arrives_as_tagged_user_turn(self):
        content = gemini().late_result_messages('Doanh thu hôm nay 12 triệu.')[0]['clientContent']
        text = content['turns'][0]['parts'][0]['text']
        self.assertTrue(content['turnComplete'])
        self.assertTrue(text.startswith(voice_live.LATE_RESULT_TAG) and '12 triệu' in text)

    def test_quiet_means_neither_side_is_talking(self):
        live = gemini()
        self.assertTrue(live.is_quiet(), 'nobody has spoken yet')
        live.translate({'serverContent': {'outputTranscription': {'text': 'Để em xem'}}})
        self.assertFalse(live.is_quiet(), 'the model is talking')
        live.translate({'serverContent': {'turnComplete': True}})
        live._model_at = time.monotonic() - 5
        self.assertTrue(live.is_quiet())
        live.translate({'serverContent': {'inputTranscription': {'text': 'à mà'}}})
        self.assertFalse(live.is_quiet(), 'the person just spoke')

    def test_prompts_hold_no_sample_filler_phrase(self):
        # A quoted example gets parroted word for word, and in the example's language.
        self.assertNotIn('để mình xem', voice_live.ASK_NAOTA_TOOL['description'])
        self.assertIn('MỘT câu', voice_live.SYSTEM_PROMPT)


class DeferredRouteTests(LiveRouteMixin, unittest.IsolatedAsyncioTestCase):
    provider_class = DeferringProvider

    async def test_tool_call_acked_at_once_result_delivered_later(self):
        async def script(prov, h):
            prov.quiet = False  # someone is still talking when the result is ready
            await prov.q.put(ask_naota('g1', 'doanh thu hôm nay'))
            await h.until(lambda: prov.results, 'the tool call is answered before the brain runs')
            self.assertEqual(prov.results[0], ('g1', voice_live.DEFERRED_ACK))
            await h.until(lambda: len(h.asks) == 1, 'the brain runs')
            h.release(0)
            await h.until(lambda: prov.waits, 'the result waits for a pause')
            await asyncio.sleep(0.05)
            self.assertEqual(prov.late, [], 'nothing is pushed while someone is talking')
            prov.quiet = True
            await h.until(lambda: prov.late, 'the result is delivered once quiet')
            self.assertEqual(prov.late, ['Doanh thu hôm nay 12 triệu.'])
            self.assertEqual(len(prov.results), 1, 'the call id is answered exactly once')

        prov, frames, asks, saved = await self.run_route(script, ['Doanh thu hôm nay 12 triệu.'])
        self.assertTrue(
            any(frame.get('type') == 'tool_result' for frame in frames),
            'the full result still shows as a bubble',
        )

    async def test_progress_question_gets_its_own_answer(self):
        async def script(prov, h):
            await prov.q.put(ask_naota('g1', 'tổng hợp email tuần này'))
            await h.until(lambda: len(h.asks) == 1, 'the brain runs')
            await prov.q.put(ask_naota('g2', 'xong chưa em'))
            await h.until(
                lambda: any(call_id == 'g2' for call_id, _ in prov.acks),
                'the progress call gets its own answer',
            )
            self.assertEqual(
                prov.status_calls, [], 'a deferring provider must not leave g2 unanswered'
            )
            h.release(0)
            await h.until(lambda: prov.late, 'the first job still delivers')

        await self.run_route(script, ['Có 14 email.'])


if __name__ == '__main__':
    unittest.main()
