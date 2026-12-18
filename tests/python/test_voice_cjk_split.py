"""Spoken replies in Japanese or Chinese get split into sentences before they reach the speaker.

    python tests/run.py voice_cjk_split

Full stops like `。！？` are never followed by a space. The earlier splitter wanted punctuation
plus whitespace, so a Japanese paragraph was never cut: the whole reply went to TTS in one piece
and the first audio arrived far too late.
"""

from _paths import ROOT, SERVER  # noqa: F401
import unittest

import voice_brain

JAPANESE_REPLY = '今日は晴れです。売上は十二万円でした。明日も頑張ります！'
FIRST_SENTENCE = '今日は晴れです。'


def split_from_start(text):
    """Run the splitter on `text` from offset 0, returning (sentences, next offset)."""
    return voice_brain.split_speakable(text, 0)


class SplitSpeakableTests(unittest.TestCase):
    def test_complete_reply_is_consumed_whole(self):
        sentences, offset = split_from_start(JAPANESE_REPLY)
        self.assertEqual(''.join(sentences), JAPANESE_REPLY)
        self.assertEqual(offset, len(JAPANESE_REPLY))

    def test_unfinished_tail_is_held_back(self):
        sentences, offset = split_from_start(FIRST_SENTENCE + '売上は')
        self.assertEqual(sentences, [FIRST_SENTENCE])
        self.assertEqual(offset, len(FIRST_SENTENCE))

    def test_dots_inside_a_version_do_not_end_a_sentence(self):
        sentences, _ = split_from_start('Bản 1.2.3 đã ra')
        self.assertEqual(sentences, [])


if __name__ == '__main__':
    unittest.main()
