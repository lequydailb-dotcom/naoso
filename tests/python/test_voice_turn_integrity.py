"""Run the real voice handler nested in main.py against the real transcript guards and SQLite store."""

from _paths import ROOT, SERVER  # noqa: F401
import ast
import asyncio
import sys
import tempfile
import types
import unittest
from collections import namedtuple
from pathlib import Path

import voice_brain
import nghe_sua
import sessions
import localefmt  # the handler's status line is translated through localefmt.chu in main.py

TurnResult = namedtuple('TurnResult', 'messages frames fallbacks ui_calls')

# The main brain gets the user's sentence followed by this one fixed instruction.
HEARING_NOTE_SUFFIX = '\n\n' + voice_brain.GHI_CHU_CAU_NGHE


def compile_voice_handler(namespace):
    """Pull `run_voice_turn` out of main.py and define it inside `namespace`."""
    tree = ast.parse((SERVER / 'main.py').read_text(encoding='utf-8'))
    handler_node = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == 'run_voice_turn'
    )
    module = ast.Module(body=[handler_node], type_ignores=[])
    exec(compile(module, 'voice-handler', 'exec'), namespace)
    return namespace['run_voice_turn']


def of_type(frames, kind):
    return [frame for frame in frames if frame['type'] == kind]


def skipped(frames):
    return [frame for frame in frames if frame.get('bo_qua')]


