"""voice_privacy keeps spoken text out of the access log without touching other routes."""

from _paths import SERVER  # noqa: F401
import logging
import unittest
import voice_privacy

ACCESS_FORMAT = '%s - "%s %s HTTP/%s" %d'

# (requested path, path the access log may show)
LOGGED_PATHS = [
    ('/tts?text=private+words&voice=vi', '/tts'),
    ('/tts?text=secret%20words', '/tts'),
    ('/health', '/health'),
    ('/tts/voices', '/tts/voices'),
]


def access_record(path):
    """A uvicorn access-log record for a GET of `path` answered with 200."""
    args = ('127.0.0.1', 'GET', path, '1.1', 200)
    return logging.LogRecord('uvicorn.access', logging.INFO, '', 1, ACCESS_FORMAT, args, None)


class AccessPrivacy(unittest.TestCase):
    def test_tts_query_redacted_without_hiding_status_or_other_routes(self):
        for requested, shown in LOGGED_PATHS:
            record = access_record(requested)
            # The record is kept (filter returns True); only its query string is dropped.
            self.assertTrue(voice_privacy.VoiceAccessFilter().filter(record))
            self.assertEqual(record.getMessage(), f'127.0.0.1 - "GET {shown} HTTP/1.1" 200')

    def test_install_is_idempotent(self):
        voice_privacy.install()
        voice_privacy.install()
        access_filters = logging.getLogger('uvicorn.access').filters
        installed = [f for f in access_filters if isinstance(f, voice_privacy.VoiceAccessFilter)]
        self.assertEqual(len(installed), 1)


if __name__ == '__main__':
    unittest.main()
