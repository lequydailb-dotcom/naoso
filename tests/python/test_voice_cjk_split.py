"""A Japanese or Chinese reply is cut into sentences before it goes to the speaker.

    python tests/run.py voice_cjk_split

CJK full stops such as `。！？` are written without a following space. The old splitter needed
punctuation and then whitespace, so a Japanese paragraph stayed in one piece, the whole reply was
sent to TTS at once, and the first sound came much too late.
"""

from _paths import ROOT, SERVER  # noqa: F401
import unittest

import voice_brain

OPENING = '今日は晴れです。'
WHOLE_REPLY = OPENING + '売上は十二万円でした。明日も頑張ります！'


def pieces(text):
    """Split `text` starting at 0; gives back the sentences ready to speak and where it stopped."""
    return voice_brain.split_speakable(text, 0)


class CjkSentenceSplitTests(unittest.TestCase):
    def test_a_finished_reply_is_used_up(self):
        ready, stop = pieces(WHOLE_REPLY)
        self.assertEqual(''.join(ready), WHOLE_REPLY)
        self.assertEqual(stop, len(WHOLE_REPLY))

    def test_a_half_sentence_waits(self):
        ready, stop = pieces(OPENING + '売上は')
        self.assertEqual(ready, [OPENING])
        self.assertEqual(stop, len(OPENING))

    def test_version_numbers_are_not_sentence_ends(self):
        ready, _stop = pieces('Bản 1.2.3 đã ra')
        self.assertEqual(ready, [])


if __name__ == '__main__':
    unittest.main()
