"""Strip the query string of /tts requests before uvicorn writes its access log.

The text to be spoken travels in the query string, so without this every sentence the
assistant reads aloud would end up in the server log in plain text.
"""

import logging

_ACCESS_LOGGER_NAME = 'uvicorn.access'
_SPOKEN_ROUTE = '/tts'
# uvicorn's access record carries exactly these five positional values:
# client address, method, full path, HTTP version, status code.
_ACCESS_ARG_COUNT = 5


class VoiceAccessFilter(logging.Filter):
    def filter(self, record):
        values = record.args
        if not isinstance(values, tuple) or len(values) != _ACCESS_ARG_COUNT:
            return True
        full_path = values[2]
        if isinstance(full_path, str) and full_path.split('?', 1)[0] == _SPOKEN_ROUTE:
            record.args = values[:2] + (_SPOKEN_ROUTE,) + values[3:]
        # The line is always kept; only its path gets scrubbed.
        return True


def install():
    access_log = logging.getLogger(_ACCESS_LOGGER_NAME)
    present = [f for f in access_log.filters if isinstance(f, VoiceAccessFilter)]
    if not present:
        access_log.addFilter(VoiceAccessFilter())
