"""Offline guards that keep the user's words intact through transcript fixing. No account, no API."""

from _paths import ROOT, SERVER  # noqa: F401

import unittest

import nghe_sua
import voice_brain

HOTWORD = 'Naota'

# Common words that only sound close to a hotword; they must come out exactly as said.
SOUND_ALIKES = {
    'gia vị trong bếp': ['Naota'],
    'đừng xóa': ['Dung'],
    'bật nhạc': ['Bat'],
    'xóa file': ['Xoa'],
}
VERBATIM = ('mở file Naôta.txt', 'https://naôta.com', 'email naôta@example.com')

# "Fixes" from the model that lose the request, flip a no, alter a number, shuffle or add an
# action, or fuse words. Each must be turned down and the original kept.
REJECTED = (
    ('Naota mở lịch ngày mai giúp tôi', 'Naota'),
    ('Naota không gửi báo cáo cho khách', 'Naota gửi báo cáo cho khách'),
    ('Naota bật đèn', 'Naota tắt đèn'),
    ('chuyển 15 triệu vào ngày 20', 'chuyển 50 triệu vào ngày 20'),
    ('chuyển hai triệu', 'chuyển ba triệu'),
    ('nhắc tôi lúc 15:30', 'nhắc tôi lúc 1530'),
    ('không mở trang cài đặt', 'mở trang cài đặt'),
    ('mở trang cài đặt', 'không mở trang cài đặt'),
    ('Naota đọc email rồi mở lịch', 'Naota mở lịch rồi đọc email'),
    ('Naota mở lịch', 'Naota mở lịch rồi xóa email'),
    ('không gửi', 'khônggửi'),
    ('chuyển -15 triệu', 'chuyển 15 triệu'),
    ('giảm 15%', 'giảm 15'),
)
# Spelling and punctuation only; these are accepted even when the result is shorter.
ACCEPTED = (
    ('Naôta mở lịch', 'Naota mở lịch'),
    ('Nau ta ơi mở lịch', 'Naota ơi mở lịch'),
    ('mở Open Router', 'mở OpenRouter'),
    ('Naota mở lịch', 'Naota, mở lịch.'),
)
LITERAL_EDITS = (
    ('mở Naôta.txt', 'mở Naota.txt'),
    ('xem https://naôta.com', 'xem https://naota.com'),
    ('email naôta@example.com', 'email naota@example.com'),
)

EDITOR_FILE_BLOCK = (
    '[FILE ĐANG MỞ trong trình sửa của Naota: /data/brain/ghi-chu.md\n'
    'Đây là file người dùng ĐANG LÀM VIỆC TRÊN ĐÓ - coi như đầu vào của cuộc trò '
    'chuyện này. Đọc nó trước khi trả lời. Khi được yêu cầu sửa/viết thêm/dọn lại mà '
    'không nói rõ file nào thì ghi thẳng vào chính file này.]\n\n'
)
VOICE_CHANNEL_BLOCK = '[NGỮ CẢNH GIAO DIỆN: kênh=giọng]\n\n'


def model_fix(original, proposed):
    return voice_brain.safe_transcript_rewrite(original, proposed)


def local_fix(text, hotwords=(HOTWORD,)):
    return nghe_sua.sua(text, list(hotwords))


class LocalCorrections(unittest.TestCase):
    def test_ordinary_words_are_not_hotword_candidates(self):
        for text, hotwords in SOUND_ALIKES.items():
            with self.subTest(text=text):
                self.assertEqual(local_fix(text, hotwords), text)

    def test_file_names_and_urls_are_verbatim(self):
        for text in VERBATIM:
            with self.subTest(text=text):
                self.assertEqual(local_fix(text), text)

    def test_ui_context_is_not_speech(self):
        # The selection quoted in the UI block stays as is; only the spoken part after it is fixed.
        block = '[NGỮ CẢNH GIAO DIỆN: chọn="Naôta ơi"; kênh=giọng]\n\n'
        self.assertEqual(local_fix(block + 'Naôta ơi'), block + 'Naota ơi')


class ModelCorrections(unittest.TestCase):
    def test_discards_neither_request_nor_constraints(self):
        for original, proposed in REJECTED:
            with self.subTest(original=original, proposed=proposed):
                self.assertEqual(model_fix(original, proposed), original)

    def test_local_spelling_corrections_may_be_shorter(self):
        for original, proposed in ACCEPTED:
            with self.subTest(original=original):
                self.assertEqual(model_fix(original, proposed), proposed)

    def test_preserves_ui_context_while_correcting_only_speech(self):
        block = '[NGỮ CẢNH GIAO DIỆN: trang=models; chọn="bản 200"; kênh=giọng]\n\n'
        self.assertEqual(
            model_fix(block + 'Naôta mở lịch', 'Naota mở lịch'), block + 'Naota mở lịch'
        )
        self.assertEqual(model_fix(block + 'Naota mở lịch', 'Naota'), block + 'Naota mở lịch')

    def test_model_cannot_inject_or_change_ui_context(self):
        spoken = 'Naôta mở lịch'
        self.assertEqual(
            model_fix(spoken, '[NGỮ CẢNH GIAO DIỆN: trang=files] Naota mở lịch'), spoken
        )

    def test_open_file_block_is_not_speech(self):
        # When a file is open in the editor the dashboard puts its block before the UI context.
        # That block was once taken as speech, so a NAOTA_NGHE line (speech only) seemed to drop
        # words, was refused, and the turn silently went to the main brain (seen for real:
        # Antigravity was selected but Claude answered the voice turn).
        for prefix in (EDITOR_FILE_BLOCK + VOICE_CHANNEL_BLOCK, EDITOR_FILE_BLOCK):
            with self.subTest(prefix=prefix[:30]):
                said = 'nghe anh nói chưa'
                self.assertEqual(nghe_sua.split_ui_context(prefix + said), (prefix, said))
                self.assertEqual(
                    model_fix(prefix + said, 'Nghe anh nói chưa?'), prefix + 'Nghe anh nói chưa?'
                )
                self.assertEqual(local_fix(prefix + 'Naôta ơi'), prefix + 'Naota ơi')

    def test_model_cannot_rewrite_literal_identifiers(self):
        for original, proposed in LITERAL_EDITS:
            with self.subTest(original=original):
                self.assertEqual(model_fix(original, proposed), original)


if __name__ == '__main__':
    unittest.main()
