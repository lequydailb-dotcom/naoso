"""One-button GitHub sign-in: the device flow of the NAOTA GitHub App.

    python tests/run.py github_oauth      (offline: one local fake serves both github.com and the API)

Covered:
  1. Start asks GitHub for a code using the Naota app's client id and returns what the card
     displays.
  2. Polling keeps to GitHub's interval (an early poll never reaches GitHub) and `slow_down`
     stretches it.
  3. An approved sign-in stores the token encrypted with source "app"; status never returns it
     and reports installations.
  4. Cancel on GitHub, an expired code, and a poll with nothing started each end with a plain
     reason.
  5. An expiring token is renewed with its refresh token; a refused renewal reads as signed out.
  6. The poll route keeps the token on the server and never sends it to the browser.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import sys
import tempfile
import time

_STATE = tempfile.mkdtemp(prefix='naota-gh-oauth-')
os.environ['NAOTA_STATE_DIR'] = _STATE

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from _fake_github import FakeGitHub, GOOD_TOKEN  # noqa: E402

fake = FakeGitHub(scopes=None)  # GitHub App tokens come without an X-OAuth-Scopes header
os.environ['NAOTA_GITHUB_API'] = fake.url
os.environ['NAOTA_GITHUB_WEB'] = fake.url

import config  # noqa: E402
import github_oauth  # noqa: E402
import github_repos  # noqa: E402

_failures = []


def expect(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _failures.append(name)


CLIENT_ID = 'Iv23test-client'
DEVICE_DEFAULTS = {
    'pending': 1,
    'slow': False,
    'deny': False,
    'expires_in': 0,
    'refresh_token': '',
    'refreshed_token': '',
    'polls': 0,
}


def interval_elapsed():
    """Pretend the wait between polls is over."""
    github_oauth._pending['next_at'] = 0


def reset_device(**overrides):
    """Reset the fake device endpoint; `pending` is how many polls answer 'still pending'."""
    fake.device.update({**DEVICE_DEFAULTS, **overrides})
    fake.device['client_ids'].clear()


def poll_now():
    interval_elapsed()
    return github_oauth.poll()


def stored_settings_text():
    return json.dumps(json.loads(config.SETTINGS_PATH.read_text(encoding='utf-8')))


def expire_stored_token():
    config.update_settings({'github': {'expires_at': time.time() - 5}})


# -- 1. Start --
# With no app registered, the card only offers a token and the button never calls GitHub.
expect(
    'with no app registered the sign-in is off',
    github_oauth.available() is False and github_repos.status()['app_signin'] is False,
)
try:
    github_oauth.start()
    expect('start without an app says so', False)
except github_oauth.OAuthError as error:
    expect('start without an app says so', 'token' in str(error) and not fake.device['client_ids'])

os.environ['NAOTA_GITHUB_CLIENT_ID'] = CLIENT_ID
expect(
    "the app's client id comes from the environment",
    github_oauth.client_id() == CLIENT_ID and github_oauth.available() is True,
)
expect(
    'repos are picked on the NAOTA app page',
    github_oauth.install_url() == 'https://github.com/apps/naota/installations/new',
)
reset_device(pending=2, slow=True)
device = github_oauth.start()
expect('start returns the code to type', device['user_code'] == 'ABCD-1234')
expect(
    'start returns the page to type it on',
    device['verification_uri'] == 'https://github.com/login/device',
)
expect("start sends the app's client id", fake.device['client_ids'] == [CLIENT_ID])
expect('the device code stays in the server', 'dev-123' not in json.dumps(device))

# -- 2. Polling interval --
expect('a poll before the interval is pending', github_oauth.poll()['status'] == 'pending')
expect('... and never reaches GitHub', fake.device['polls'] == 0)
expect('slow_down reads as pending', poll_now()['status'] == 'pending')
expect('slow_down lengthens the interval', github_oauth._pending['interval'] == 2)
expect('the next poll waits for it', github_oauth._pending['next_at'] > time.time() + 1)
expect('authorization_pending reads as pending', poll_now()['status'] == 'pending')

# -- 3. Approved --
outcome = poll_now()
expect(
    'an approved sign-in hands the token over',
    outcome['status'] == 'done' and outcome['token']['access_token'] == GOOD_TOKEN,
)
expect('a finished sign-in leaves nothing pending', github_oauth.pending() is False)
status = github_repos.connect_app(outcome['token'])
expect(
    'the connection is stored as signed in with the app',
    status['connected'] and status['source'] == 'app',
)
expect('the login is shown', status['login'] == 'tester')
expect('an app token is not flagged for missing scopes', status['missing'] == [])
# Real GitHub sends an EMPTY X-OAuth-Scopes header with GitHub App tokens, and every sign-in
# showed "missing repo, workflow". Empty has to mean "no scopes to check", not "none granted".
fake.scopes = ''
status = github_repos.connect_app(outcome['token'])
expect('an empty scopes header on an app token is not flagged either', status['missing'] == [])
connection = github_repos._read_conn()
connection['missing'] = ['repo', 'workflow']
github_repos._write_conn(connection)
expect(
    'a stale missing-scopes flag stored for an app sign-in is not shown',
    github_repos.status()['missing'] == [],
)
fake.scopes = None
expect('status says the app is installed somewhere', status['installs'] == 1)
expect('status carries the install link', 'naota' in status['install_url'])
expect('status never returns the token', GOOD_TOKEN not in json.dumps(status))
expect('the token is not stored in clear', GOOD_TOKEN not in stored_settings_text())
expect('Naota uses the app token for GitHub', github_repos.token() == GOOD_TOKEN)
fake.installs = 0
github_repos._INSTALL_CACHE.update(at=0.0, n=-1)  # forget the cached install count
expect('signed in with no repo picked says so', github_repos.status()['installs'] == 0)
fake.installs = 1
github_repos.disconnect()
expect(
    'disconnect forgets the app token',
    github_repos.status()['connected'] is False and github_repos.token() == '',
)

# -- 4. Failures --
reset_device(pending=0, deny=True)
github_oauth.start()
outcome = poll_now()
expect(
    'Cancel on GitHub ends the sign-in with a reason',
    outcome['status'] == 'error' and outcome['error'],
)
expect('... and clears it', github_oauth.pending() is False)
expect('a poll with nothing started is an error', github_oauth.poll()['status'] == 'error')
reset_device()
github_oauth.start()
github_oauth._pending['expires_at'] = time.time() - 1
expect('an expired code is an error', github_oauth.poll()['status'] == 'error')
reset_device()
github_oauth.start()
github_oauth.cancel()
expect('cancel drops the pending sign-in', github_oauth.pending() is False)

# -- 5. Expiring tokens --
reset_device(pending=0, expires_in=28800, refresh_token='ghr_first', refreshed_token='ghu_renewed')
github_oauth.start()
outcome = poll_now()
expect('an expiring token keeps its expiry', outcome['token']['expires_at'] > time.time())
github_repos.connect_app(outcome['token'])
expect('the refresh token is not stored in clear', 'ghr_first' not in stored_settings_text())
expect('a fresh token is used as is', github_repos.token() == GOOD_TOKEN)
expire_stored_token()
expect('an expired token is renewed', github_repos.token() == 'ghu_renewed')
connection = github_repos._read_conn()
expect(
    'the renewed token and its new refresh token are kept',
    connection['token'] == 'ghu_renewed' and connection['refresh_token'] == 'ghr_next',
)
expire_stored_token()
fake.device['refreshed_token'] = ''  # GitHub now refuses the renewal
expect(
    'a refused renewal reads as signed out',
    github_repos.token() == '' and github_repos.status()['connected'] is False,
)
github_repos.disconnect()

# -- 6. HTTP routes --
try:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import routes.github as gh_routes
except Exception as error:  # pragma: no cover
    print(f'skip route checks: {type(error).__name__}: {error}')
else:
    app = FastAPI()
    gh_routes.register(app, gh_routes.GitHubDeps(brain_root=lambda b: b))
    client = TestClient(app)

    def post(path):
        return client.post(path).json()

    reset_device(pending=1)
    reply = post('/github/oauth/start')
    expect('the start route returns the code', reply['ok'] and reply['user_code'] == 'ABCD-1234')
    interval_elapsed()
    reply = post('/github/oauth/poll')
    expect('the poll route says pending', reply['ok'] and reply['status'] == 'pending')
    interval_elapsed()
    reply = post('/github/oauth/poll')
    expect(
        'the poll route connects',
        reply['ok'] and reply['status'] == 'connected' and reply['source'] == 'app',
    )
    expect(
        'the poll route never sends the token to the browser', GOOD_TOKEN not in json.dumps(reply)
    )
    reply = post('/github/oauth/poll')
    expect('polling again after success is a plain error', reply['ok'] is False and reply['error'])
    expect('cancel route answers', post('/github/oauth/cancel')['ok'] is True)

fake.close()
print(f'\n{"FAILED " + str(len(_failures)) if _failures else "all ok"}')
sys.exit(1 if _failures else 0)
