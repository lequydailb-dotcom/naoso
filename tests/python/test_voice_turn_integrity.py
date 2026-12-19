"""Drive the real voice handler from main.py with the real transcript guards and a SQLite store."""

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
import localefmt  # main.py translates the handler's status line with localefmt.chu

TurnResult = namedtuple('TurnResult', 'messages frames fallbacks ui_calls')

# What the main brain receives: the user's sentence, then this single fixed instruction.
HEARING_NOTE_SUFFIX = '\n\n' + voice_brain.GHI_CHU_CAU_NGHE
PAGE_CONTEXT = '[NGỮ CẢNH GIAO DIỆN: trang=chat]\n\n'


def build_handler(scope):
    """Find `run_voice_turn` anywhere in main.py and define it inside `scope`."""
    tree = ast.parse((SERVER / 'main.py').read_text(encoding='utf-8'))
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == 'run_voice_turn':
            exec(compile(ast.Module(body=[node], type_ignores=[]), 'voice-handler', 'exec'), scope)
            break
    return scope['run_voice_turn']


def frames_of(frames, kind):
    return [frame for frame in frames if frame['type'] == kind]


def skip_frames(frames):
    return [frame for frame in frames if frame.get('bo_qua')]


def heard(text, tail=''):
    return 'NAOTA_NGHE: ' + text + tail


