"""Execute the production nested voice handler with real transcript guards and SQLite storage."""

from _paths import ROOT, SERVER  # noqa: F401
import ast
import asyncio
import sys
import tempfile
import types
import unittest
from pathlib import Path
import voice_brain
import nghe_sua
import sessions
import localefmt  # main.py dịch dòng trạng thái của handler bằng localefmt.chu


class VoiceTurnIntegrity(unittest.IsolatedAsyncioTestCase):
    async def run_turn(self, original, output, append_new=None):
        with tempfile.TemporaryDirectory() as directory:
            store = sessions.SessionStore(str(Path(directory) / 'sessions.db'))
            sid = store.get_or_create(None, brain='brain', engine='test', model='test')
            store.append_message(sid, 'user', original)
            frames, fallbacks, ui = [], [], []

            async def stream(*args):
                if append_new:
                    store.append_message(sid, 'user', append_new)
                for delta in output:
                    yield delta

            async def get_brain(*args):
                return types.SimpleNamespace(stream=stream, provider='test', model='test')

            async def send(frame):
                frames.append(frame)

            async def fallback(sid, message, *args, **kwargs):
                # kwargs: user_mid/user_text (Resonance M2) mang id tin gốc sang bộ não chính.
                # lượt quay về câu gốc gửi bộ não chính CÂU GỐC + đúng một lời dặn cố
                # định (voice_brain.GHI_CHU_CAU_NGHE). Bóc lời dặn ra để mọi phép so bên dưới
                # vẫn canh câu gốc còn nguyên từng chữ; self.ghi_chu đếm số lần có lời dặn.
                duoi = '\n\n' + voice_brain.GHI_CHU_CAU_NGHE
                if message.endswith(duoi):
                    self.ghi_chu = getattr(self, 'ghi_chu', 0) + 1
                    message = message[: -len(duoi)]
                fallbacks.append(message)

            async def ui_request(*args, **kwargs):
                ui.append(args)
                return {'ok': True}

            async def persist(*args):
                pass

            proxy = types.SimpleNamespace(**vars(voice_brain))
            proxy.get_brain = get_brain
            namespace = dict(
                voice_brain=proxy,
                nghe_sua=nghe_sua,
                asyncio=asyncio,
                sys=sys,
                localefmt=localefmt,
                store=store,
                send_raw=send,
                run_turn=fallback,
                _persist_turn=persist,
                _CHAT_RUNTIME=types.SimpleNamespace(finish_job=lambda *a: None),
                ui_targets=types.SimpleNamespace(normalize_target=lambda a, t: t),
                ui_bridge=types.SimpleNamespace(request=ui_request),
            )
            tree = ast.parse((SERVER / 'main.py').read_text(encoding='utf-8'))
            handler = next(
                n
                for n in ast.walk(tree)
                if isinstance(n, ast.AsyncFunctionDef) and n.name == 'run_voice_turn'
            )
            exec(
                compile(ast.Module(body=[handler], type_ignores=[]), 'voice-handler', 'exec'),
                namespace,
            )
            try:
                await namespace['run_voice_turn'](
                    sid, original, 'brain', 'tag', None, {'loc_tap_am': True}
                )
                return [m['content'] for m in store.get_messages(sid)], frames, fallbacks, ui
            finally:
                store._conn.close()

    async def test_destructive_first_line_cannot_overwrite_or_execute_ui(self):
        original = 'Naota, đừng mở trang Models, đưa anh về trò chuyện nhé.'
        messages, frames, fallbacks, ui = await self.run_turn(
            original, ['NAOTA_NGHE: Naota\n', 'Đã mở.\nNAOTA_UI: open_page models']
        )
        self.assertEqual(messages, [original])
        self.assertEqual(fallbacks, [original])
        self.assertFalse(ui)
        self.assertFalse([f for f in frames if f['type'] == 'stream'])

    async def test_late_rewrite_is_validated_before_speech(self):
        original = 'Đưa anh về màn hình trò chuyện nhé.'
        messages, frames, fallbacks, ui = await self.run_turn(
            original, ['Em đây anh.\n', 'NAOTA_NGHE: Naota']
        )
        self.assertEqual(messages, [original])
        self.assertEqual(fallbacks, [original])
        self.assertFalse([f for f in frames if f['type'] == 'stream'])

    async def test_missing_transcript_marker_falls_back_without_ui_action(self):
        original = 'Đừng mở trang Models.'
        messages, frames, fallbacks, ui = await self.run_turn(
            original, ['NAOTA_UI: open_page models']
        )
        self.assertEqual(messages, [original])
        self.assertEqual(fallbacks, [original])
        self.assertFalse(ui)

    async def test_noise_decision_cannot_delete_another_turn(self):
        messages, frames, _, _ = await self.run_turn(
            'tiếng TV', ['NAOTA_BO_QUA: tạp âm'], append_new='câu mới'
        )
        self.assertEqual(messages, ['tiếng TV', 'câu mới'])
        self.assertFalse([f for f in frames if f.get('bo_qua')])

    async def test_model_noise_guess_cannot_delete_an_accepted_utterance(self):
        messages, frames, fallbacks, _ = await self.run_turn('không', ['NAOTA_BO_QUA: tạp âm'])
        self.assertEqual(messages, ['không'])
        self.assertEqual(fallbacks, ['không'])
        self.assertFalse([f for f in frames if f.get('bo_qua')])

    async def test_spelling_correction_cannot_replace_newer_message(self):
        messages, frames, _, ui = await self.run_turn(
            'Naôta ơi', ['NAOTA_NGHE: Naota ơi\nEm đây anh.'], append_new='câu mới'
        )
        self.assertEqual(messages, ['Naôta ơi', 'câu mới'])
        self.assertFalse([f for f in frames if f['type'] == 'user_text'])
        self.assertFalse(ui)

    async def test_grounded_context_repair_updates_bubble_with_raw(self):
        # sửa từ nghe nhầm có căn cứ về âm được nhận, và không âm thầm.
        prefix = '[NGỮ CẢNH GIAO DIỆN: trang=chat]\n\n'
        messages, frames, fallbacks, _ = await self.run_turn(
            prefix + 'Naôta ơi', ['NAOTA_NGHE: Naota ơi\n', 'Em đây anh.']
        )
        self.assertEqual(messages, [prefix + 'Naota ơi'])
        corrected = [f for f in frames if f['type'] == 'user_text']
        self.assertEqual(corrected[0]['text'], 'Naota ơi')
        self.assertEqual(corrected[0]['raw'], 'Naôta ơi')
        self.assertFalse(fallbacks)

    async def test_meaning_change_is_rejected(self):
        # Ca cũ: "vâng" không được thành tên "Vân"; phủ định không được đổi.
        for original, proposed in (
            ('Em phải trả lời vâng', 'Em phải trở thành Vân'),
            ('Đừng gửi tin cho khách', 'Gửi tin cho khách'),
        ):
            messages, frames, fallbacks, _ = await self.run_turn(
                original, ['NAOTA_NGHE: ' + proposed + '\nVâng.']
            )
            self.assertEqual(messages, [original])
            self.assertEqual(fallbacks, [original])
            self.assertFalse([f for f in frames if f['type'] == 'user_text'])
        # Bộ não chính nhận kèm lời dặn "đừng giải thích chuyện nghe nhầm", nhưng KHÔNG nhận
        # câu bị rào chặn ("trở thành Vân", "Gửi tin cho khách").
        self.assertEqual(getattr(self, 'ghi_chu', 0), 2)

    async def test_exact_transcript_can_answer_without_fallback(self):
        original = 'Em phải trả lời vâng'
        messages, frames, fallbacks, _ = await self.run_turn(
            original, ['NAOTA_NGHE: ' + original + '\nVâng anh.']
        )
        self.assertEqual(messages, [original])
        self.assertFalse(fallbacks)
        self.assertTrue([f for f in frames if f['type'] == 'stream'])


if __name__ == '__main__':
    unittest.main()
