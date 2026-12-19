"""One-button GitHub sign-in: the device flow of the NAOTA GitHub App.

Run with: python tests/run.py github_oauth
(offline: a local fake GitHub stands in for both github.com and the API)

Covered:
  1. Start asks GitHub for a code with Naota's client id and returns what the card displays.
  2. Polling honours GitHub's interval (an early poll never reaches GitHub); `slow_down` stretches it.
  3. An approved sign-in stores the token encrypted with source "app"; status never exposes it and
     reports installs.
  4. Cancelling on GitHub, an expired code and a poll with nothing started all end with a plain reason.
  5. An expiring token is renewed with its refresh token; a refused renewal means signed out.
  6. The poll route keeps the token on the server and never sends it to the browser.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-gh-oauth-')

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

failed_checks = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_checks.append(label)


def skip_wait():
    """Pretend the polling interval has already elapsed."""
    github_oauth._pending['next_at'] = 0


def reset_fake_device(**overrides):
    state = {
        'pending': 1,
        'slow': False,
        'deny': False,
        'expires_in': 0,
        'refresh_token': '',
        'refreshed_token': '',
        'polls': 0,
    }
    state.update(overrides)
    fake.device.update(state)
    fake.device['client_ids'].clear()


def stored_settings_text():
    return json.dumps(json.loads(config.SETTINGS_PATH.read_text(encoding='utf-8')))


def poll_status():
    return github_oauth.poll()['status']


def expire_token():
    config.update_settings({'github': {'expires_at': time.time() - 5}})


# Part 1: start.
# Without a registered app the card only offers a token, and the button never reaches GitHub.
check(
    'sign-in is off while no app is registered',
    github_oauth.available() is False and github_repos.status()['app_signin'] is False,
)
try:
    github_oauth.start()
    check('start without an app explains it', False)
except github_oauth.OAuthError as error:
    check(
        'start without an app explains it', 'token' in str(error) and not fake.device['client_ids']
    )
os.environ['NAOTA_GITHUB_CLIENT_ID'] = 'Iv23test-client'
check(
    "the app's client id is read from the environment",
    github_oauth.client_id() == 'Iv23test-client' and github_oauth.available() is True,
)
check(
    'repos are chosen on the NAOTA app page',
    github_oauth.install_url() == 'https://github.com/apps/naota/installations/new',
)
reset_fake_device(pending=2, slow=True)
device = github_oauth.start()
check('start returns the code to enter', device['user_code'] == 'ABCD-1234')
check(
    'start returns the page to enter it on',
    device['verification_uri'] == 'https://github.com/login/device',
)
check("start sends the app's client id", fake.device['client_ids'] == ['Iv23test-client'])
check('the device code stays on the server', 'dev-123' not in json.dumps(device))

# Part 2: the interval.
check('a poll before the interval is pending', poll_status() == 'pending')
check('... and never reaches GitHub', fake.device['polls'] == 0)
skip_wait()
check('slow_down counts as pending', poll_status() == 'pending')
check('slow_down stretches the interval', github_oauth._pending['interval'] == 2)
check('the next poll waits accordingly', github_oauth._pending['next_at'] > time.time() + 1)
skip_wait()
check('authorization_pending counts as pending', poll_status() == 'pending')

# Part 3: approved.
skip_wait()
approved = github_oauth.poll()
check(
    'an approved sign-in hands over the token',
    approved['status'] == 'done' and approved['token']['access_token'] == GOOD_TOKEN,
)
check('nothing is left pending after a finished sign-in', github_oauth.pending() is False)
status = github_repos.connect_app(approved['token'])
check(
    'the connection is saved as an app sign-in', status['connected'] and status['source'] == 'app'
)
check('the login is shown', status['login'] == 'tester')
check('an app token is not flagged for missing scopes', status['missing'] == [])
# Real GitHub sends an EMPTY X-OAuth-Scopes header for GitHub App tokens (every sign-in used to
# say "missing repo, workflow"). Empty must mean "nothing to check", not "nothing granted".
fake.scopes = ''
status = github_repos.connect_app(approved['token'])
check('an empty scopes header on an app token is not flagged either', status['missing'] == [])
connection = github_repos._read_conn()
connection['missing'] = ['repo', 'workflow']
github_repos._write_conn(connection)
check(
    'a stale missing-scopes flag stored for an app sign-in is hidden',
    github_repos.status()['missing'] == [],
)
fake.scopes = None
check('status says the app is installed somewhere', status['installs'] == 1)
check('status includes the install link', 'naota' in status['install_url'])
check('status never returns the token', GOOD_TOKEN not in json.dumps(status))
check('the token is not stored in clear text', GOOD_TOKEN not in stored_settings_text())
check('Naota uses the app token for GitHub', github_repos.token() == GOOD_TOKEN)
fake.installs = 0
github_repos._INSTALL_CACHE.update(at=0.0, n=-1)
check('signed in with no repo chosen is reported', github_repos.status()['installs'] == 0)
fake.installs = 1
github_repos.disconnect()
check(
    'disconnect forgets the app token',
    github_repos.status()['connected'] is False and github_repos.token() == '',
)

# Part 4: failures.
reset_fake_device(pending=0, deny=True)
github_oauth.start()
skip_wait()
denied = github_oauth.poll()
check(
    'cancelling on GitHub ends the sign-in with a reason',
    denied['status'] == 'error' and denied['error'],
)
check('... and clears it', github_oauth.pending() is False)
check('a poll with nothing started is an error', poll_status() == 'error')
reset_fake_device()
github_oauth.start()
github_oauth._pending['expires_at'] = time.time() - 1
check('an expired code is an error', poll_status() == 'error')
reset_fake_device()
github_oauth.start()
github_oauth.cancel()
check('cancel drops the pending sign-in', github_oauth.pending() is False)

# Part 5: expiring tokens.
reset_fake_device(
    pending=0, expires_in=28800, refresh_token='ghr_first', refreshed_token='ghu_renewed'
)
github_oauth.start()
skip_wait()
approved = github_oauth.poll()
check('an expiring token keeps its expiry', approved['token']['expires_at'] > time.time())
github_repos.connect_app(approved['token'])
check('the refresh token is not stored in clear text', 'ghr_first' not in stored_settings_text())
check('a fresh token is used as is', github_repos.token() == GOOD_TOKEN)
expire_token()
check('an expired token is renewed', github_repos.token() == 'ghu_renewed')
connection = github_repos._read_conn()
check(
    'the renewed token and its new refresh token are kept',
    connection['token'] == 'ghu_renewed' and connection['refresh_token'] == 'ghr_next',
)
expire_token()
fake.device['refreshed_token'] = ''
check(
    'a refused renewal means signed out',
    github_repos.token() == '' and github_repos.status()['connected'] is False,
)
github_repos.disconnect()

# Part 6: the routes.
try:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import routes.github as github_routes
except Exception as error:  # pragma: no cover
    print(f'skip route checks: {type(error).__name__}: {error}')
else:
    app = FastAPI()
    github_routes.register(app, github_routes.GitHubDeps(brain_root=lambda brain: brain))
    client = TestClient(app)

    def post(path):
        return client.post(path).json()

    reset_fake_device(pending=1)
    reply = post('/github/oauth/start')
    check('the start route returns the code', reply['ok'] and reply['user_code'] == 'ABCD-1234')
    skip_wait()
    reply = post('/github/oauth/poll')
    check('the poll route reports pending', reply['ok'] and reply['status'] == 'pending')
    skip_wait()
    reply = post('/github/oauth/poll')
    check(
        'the poll route connects',
        reply['ok'] and reply['status'] == 'connected' and reply['source'] == 'app',
    )
    check(
        'the poll route never sends the token to the browser', GOOD_TOKEN not in json.dumps(reply)
    )
    reply = post('/github/oauth/poll')
    check('polling again after success is a plain error', reply['ok'] is False and reply['error'])
    check('the cancel route answers', post('/github/oauth/cancel')['ok'] is True)

fake.close()
print(f'\n{"FAILED " + str(len(failed_checks)) if failed_checks else "all ok"}')
sys.exit(1 if failed_checks else 0)
