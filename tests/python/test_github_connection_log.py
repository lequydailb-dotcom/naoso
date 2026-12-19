"""The security log records who connected, swapped or disconnected GitHub, and from where.

Run with `python tests/run.py github_connection_log`; a local fake GitHub stands in for the API.

Background (owner incident, 2026-11-22): a stranger took over the Naota account, the owner later
found GitHub signed out, and nothing told them who had done it. Since then each connect, account
swap and disconnect leaves one security log line carrying the Naota account, the real IP and the
device, and the owner gets an alert. Renewing a token is not a change and stays quiet.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import sys
import tempfile

_STATE = tempfile.mkdtemp(prefix='naota-gh-log-')
os.environ['NAOTA_STATE_DIR'] = _STATE

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from _fake_github import FakeGitHub, GOOD_TOKEN  # noqa: E402

fake = FakeGitHub()
os.environ['NAOTA_GITHUB_API'] = fake.url

import config  # noqa: E402
import github_repos  # noqa: E402
import security_log  # noqa: E402

GITHUB_EVENTS = ('github_connected', 'github_changed', 'github_disconnected')
PUBLIC_IP = '203.0.113.9'
PHONE_UA = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Safari/604.1'
failures = []


def check(label, passed, shown_on_fail=None):
    suffix = f'  {shown_on_fail}' if shown_on_fail is not None and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


def github_lines():
    """Recent security log entries about GitHub, newest first."""
    return [
        entry
        for entry in security_log.recent(200)
        if str(entry.get('event', '')).startswith('github_')
    ]


def newest_line():
    lines = github_lines()
    return lines[0] if lines else {}


def alerted_events():
    return [alert['event'] for alert in security_log.drain_alerts()]


digest, salt = config.hash_password('owner-password-123')
config.update_settings({'auth': {'username': 'owner1', 'password_hash': digest, 'salt': salt}})
check('the isolated state is used', str(config.STATE_DIR) == _STATE)

for event in GITHUB_EVENTS:
    check(
        f'{event} is a security event that alerts the owner',
        security_log.EVENTS.get(event) == 'alert',
    )

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import routes.github as gh_routes  # noqa: E402

app = FastAPI()


@app.middleware('http')
async def _mark_api_token(request: Request, call_next):
    # Mirrors main._token_ok for a caller that presented a Bearer token.
    token_id = request.headers.get('x-test-token-id')
    if token_id:
        request.state.api_token_id = token_id
    return await call_next(request)


gh_routes.register(app, gh_routes.GitHubDeps(brain_root=lambda b: b))


class _PeerAddress:
    """ASGI wrapper that makes the request arrive from `host` instead of TestClient's "testclient"."""

    def __init__(self, app, host):
        self.app = app
        self.host = host

    async def __call__(self, scope, receive, send):
        if scope.get('type') == 'http':
            scope = dict(scope, client=(self.host, 50123))
        await self.app(scope, receive, send)


client = TestClient(_PeerAddress(app, PUBLIC_IP), headers={'user-agent': PHONE_UA})
security_log.drain_alerts()


def connect(**extra):
    return client.post('/github/connect', **extra)


# 1. First connect
reply = connect(data={'token': GOOD_TOKEN}).json()
check('connecting through the route works', reply.get('ok') and reply.get('connected'), reply)
lines = github_lines()
check(
    'connecting writes one security line',
    [line['event'] for line in lines] == ['github_connected'],
    lines,
)
line = lines[0] if lines else {}
check('... with the real IP', line.get('ip') == PUBLIC_IP, line)
check('... with the device', line.get('ua') == PHONE_UA, line)
check('... with the Naota account', line.get('user') == 'owner1', line)
check('... naming the GitHub login and how it signed in', '@tester' in line.get('detail', ''), line)
check('the owner is alerted', 'github_connected' in alerted_events())

# 2. Connecting the same account again changes nothing, so nothing is logged
connect(data={'token': GOOD_TOKEN})
check('connecting the same account again writes nothing', len(github_lines()) == 1, github_lines())

# 3. A different account takes its place, through an API token this time
fake.login = 'stranger'
reply = connect(data={'token': GOOD_TOKEN}, headers={'x-test-token-id': 'tok9'}).json()
check('a different account connects', reply.get('login') == 'stranger', reply)
line = newest_line()
detail = line.get('detail', '')
check('a different account is recorded as a change', line.get('event') == 'github_changed', line)
check(
    '... naming the new account and the one it replaced',
    '@stranger' in detail and '@tester' in detail,
    line,
)
check('... and the API token that did it', line.get('user') == 'api token tok9', line)

# 4. Disconnect
reply = client.post('/github/disconnect').json()
check('disconnecting works', reply.get('ok') and reply.get('connected') is False, reply)
line = newest_line()
check('disconnecting is recorded', line.get('event') == 'github_disconnected', line)
check('... naming the account that was signed out', '@stranger' in line.get('detail', ''), line)
check(
    '... with the real IP and device',
    line.get('ip') == PUBLIC_IP and line.get('ua') == PHONE_UA,
    line,
)
check('... and the Naota account', line.get('user') == 'owner1', line)
alerts = alerted_events()
check(
    'the owner is alerted of the change and the disconnect',
    'github_changed' in alerts and 'github_disconnected' in alerts,
    alerts,
)
count_before = len(github_lines())
client.post('/github/disconnect')
check('disconnecting when nothing is connected writes nothing', len(github_lines()) == count_before)

# 5. Reusing the brain backup token, then a disconnect straight from Python
fake.login = 'tester'
config.update_settings({'backup': {'token': GOOD_TOKEN}})
connect(data={'use_backup': '1'})
line = newest_line()
check(
    'reusing the backup token is recorded',
    line.get('event') == 'github_connected' and '@tester' in line.get('detail', ''),
    line,
)
github_repos.disconnect()
line = newest_line()
check(
    'a disconnect from code without a request is still recorded',
    line.get('event') == 'github_disconnected' and line.get('source') == 'internal',
    line,
)

# 6. The token itself never lands in the log files
log_text = ''.join(
    (config.STATE_DIR / name).read_text(encoding='utf-8')
    for name in (security_log.LOG_NAME, security_log.OLD_NAME)
    if (config.STATE_DIR / name).exists()
)
check(
    'the token never reaches the security log',
    GOOD_TOKEN not in log_text and log_text.strip() != '',
)

# 7. Labels in the dashboard and alert texts on the server
i18n_dir = ROOT / 'dashboard' / 'i18n'
labels_vi = json.loads((i18n_dir / 'vi.json').read_text(encoding='utf-8'))
labels_en = json.loads((i18n_dir / 'en.json').read_text(encoding='utf-8'))
console_js = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
for event in GITHUB_EVENTS:
    key = f'sec.ev.{event}'
    check(f'{event} has a label in both languages', key in labels_vi and key in labels_en)
    check(f'{event} is listed under account changes', f"{event}: 'change'" in console_js)
    check(f'{event} has an alert text for the owner', f'"{event}": (' in main_source)

fake.close()
print(f'\n{"FAILED " + str(len(failures)) if failures else "all ok"}')
sys.exit(1 if failures else 0)
