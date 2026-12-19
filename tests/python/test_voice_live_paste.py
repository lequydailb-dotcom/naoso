"""Pasting a file into chat while a Live call runs gives ONE brain turn and ONE voice. Offline.

    python tests/run.py voice_live_paste

The bug: with Live on, a pasted image started a normal chat turn (spoken by the Edge voice in
Vietnamese), and at the same time the Live model, hearing "look at this picture", passed that
picture to ask_naota for a second brain turn that answered in English. Two voices talked over
each other. What must hold now:
  - the dashboard sends the message as an "ask" frame over /ws/voice-live and starts no chat turn;
  - the route saves the whole message (a reload rebuilds the image bubble from it), runs the
    brain once, and lets the Live model read the answer out;
  - during that run and shortly after, an ask_naota about the image is acknowledged, not rerun;
  - when the spoken line gives no language, the reply uses the configured one.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import unittest

import voice_live
from _live_route import LiveRouteMixin, DeferringProvider

FILE_BLOCK = (
    '[File đính kèm để ĐỌC (đường dẫn):\n- /brain/attachments/mi-sot.png\n'
    'Mặc định: chỉ đọc file rồi trả lời.]'
)
SHOWN_TEXT = 'xem giúp anh ảnh này'
FULL = FILE_BLOCK + '\n\n' + SHOWN_TEXT
IMAGE_ANSWER = 'Ảnh là mì và sốt.'
RUNNING_TOOL = {'type': 'tool', 'name': 'ask_naota', 'status': 'running'}


def ask_frame(display, files):
    return {'type': 'ask', 'text': FULL, 'display': display, 'files': files}


def naota_call(call_id, request):
    return {'type': 'tool_call', 'id': call_id, 'name': 'ask_naota', 'args': {'request': request}}


def acked(provider, call_id):
    return any(acked_id == call_id for acked_id, _ in provider.acks)


def read_repo(*parts):
    return ROOT.joinpath(*parts).read_text(encoding='utf-8')


class AttachmentWordsTests(unittest.TestCase):
    def test_is_about_attachment(self):
        about_file = (
            'Look at the image the user pasted',
            'xem giúp anh ảnh này',
            'đọc file anh vừa gửi',
            'Describe the screenshot',
            'what is in this picture',
        )
        unrelated = ('', 'doanh thu hôm nay bao nhiêu', 'xem lịch tuần này')
        for text in about_file:
            self.assertTrue(voice_live.is_about_attachment(text), text)
        for text in unrelated:
            self.assertFalse(voice_live.is_about_attachment(text), text)
        by_name = voice_live.is_about_attachment('open mi-sot.png', ['mi-sot.png'])
        self.assertTrue(by_name, 'a file name counts')

    def test_readback_text(self):
        spoken = voice_live.readback_text('Ảnh là **mì** và sốt.')
        self.assertTrue(spoken.startswith(voice_live.LATE_RESULT_TAG))
        self.assertIn('không gọi ask_naota', spoken)
        self.assertIn('mì', spoken)
        self.assertNotIn('**', spoken, 'markdown is stripped before speech')
        self.assertNotIn('\u2014', voice_live.ATTACHMENT_ACK + spoken)

    def test_providers_have_a_readback(self):
        # Each provider can read out an answer nobody asked it for; webrtc ones do it their own way.
        base = voice_live.LiveProvider.read_result
        self.assertIsNot(voice_live.GPTLive.read_result, base)
        self.assertIsNot(voice_live.ChatGPTLive.read_result, base)
        chatgpt = voice_live.ChatGPTLive(app_server_getter=lambda: None)
        spoken = []
        chatgpt._enqueue_speech = spoken.append
        asyncio.run(chatgpt.read_result('Ảnh là mì.'))
        self.assertEqual(spoken, ['Ảnh là mì.'], 'ChatGPT Live speaks it from the speech queue')


class LivePasteRouteTests(LiveRouteMixin, unittest.IsolatedAsyncioTestCase):
    async def test_one_brain_turn_and_the_model_reads_it(self):
        async def script(provider, harness):
            await harness.inbox.put(ask_frame(SHOWN_TEXT, ['mi-sot.png']))
            await harness.until(lambda: len(harness.asks) == 1, 'the brain runs the pasted file')
            # The Live model heard "look at this image" and tries to pass the same file again.
            await provider.q.put(naota_call('c1', 'Look at the image the user just pasted'))
            await harness.until(lambda: acked(provider, 'c1'), 'the duplicate is acknowledged')
            harness.release(0)
            await harness.until(lambda: provider.readbacks, 'the model reads the answer')
            # Just after the answer, the same question still means that file.
            await provider.q.put(naota_call('c2', 'Describe the picture'))
            await harness.until(
                lambda: acked(provider, 'c2'), 'the late duplicate is acknowledged too'
            )
            # A genuinely new request still runs.
            await provider.q.put(naota_call('c3', 'doanh thu hôm nay bao nhiêu'))
            await harness.until(lambda: len(harness.asks) == 2, 'a new request runs')
            harness.release(1)
            await harness.until(lambda: provider.results, 'its answer is returned')

        provider, frames, asks, saved = await self.run_route(script, [IMAGE_ANSWER, '10 triệu'])
        self.assertEqual(asks[0], FULL, 'the brain gets the whole message, file block included')
        self.assertEqual(len(asks), 2)
        self.assertEqual(provider.readbacks, [IMAGE_ANSWER])
        self.assertTrue(all(text == voice_live.ATTACHMENT_ACK for _, text in provider.acks))
        user_messages = [item['content'] for item in saved if item['role'] == 'user']
        self.assertIn(
            FULL, user_messages, 'the stored message keeps the file block so F5 shows the image'
        )
        result_texts = [frame['text'] for frame in frames if frame['type'] == 'tool_result']
        self.assertEqual(result_texts[0], IMAGE_ANSWER)
        self.assertEqual(sum(frame == RUNNING_TOOL for frame in frames), 2)

    async def test_reply_language_falls_back_to_the_configured_one(self):
        async def script(provider, harness):
            await harness.inbox.put(ask_frame('', []))
            await harness.until(lambda: len(harness.asks) == 1, 'the brain runs')
            self.assertTrue(harness.langs[0], 'a reply language is always pinned')
            harness.release(0)
            await harness.until(lambda: provider.readbacks, 'read out')

        await self.run_route(script, ['ok'])

    def test_live_call_lang_helper(self):
        import ast
        import types

        tree = ast.parse((SERVER / 'main.py').read_text(encoding='utf-8'))
        helper = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == '_live_call_lang'
        )
        namespace = {
            'lang_mod': types.SimpleNamespace(call_language=lambda said, rl='': ''),
            'localefmt': types.SimpleNamespace(ngon_ngu_tra_loi=lambda: 'vi'),
        }
        exec(compile(ast.Module(body=[helper], type_ignores=[]), 'h', 'exec'), namespace)
        call_lang = namespace['_live_call_lang']
        self.assertEqual(call_lang('', 'auto'), 'vi', 'auto mic, nothing said: configured language')
        namespace['lang_mod'] = types.SimpleNamespace(call_language=lambda said, rl='': 'en')
        self.assertEqual(call_lang('hello', 'auto'), 'en', 'a detected language still wins')

    async def test_deferring_provider_reads_it_too(self):
        self.provider_class = DeferringProvider

        async def script(provider, harness):
            await harness.inbox.put(ask_frame('xem ảnh', ['mi-sot.png']))
            await harness.until(lambda: len(harness.asks) == 1, 'the brain runs')
            harness.release(0)
            await harness.until(lambda: provider.readbacks, 'Gemini-shaped provider reads it out')

        provider, _frames, _asks, _saved = await self.run_route(script, ['ok'])
        self.assertEqual(provider.late, [], 'not sent as a late tool result: nobody called a tool')


class SourceCanaries(unittest.TestCase):
    def test_route_and_dashboard(self):
        main = (SERVER / 'main.py').read_text(encoding='utf-8')
        self.assertIn('kind == "ask" and frame.get("text")', main)
        self.assertIn(
            '[voice live] dropped ask_naota about the file just sent',
            main,
            'a blocked duplicate leaves a log line',
        )
        self.assertNotIn(
            'call_lang=lang_mod.call_language(', main, 'every Live brain turn uses the fallback'
        )
        self.assertRegex(
            read_repo('dashboard', 'app.js'),
            r'window\.NaotaVoiceLive\.ask\(\s*liveText,',
            'a paste during Live goes through the ask frame',
        )
        live_js = read_repo('dashboard', 'voice-live.js')
        self.assertIn("type: 'ask'", live_js)
        self.assertIn('ask: askWithFiles', live_js)


if __name__ == '__main__':
    unittest.main()