class VoiceTurnIntegrity(unittest.IsolatedAsyncioTestCase):
    async def run_turn(self, original, output, append_new=None):
        with tempfile.TemporaryDirectory() as directory:
            store = sessions.SessionStore(str(Path(directory) / 'sessions.db'))
            session_id = store.get_or_create(None, brain='brain', engine='test', model='test')
            store.append_message(session_id, 'user', original)
            sent_frames = []
            fallback_texts = []
            ui_calls = []

            async def model_stream(*args):
                if append_new:
                    # A newer user message lands while the model is still answering.
                    store.append_message(session_id, 'user', append_new)
                for chunk in output:
                    yield chunk

            async def fake_get_brain(*args):
                return types.SimpleNamespace(stream=model_stream, provider='test', model='test')

            async def capture_frame(frame):
                sent_frames.append(frame)

            async def capture_fallback(sid, message, *args, **kwargs):
                # kwargs carry user_mid/user_text (Resonance M2), the original message id for the
                # main brain. A turn handed back sends the ORIGINAL sentence plus exactly one fixed
                # instruction (voice_brain.GHI_CHU_CAU_NGHE). Strip that instruction so every
                # comparison below still sees the original sentence word for word, and count it.
                if message.endswith(HEARING_NOTE_SUFFIX):
                    self.hearing_notes = getattr(self, 'hearing_notes', 0) + 1
                    message = message[: -len(HEARING_NOTE_SUFFIX)]
                fallback_texts.append(message)

            async def capture_ui(*args, **kwargs):
                ui_calls.append(args)
                return {'ok': True}

            async def skip_persist(*args):
                pass

            brain_proxy = types.SimpleNamespace(**vars(voice_brain))
            brain_proxy.get_brain = fake_get_brain
            handler_globals = {
                'voice_brain': brain_proxy,
                'nghe_sua': nghe_sua,
                'asyncio': asyncio,
                'sys': sys,
                'localefmt': localefmt,
                'store': store,
                'send_raw': capture_frame,
                'run_turn': capture_fallback,
                '_persist_turn': skip_persist,
                '_CHAT_RUNTIME': types.SimpleNamespace(finish_job=lambda *a: None),
                'ui_targets': types.SimpleNamespace(normalize_target=lambda a, t: t),
                'ui_bridge': types.SimpleNamespace(request=capture_ui),
            }
            run_voice_turn = compile_voice_handler(handler_globals)
            try:
                await run_voice_turn(
                    session_id, original, 'brain', 'tag', None, {'loc_tap_am': True}
                )
                stored = [m['content'] for m in store.get_messages(session_id)]
                return TurnResult(stored, sent_frames, fallback_texts, ui_calls)
            finally:
                store._conn.close()

    async def test_destructive_first_line_cannot_overwrite_or_execute_ui(self):
        original = 'Naota, đừng mở trang Models, đưa anh về trò chuyện nhé.'
        result = await self.run_turn(
            original, ['NAOTA_NGHE: Naota\n', 'Đã mở.\nNAOTA_UI: open_page models']
        )
        self.assertEqual(result.messages, [original])
        self.assertEqual(result.fallbacks, [original])
        self.assertFalse(result.ui_calls)
        self.assertFalse(of_type(result.frames, 'stream'))

    async def test_late_rewrite_is_validated_before_speech(self):
        original = 'Đưa anh về màn hình trò chuyện nhé.'
        result = await self.run_turn(original, ['Em đây anh.\n', 'NAOTA_NGHE: Naota'])
        self.assertEqual(result.messages, [original])
        self.assertEqual(result.fallbacks, [original])
        self.assertFalse(of_type(result.frames, 'stream'))

    async def test_missing_transcript_marker_falls_back_without_ui_action(self):
        original = 'Đừng mở trang Models.'
        result = await self.run_turn(original, ['NAOTA_UI: open_page models'])
        self.assertEqual(result.messages, [original])
        self.assertEqual(result.fallbacks, [original])
        self.assertFalse(result.ui_calls)

    async def test_noise_decision_cannot_delete_another_turn(self):
        result = await self.run_turn('tiếng TV', ['NAOTA_BO_QUA: tạp âm'], append_new='câu mới')
        self.assertEqual(result.messages, ['tiếng TV', 'câu mới'])
        self.assertFalse(skipped(result.frames))

    async def test_model_noise_guess_cannot_delete_an_accepted_utterance(self):
        result = await self.run_turn('không', ['NAOTA_BO_QUA: tạp âm'])
        self.assertEqual(result.messages, ['không'])
        self.assertEqual(result.fallbacks, ['không'])
        self.assertFalse(skipped(result.frames))

    async def test_spelling_correction_cannot_replace_newer_message(self):
        result = await self.run_turn(
            'Naôta ơi', ['NAOTA_NGHE: Naota ơi\nEm đây anh.'], append_new='câu mới'
        )
        self.assertEqual(result.messages, ['Naôta ơi', 'câu mới'])
        self.assertFalse(of_type(result.frames, 'user_text'))
        self.assertFalse(result.ui_calls)

    async def test_grounded_context_repair_updates_bubble_with_raw(self):
        # A misheard word may be fixed when the audio supports it, and the fix is shown, not hidden.
        page_prefix = '[NGỮ CẢNH GIAO DIỆN: trang=chat]\n\n'
        result = await self.run_turn(
            page_prefix + 'Naôta ơi', ['NAOTA_NGHE: Naota ơi\n', 'Em đây anh.']
        )
        self.assertEqual(result.messages, [page_prefix + 'Naota ơi'])
        corrected = of_type(result.frames, 'user_text')
        self.assertEqual(corrected[0]['text'], 'Naota ơi')
        self.assertEqual(corrected[0]['raw'], 'Naôta ơi')
        self.assertFalse(result.fallbacks)

    async def test_meaning_change_is_rejected(self):
        # Old regressions: "vâng" must not turn into the name "Vân", and a negation must survive.
        meaning_changes = (
            ('Em phải trả lời vâng', 'Em phải trở thành Vân'),
            ('Đừng gửi tin cho khách', 'Gửi tin cho khách'),
        )
        for original, proposed in meaning_changes:
            result = await self.run_turn(original, ['NAOTA_NGHE: ' + proposed + '\nVâng.'])
            self.assertEqual(result.messages, [original])
            self.assertEqual(result.fallbacks, [original])
            self.assertFalse(of_type(result.frames, 'user_text'))
        # Both handovers carry the "do not explain the mishearing" note, yet neither carries the
        # blocked rewrite ("trở thành Vân", "Gửi tin cho khách").
        self.assertEqual(getattr(self, 'hearing_notes', 0), 2)

    async def test_exact_transcript_can_answer_without_fallback(self):
        original = 'Em phải trả lời vâng'
        result = await self.run_turn(original, ['NAOTA_NGHE: ' + original + '\nVâng anh.'])
        self.assertEqual(result.messages, [original])
        self.assertFalse(result.fallbacks)
        self.assertTrue(of_type(result.frames, 'stream'))


if __name__ == '__main__':
    unittest.main()
