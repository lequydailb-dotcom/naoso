"""A voice call stays in the language the person speaks, even when the handoff sentence is English.

    python tests/run.py voice_giu_ngon_ngu      (no network)

Real bug: during a ChatGPT Live call in Vietnamese ("Anh vừa mới gửi em cái link Drive ở trên
đó, kiểm tra lại phần tin nhắn đi"), the main brain answered in English ("The contract does not
match a 2-week trial...") and Live read that English sentence aloud, so the call sounded like
it switched voices halfway.

Cause: the request handed to the main brain (`input_transcript` of the handoff) is the voice
model's OWN rewording, sometimes in English. The main brain lets the model follow the language
of the last message, and the last message was exactly that English sentence.

Fix: a turn coming from a call pins its reply language to what the person JUST SAID (detected
language if any, otherwise the mic's recognition language), at the "channel default" level. An
explicit instruction in the sentence, or a language pinned in Settings, still wins.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import sys
import unittest

import lang
import voice_live
from _live_route import LiveRouteMixin

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

SPOKEN_VI = 'Anh vừa mới gửi em cái link Drive ở trên đó, kiểm tra lại phần tin nhắn đi'
HANDOFF_EN = 'Check the Google Drive link the user sent earlier in the chat and review the contract'


def notification(method, **params):
    return {'method': method, 'params': params}


def final_user_transcript(text):
    return {'type': 'transcript', 'role': 'user', 'text': text, 'final': True}


def ask_naota_call(**extra):
    return {
        'type': 'tool_call',
        'id': 'h1',
        'name': 'ask_naota',
        'args': {'request': HANDOFF_EN},
        **extra,
    }


class CallLanguageTests(unittest.TestCase):
    def test_speech_decides_the_language(self):
        self.assertEqual(lang.call_language(SPOKEN_VI, 'vi-VN'), 'vi')
        self.assertEqual(
            lang.call_language('Can you check the revenue for this week', 'vi-VN'),
            'en',
            'người dùng nói tiếng Anh thật thì trả lời tiếng Anh',
        )

    def test_mic_language_is_the_fallback(self):
        self.assertEqual(lang.call_language('', 'vi-VN'), 'vi')
        self.assertEqual(lang.call_language('ok', 'en-US'), 'en')
        self.assertEqual(
            lang.call_language('', 'auto'), '', 'mic để auto mà không nghe ra thì không ghim'
        )

    def test_call_pin_beats_english_handoff_but_not_owner_choices(self):
        # Exactly what the main brain sees: the English handoff is the last message.
        decision = lang.resolve(
            turn_text=HANDOFF_EN, channel_default=lang.call_language(SPOKEN_VI, 'vi-VN')
        )
        self.assertEqual(decision.lang, 'vi')
        self.assertFalse(decision.theo_nguoi_dung, 'không để model bám theo câu handoff tiếng Anh')
        self.assertIn('Reply language: Vietnamese (Tiếng Việt, vi)', lang.khoi_ngon_ngu(decision))
        settings_pin = lang.resolve(turn_text=HANDOFF_EN, reply_pref='en', channel_default='vi')
        self.assertEqual(settings_pin.lang, 'en', 'ngôn ngữ ghim ở Cài đặt vẫn thắng')
        spoken_order = lang.resolve(turn_text='trả lời bằng tiếng Anh nhé', channel_default='vi')
        self.assertEqual(spoken_order.lang, 'en', 'lệnh thẳng trong câu vẫn thắng')

    def test_main_passes_the_call_language_through_meta(self):
        main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
        self.assertIn('channel_default=_ngon_ngu_cuoc_goi(meta),', main_source)
        # Since 2026-11-15 (owner) Zalo owner chats follow whoever writes instead of forcing Vietnamese.
        self.assertNotIn('"vi" if channel == "zalo"', main_source)
        self.assertIn('meta={"chat_id": circuit, "call_lang": call_lang}', main_source)


class HandoffKeepsTheSpokenWordsTests(unittest.TestCase):
    def test_tool_call_carries_both_request_and_speech(self):
        provider = voice_live.ChatGPTLive(app_server_getter=lambda: None)
        handoff_item = {
            'type': 'handoff_request',
            'handoff_id': 'h1',
            'input_transcript': HANDOFF_EN,
        }
        events = []
        for message in (
            notification('thread/realtime/transcript/delta', role='user', delta=SPOKEN_VI),
            notification('thread/realtime/itemAdded', item=handoff_item),
        ):
            events += provider.translate(message)
        tool_call = next(event for event in events if event['type'] == 'tool_call')
        self.assertEqual(tool_call['args']['request'], HANDOFF_EN, 'yêu cầu vẫn là câu model giao')
        self.assertEqual(tool_call['said'], SPOKEN_VI, 'kèm câu người dùng thật sự nói')


class RouteUsesTheSpokenLanguage(LiveRouteMixin, unittest.IsolatedAsyncioTestCase):
    async def _expect_pinned(self, spoken, call, expected_langs, answer, message=None):
        async def script(prov, h):
            await prov.q.put(final_user_transcript(spoken))
            await prov.q.put(call)
            await h.until(lambda: len(h.asks) == 1, 'bộ não chính được gọi')
            self.assertEqual(h.langs, expected_langs, message)
            h.release(0)
            await h.until(lambda: len(prov.results) == 1, 'kết quả')

        await self.run_route(script, [answer])

    async def test_vietnamese_speech_with_english_handoff(self):
        await self._expect_pinned(
            SPOKEN_VI,
            ask_naota_call(said=SPOKEN_VI),
            ['vi'],
            'Hợp đồng không khớp gói thử 2 tuần.',
        )

    async def test_english_speech_keeps_english(self):
        await self._expect_pinned(
            'Can you check the contract in the Drive link I sent',
            ask_naota_call(),
            ['en'],
            'The contract runs 18 months.',
            'không có `said` thì lấy câu đã chốt gần nhất',
        )


if __name__ == '__main__':
    unittest.main(verbosity=2)
