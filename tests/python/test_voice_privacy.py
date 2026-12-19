"""The voice privacy filter strips what the user said out of uvicorn access lines.

Other routes and the status code must still show up untouched in the log.
"""

from _paths import SERVER  # noqa: F401
import logging
import unittest
import voice_privacy

LOOPBACK = '127.0.0.1'

# Each pair: the URL a client asked for, then the path the log line is allowed to carry.
CASES = (
    ('/tts?text=private+words&voice=vi', '/tts'),
    ('/tts?text=secret%20words', '/tts'),
    ('/health', '/health'),
    ('/tts/voices', '/tts/voices'),
)


def make_get_record(url):
    """Build the record uvicorn would emit for a successful GET of `url`."""
    template = '%s - "%s %s HTTP/%s" %d'
    values = (LOOPBACK, 'GET', url, '1.1', 200)
    return logging.LogRecord('uvicorn.access', logging.INFO, '', 1, template, values, None)


def filters_of_kind(logger_name, kind):
    return [item for item in logging.getLogger(logger_name).filters if isinstance(item, kind)]


class VoicePrivacyFilterTest(unittest.TestCase):
    def test_tts_query_redacted_without_hiding_status_or_other_routes(self):
        for url, expected_path in CASES:
            record = make_get_record(url)
            # filter() must keep the line (True); it only cuts the query string off.
            kept = voice_privacy.VoiceAccessFilter().filter(record)
            self.assertTrue(kept)
            line = record.getMessage()
            self.assertEqual(line, f'{LOOPBACK} - "GET {expected_path} HTTP/1.1" 200')

    def test_install_is_idempotent(self):
        for _ in range(2):
            voice_privacy.install()
        attached = filters_of_kind('uvicorn.access', voice_privacy.VoiceAccessFilter)
        self.assertEqual(len(attached), 1)


if __name__ == '__main__':
    unittest.main()
