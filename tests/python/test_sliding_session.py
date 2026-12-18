"""Using a sign-in session keeps it alive (sliding expiry).

    python tests/run.py sliding_session      (no network)

Owner report 2026-11-10: images in chat stopped loading in a PC tab. The session had been made
exactly 30 days before and died on that day no matter how much Naota was in use, and the browser
dropped its cookie at the same instant. The tab kept chatting over its open WebSocket while every
HTTP request, images included, came back 401.

What must hold:
1. A session less than a day old is left alone (no disk write on every request).
2. A live session older than a day is stamped again and so lives another 30 days.
3. An expired or unknown session is never brought back.
4. The device list still shows when the device first signed in.
5. The auth guard sends a new cookie on renewal, except when the request just ended the session
   (/auth/logout).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-sliding-')

import config as c  # noqa: E402

DAY = 86400
failed_names = []


def check(name, passed):
    print(('ok   ' if passed else 'FAIL ') + name)
    if not passed:
        failed_names.append(name)


def stamp_of(token):
    return c.SESSIONS[c._session_key(token)]


def set_stamp(token, when):
    c.SESSIONS[c._session_key(token)] = when


# A session made just now.
token = c.new_session()
check('fresh session is valid', c.valid_session(token))
check('fresh session is not renewed', not c.renew_session(token))

# The same session, pretending it was made 29 days ago.
signed_in_at = time.time() - 29 * DAY
set_stamp(token, signed_in_at)
check('29-day-old session is renewed', c.renew_session(token))
check('renewed session carries a fresh timestamp', time.time() - stamp_of(token) < 5)
check('a second call the same day does nothing', not c.renew_session(token))
set_stamp(token, stamp_of(token) - 2 * DAY)  # 31 days after sign-in, last renewed on day 29
check('used on day 29, still valid on day 31', c.valid_session(token))

own_rows = [row for row in c.list_sessions() if row['id'] == c.session_id(token)]
check(
    'device list keeps the original sign-in time',
    bool(own_rows) and abs(own_rows[0]['created'] - signed_in_at) < 2,
)
saved_sessions = json.loads((c.STATE_DIR / '.sessions.json').read_text(encoding='utf-8'))
check('renewal survives a restart (written to disk)', c._session_key(token) in saved_sessions)

# A session that lapsed before anyone used it again.
lapsed = c.new_session()
set_stamp(lapsed, time.time() - 31 * DAY)
check('expired session is not revived', not c.renew_session(lapsed))
check('expired session stays invalid', not c.valid_session(lapsed))
check(
    'unknown or empty token is not renewed',
    not c.renew_session('nope') and not c.renew_session(''),
)

# The HTTP auth guard in main.py does the renewing.
main_source = open(os.path.join(SERVER, 'main.py'), encoding='utf-8').read()
guard_body = main_source[
    main_source.index('async def _auth_guard') : main_source.index('def _bearer(')
]
check('auth guard renews the session', 'cfgmod.renew_session(' in guard_body)
check(
    'auth guard re-issues the cookie only while the session is still valid',
    'if renewed and cfgmod.valid_session(renewed):' in guard_body
    and '_session_cookie(response, renewed, request)' in guard_body,
)

if failed_names:
    raise SystemExit(f'{len(failed_names)} check(s) failed')
print('all ok')
