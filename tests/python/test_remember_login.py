"""The "Keep me signed in on this device" checkbox on the sign-in screen.

    python tests/run.py remember_login      (no network)

Asked for by the owner on 2026-11-14: every sign-in lasted 30 days, so signing in on a borrowed
device left Naota open there until somebody signed out by hand. With the box unticked the
session has to end once the browser closes.

What must hold:
1. Box ticked, or an older client that omits the field: a 30-day cookie as before.
2. Box unticked: a cookie without Max-Age (dropped when the browser closes) plus a session the
   server records as short.
3. A short session dies after _SHORT_SESSION_IDLE without requests and after _SHORT_SESSION_MAX
   from sign-in at the latest, since browsers that restore tabs also restore session cookies.
   Neither limit touches a remembered session.
4. A short session is never renewed, so sliding renewal cannot turn it into a 30-day cookie.
5. Changing the password from a short session keeps the new session short.
6. The flag survives a restart, and sessions created before this change count as remembered.
7. The device list shows the difference; the sign-in screen has the box, ticked by default,
   and sends its value.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-remember-')
os.environ['NAOTA_REQUIRE_LOGIN'] = '1'

from fastapi.testclient import TestClient  # noqa: E402
import config  # noqa: E402
import main  # noqa: E402

failed_labels = []
THIRTY_DAYS = 'max-age=2592000'
PASSWORD = 'matkhau123'


def check(name, condition):
    print(('ok   ' if condition else 'FAIL ') + name)
    if not condition:
        failed_labels.append(name)


client = TestClient(main.app)
settings = config.read_settings()
password_hash, salt = config.hash_password(PASSWORD)
settings['auth'] = {'username': 'admin', 'password_hash': password_hash, 'salt': salt}
config.write_settings(settings)


def sign_in(**form):
    """Start from an empty session table and sign in; return the response and the token."""
    config.clear_sessions()
    client.cookies.clear()
    reply = client.post('/auth/login', data={'username': 'admin', 'password': PASSWORD, **form})
    return reply, client.cookies.get('naota_session', '')


def cookie_header(reply):
    return reply.headers.get('set-cookie', '').lower()


def store_key(token):
    return config._session_key(token)


def idle_for(token, seconds):
    config.SESSION_META[store_key(token)]['last'] = time.time() - seconds


def created_ago(token, seconds):
    config.SESSIONS[store_key(token)] = time.time() - seconds


def change_password():
    form = {'current_password': PASSWORD, 'username': 'admin', 'password': PASSWORD}
    return client.post('/auth/password', data=form)


# --- 1. Box ticked or field absent: the 30-day cookie as before ---------------------------------
reply, token = sign_in()
check(
    'without the field the sign-in works', reply.status_code == 200 and config.valid_session(token)
)
check('without the field the cookie lasts 30 days', THIRTY_DAYS in cookie_header(reply))
check('without the field the session is remembered', config.session_remembered(token))
reply, token = sign_in(remember='1')
check('remember=1 gives the 30-day cookie', THIRTY_DAYS in cookie_header(reply))

# --- 2. Box unticked: a browser-session cookie and a short server session -----------------------
reply, token = sign_in(remember='0')
header = cookie_header(reply)
check('remember=0 still signs in', reply.status_code == 200 and config.valid_session(token))
check(
    'remember=0 cookie carries no max-age', 'naota_session=' in header and 'max-age' not in header
)
check('remember=0 cookie carries no expires', 'expires' not in header)
check('remember=0 session is recorded as short', not config.session_remembered(token))
check(
    'the dashboard is usable on a short session',
    client.get('/auth/status').json().get('authed') is True,
)

# --- 3. Idle limit and absolute limit -------------------------------------------------------------
reply, token = sign_in(remember='0')
idle_for(token, config._SHORT_SESSION_IDLE + 60)
check('a short session idle beyond the limit is over', not config.valid_session(token))
check('and it has been removed from the store', store_key(token) not in config.SESSIONS)

reply, token = sign_in(remember='0')
created_ago(token, config._SHORT_SESSION_MAX + 60)
idle_for(token, 0)
check('a short session older than the cap ends even while in use', not config.valid_session(token))

reply, token = sign_in(remember='0')
idle_for(token, config._SHORT_SESSION_IDLE - 600)
check('a short session used inside the idle limit stays valid', config.valid_session(token))

reply, token = sign_in()
created_ago(token, 3 * 86400)
config.SESSION_META.setdefault(store_key(token), {})['last'] = time.time() - 2 * 86400
check('a remembered session left idle for days stays valid', config.valid_session(token))

# --- 4. Short sessions are never renewed ----------------------------------------------------------
reply, token = sign_in(remember='0')
created_ago(token, config._SESSION_RENEW_AFTER + 60)
check('a short session past a day old is not renewed', not config.renew_session(token))
remembered_token = config.new_session()
created_ago(remembered_token, config._SESSION_RENEW_AFTER + 60)
check(
    'GUARD: a remembered session of that age does get renewed',
    config.renew_session(remembered_token),
)

# --- 5. A password change keeps the choice --------------------------------------------------------
reply, token = sign_in(remember='0')
reply = change_password()
replacement = client.cookies.get('naota_session', '')
header = cookie_header(reply)
check(
    'changing the password on a short session succeeds',
    reply.status_code == 200 and config.valid_session(replacement),
)
check(
    'the session issued after the change is still short',
    replacement != token and not config.session_remembered(replacement) and 'max-age' not in header,
)
reply, token = sign_in()
reply = change_password()
check(
    'changing the password on a remembered session keeps 30 days',
    THIRTY_DAYS in cookie_header(reply)
    and config.session_remembered(client.cookies.get('naota_session', '')),
)

# --- 6. Restarts and sessions from before the change ----------------------------------------------
reply, token = sign_in(remember='0')
meta_on_disk = json.loads((config.STATE_DIR / '.sessions_meta.json').read_text(encoding='utf-8'))
check(
    'the short flag is saved to disk',
    (meta_on_disk.get(store_key(token)) or {}).get('remember') is False,
)
reloaded = config._load_session_meta()
check(
    'the short flag is read back after a restart',
    reloaded.get(store_key(token), {}).get('remember') is False,
)
legacy_token = config.new_session('1.2.3.4', 'Mozilla/5.0')
check(
    'a session without the flag (from before the change) is remembered',
    config.session_remembered(legacy_token),
)

# --- 7. Device list and sign-in screen ------------------------------------------------------------
reply, token = sign_in(remember='0')
devices = {row['id']: row for row in config.list_sessions(token)}
check(
    'the device list flags the short session',
    devices.get(config.session_id(token), {}).get('remember') is False,
)
idle_for(token, config._SHORT_SESSION_IDLE + 60)
listed_ids = {row['id'] for row in config.list_sessions()}
check(
    'the device list leaves out a short session past its limit',
    config.session_id(token) not in listed_ids,
)


def dashboard_text(*parts):
    with open(os.path.join(ROOT, 'dashboard', *parts), encoding='utf-8') as handle:
        return handle.read()


index_html = dashboard_text('index.html')
sign_in_form = index_html[
    index_html.index('id="authOverlay"') : index_html.index('id="authSubmit"')
]
check(
    'the sign-in screen has the checkbox, ticked by default',
    'id="authRemember"' in sign_in_form
    and 'type="checkbox" id="authRemember" checked' in sign_in_form,
)
check(
    'its explanation lives in an (i) block',
    'class="info-body" hidden data-i18n="auth.remember_info"' in sign_in_form,
)
app_js = dashboard_text('app.js')
submit_handler = app_js[app_js.index("getElementById('authSubmit').addEventListener") :]
submit_handler = submit_handler[: submit_handler.index('/auth/login')]
check(
    'the sign-in button posts the choice',
    "form.append('remember'" in submit_handler and 'authRemember' in submit_handler,
)
for lang in ('vi', 'en'):
    strings = json.loads(dashboard_text('i18n', f'{lang}.json'))
    check(
        f'{lang}.json has the new labels',
        all(
            strings.get(key)
            for key in ('auth.remember', 'auth.remember_info', 'sec.not_remembered')
        ),
    )
# A browser that never held a session (the borrowed device) must not greet the user with "your sign-in
# has expired": the refused socket check only says so once this page has seen a valid session.
recheck_fn = app_js[app_js.index('async function recheckLoginAfterRefusal(') :]
recheck_fn = recheck_fn[: recheck_fn.index('\n}\n')]
check(
    "'sign-in expired' appears only after this page was signed in",
    'if (signedInHere && failure' in recheck_fn
    and 'if (str.authed) {\n\t\tsignedInHere = true;' in app_js,
)
console_js = dashboard_text('console.js')
check(
    'the device list renders the tag',
    'sess.remember === false' in console_js and "t('sec.not_remembered')" in console_js,
)

if failed_labels:
    raise SystemExit(f'{len(failed_labels)} check(s) failed')
print('all ok')