class VoiceTurnIntegrity(unittest.IsolatedAsyncioTestCase):
    def note_handover(self, message):
        """Strip and count the fixed hearing note so callers compare the original sentence."""
        if message.endswith(HEARING_NOTE_SUFFIX):
            self.hearing_notes = getattr(self, 'hearing_notes', 0) + 1
            return message[: -len(HEARING_NOTE_SUFFIX)]
        return message

    async def run_turn(self, original, output, append_new=None):
        with tempfile.TemporaryDirectory() as folder:
            store = sessions.SessionStore(str(Path(folder) / 'sessions.db'))
            session_id = store.get_or_create(None, brain='brain', engine='test', model='test')
            store.append_message(session_id, 'user', original)
            frames = []
            fallbacks = []
            ui_calls = []

            async def stream(*args):
                if append_new:
                    # A newer user message is saved while the model is still replying.
                    store.append_message(session_id, 'user', append_new)
                for piece in output:
                    yield piece

            async def get_brain(*args):
                return types.SimpleNamespace(stream=stream, provider='test', model='test')

            async def send_raw(frame):
                frames.append(frame)

            async def hand_to_main_brain(sid, message, *args, **kwargs):
                # kwargs hold user_mid/user_text (Resonance M2), the id of the original message.
                # A handed-back turn carries the ORIGINAL sentence plus one fixed instruction
                # (voice_brain.GHI_CHU_CAU_NGHE); note_handover removes and counts that part.
                fallbacks.append(self.note_handover(message))

            async def ui_request(*args, **kwargs):
                ui_calls.append(args)
                return {'ok': True}

            async def no_persist(*args):
                pass

            patched_brain = types.SimpleNamespace(**vars(voice_brain))
            patched_brain.get_brain = get_brain
            scope = {
                'voice_brain': patched_brain,
                'nghe_sua': nghe_sua,
                'asyncio': asyncio,
                'sys': sys,
                'localefmt': localefmt,
                'store': store,
                'send_raw': send_raw,
                'run_turn': hand_to_main_brain,
                '_persist_turn': no_persist,
                '_CHAT_RUNTIME': types.SimpleNamespace(finish_job=lambda *a: None),
                'ui_targets': types.SimpleNamespace(normalize_target=lambda a, t: t),
                'ui_bridge': types.SimpleNamespace(request=ui_request),
            }
            handler = build_handler(scope)
            try:
                await handler(session_id, original, 'brain', 'tag', None, {'loc_tap_am': True})
                saved = [item['content'] for item in store.get_messages(session_id)]
                return TurnResult(saved, frames, fallbacks, ui_calls)
            finally:
                store._conn.close()

    def assert_untouched(self, result, original):
        self.assertEqual(result.messages, [original])
        self.assertEqual(result.fallbacks, [original])

    async def test_destructive_first_line_cannot_overwrite_or_execute_ui(self):
        original = 'Naota, đừng mở trang Models, đưa anh về trò chuyện nhé.'
        result = await self.run_turn(
            original, [heard('Naota\n'), 'Đã mở.\nNAOTA_UI: open_page models']
        )
        self.assert_untouched(result, original)
        self.assertFalse(result.ui_calls)
        self.assertFalse(frames_of(result.frames, 'stream'))

    async def test_late_rewrite_is_validated_before_speech(self):
        original = 'Đưa anh về màn hình trò chuyện nhé.'
        result = await self.run_turn(original, ['Em đây anh.\n', heard('Naota')])
        self.assert_untouched(result, original)
        self.assertFalse(frames_of(result.frames, 'stream'))

    async def test_missing_transcript_marker_falls_back_without_ui_action(self):
        original = 'Đừng mở trang Models.'
        result = await self.run_turn(original, ['NAOTA_UI: open_page models'])
        self.assert_untouched(result, original)
        self.assertFalse(result.ui_calls)

    async def test_noise_decision_cannot_delete_another_turn(self):
        result = await self.run_turn('tiếng TV', ['NAOTA_BO_QUA: tạp âm'], append_new='câu mới')
        self.assertEqual(result.messages, ['tiếng TV', 'câu mới'])
        self.assertFalse(skip_frames(result.frames))

    async def test_model_noise_guess_cannot_delete_an_accepted_utterance(self):
        result = await self.run_turn('không', ['NAOTA_BO_QUA: tạp âm'])
        self.assert_untouched(result, 'không')
        self.assertFalse(skip_frames(result.frames))

    async def test_spelling_correction_cannot_replace_newer_message(self):
        result = await self.run_turn(
            'Naôta ơi', [heard('Naota ơi', '\nEm đây anh.')], append_new='câu mới'
        )
        self.assertEqual(result.messages, ['Naôta ơi', 'câu mới'])
        self.assertFalse(frames_of(result.frames, 'user_text'))
        self.assertFalse(result.ui_calls)

    async def test_grounded_context_repair_updates_bubble_with_raw(self):
        # A misheard word can be corrected when the audio backs it up, and the fix is visible.
        result = await self.run_turn(
            PAGE_CONTEXT + 'Naôta ơi', [heard('Naota ơi', '\n'), 'Em đây anh.']
        )
        self.assertEqual(result.messages, [PAGE_CONTEXT + 'Naota ơi'])
        fixed = frames_of(result.frames, 'user_text')
        self.assertEqual(fixed[0]['text'], 'Naota ơi')
        self.assertEqual(fixed[0]['raw'], 'Naôta ơi')
        self.assertFalse(result.fallbacks)

    async def test_meaning_change_is_rejected(self):
        # Past regressions: "vâng" became the name "Vân", and a "do not" got lost.
        rewrites = (
            ('Em phải trả lời vâng', 'Em phải trở thành Vân'),
            ('Đừng gửi tin cho khách', 'Gửi tin cho khách'),
        )
        for original, proposed in rewrites:
            result = await self.run_turn(original, [heard(proposed, '\nVâng.')])
            self.assert_untouched(result, original)
            self.assertFalse(frames_of(result.frames, 'user_text'))
        # Both handovers include the "do not explain the mishearing" note, and neither one
        # includes the rejected rewrite ("trở thành Vân", "Gửi tin cho khách").
        self.assertEqual(getattr(self, 'hearing_notes', 0), 2)

    async def test_exact_transcript_can_answer_without_fallback(self):
        original = 'Em phải trả lời vâng'
        result = await self.run_turn(original, [heard(original, '\nVâng anh.')])
        self.assertEqual(result.messages, [original])
        self.assertFalse(result.fallbacks)
        self.assertTrue(frames_of(result.frames, 'stream'))


if __name__ == '__main__':
    unittest.main()
