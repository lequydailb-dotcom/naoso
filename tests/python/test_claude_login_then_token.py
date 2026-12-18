"""Connecting Claude: full sign-in first, then the long-lived token (owner's request).

    python tests/run.py claude_login_then_token     (offline, no real CLI)

The owner wants both, in that order. A single sign-in cannot provide both: a
setup-token only carries `user:inference`, while the claude.ai connectors need
the full login with `user:mcp_servers`. The card therefore runs one after the
other (tests/js/test_claude_login_then_token.js), and on the server side:
  1. the card is told whether chaining is possible (`auth_login_first`): never on
     a Mac, where the login sits in the Keychain, and never without a
     pseudo-terminal;
  2. the server can tell when a connector-capable login has no token backing it
     (`backup_missing`);
  3. the bell rings about that once per sign-in, and only after a delay, since
     the owner may still be busy with step 2.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import itertools
import json
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-claude-first-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import claude_auth  # noqa: E402
import claude_setup_token  # noqa: E402
import config as cfgmod  # noqa: E402

_failed_names = []
TOKEN = 'sk-ant-oat01-' + 'Ab3_x-' * 15 + 'Q9zK'
LOGIN_FILE = Path(tempfile.mkdtemp(prefix='naota-claude-cred-')) / '.credentials.json'
claude_auth.login_file = lambda: LOGIN_FILE

FULL_SCOPES = ('user:inference', 'user:profile', 'user:mcp_servers')
PLAN_MODE = {'claude_auth': 'subscription'}
TOKEN_MODE = {'claude_auth': 'token', 'claude_oauth_token': TOKEN}

# Each rewrite of the login file gets a slightly later mtime, so two writes in
# the same instant still look like two different refreshes.
_login_write_number = itertools.count()


def check(name, cond, extra='') -> None:
    print(('ok   ' if cond else 'FAIL ') + name + (f'  [{extra}]' if not cond and extra else ''))
    if not cond:
        _failed_names.append(name)


def write_login(scopes=FULL_SCOPES, age=0.0) -> None:
    """Write the CLI's login file the way `claude auth login` (or a refresh) does."""
    oauth = {
        'accessToken': 'a',
        'refreshToken': 'r',
        'expiresAt': int(time.time() * 1000) + 3600_000,
        'scopes': list(scopes),
    }
    LOGIN_FILE.write_text(json.dumps({'claudeAiOauth': oauth}), encoding='utf-8')
    mtime = time.time() - age + next(_login_write_number) * 1e-3
    os.utime(LOGIN_FILE, (mtime, mtime))


def store_model(model) -> None:
    cfgmod.write_settings({**cfgmod.read_settings(), 'model': model})


def saved_model():
    return cfgmod.read_settings()['model']


# Section 1: may the card chain the two sign-ins?
original_supported = claude_setup_token.supported
claude_setup_token.supported = lambda: True
check(
    'Linux with a pseudo-terminal: the full sign-in first, the token second',
    claude_auth.login_then_token(platform='linux'),
)
check(
    'CANARY: a Mac keeps the token as the one way in (its login is in the Keychain)',
    not claude_auth.login_then_token(platform='darwin'),
)
claude_setup_token.supported = lambda: False
check(
    'no pseudo-terminal (Windows): the token is pasted, as before',
    not claude_auth.login_then_token(platform='win32'),
)
claude_setup_token.supported = original_supported

# Section 2: spotting a full login with no token behind it.
write_login()
check(
    'CANARY: signed in fully, no token: the backup is missing',
    claude_auth.backup_missing({'model': PLAN_MODE}),
)
check(
    'a token saved next to it: nothing missing',
    not claude_auth.backup_missing({'model': TOKEN_MODE}),
)
check(
    'an API key runs: nothing missing',
    not claude_auth.backup_missing({'model': {'claude_auth': 'api_key', 'anthropic_api_key': 'k'}}),
)
write_login(scopes=('user:inference',))
check(
    'a login without the connector scope is not this case',
    not claude_auth.backup_missing({'model': PLAN_MODE}),
)
LOGIN_FILE.unlink()
check('no login file at all: not this case', not claude_auth.backup_missing({'model': PLAN_MODE}))

# Section 3: the reminder key. It is due only after a delay, once per sign-in,
# and only where the card actually offers the backup token button.
claude_auth.login_then_token = lambda platform=None: True
NOW = time.time()
OVERDUE = NOW - claude_auth.BACKUP_REMIND_AFTER_S - 60
write_login()


def plan_settings(**extra):
    return {'model': {**PLAN_MODE, **extra}}


def remind_key(settings):
    return claude_auth.backup_remind_key(settings, now=NOW)


check('no `since` yet: nothing due', remind_key(plan_settings()) == '')
check(
    'right after the sign-in (step 2 may be on screen): no notice yet',
    remind_key(plan_settings(claude_backup_since=NOW - 60)) == '',
)
first_key = remind_key(plan_settings(claude_backup_since=OVERDUE))
check(
    'a while later: due, keyed to that sign-in',
    first_key.startswith('claude-no-backup:'),
    first_key,
)
write_login()  # the CLI rewrites this file whenever it refreshes its access token
check(
    'CANARY: a token refresh (the CLI rewrites its login file) does not change the key',
    remind_key(plan_settings(claude_backup_since=OVERDUE)) == first_key,
)
never_due_cases = [
    (
        'once sent, never due again for that sign-in',
        plan_settings(claude_backup_since=NOW - 9999, claude_backup_reminded=True),
    ),
    (
        'the token saved: never due',
        {'model': {**TOKEN_MODE, 'claude_backup_since': NOW - 9999}},
    ),
    (
        'API key chosen (even with the key blank): never due',
        {'model': {'claude_auth': 'api_key', 'claude_backup_since': NOW - 9999}},
    ),
]
for label, settings in never_due_cases:
    check(label, remind_key(settings) == '')

claude_auth.login_then_token = lambda platform=None: False
check(
    'CANARY: where the card has no Get the backup token button (Windows), the bell stays quiet',
    remind_key(plan_settings(claude_backup_since=NOW - 9999)) == '',
)
claude_auth.login_then_token = lambda platform=None: True

backup_state = {'claude_backup_since': 1, 'claude_backup_reminded': True}
claude_auth.backup_state_reset(backup_state, since=NOW)
check(
    'a new sign-in on the card restarts the count and allows one notice',
    backup_state == {'claude_backup_since': int(NOW)},
)
claude_auth.backup_state_reset(backup_state)
check('a token saved or a disconnect clears the state', backup_state == {})

# The same rules, driven through the server's probe hook and the bell.
import main  # noqa: E402

bell_notices = []
main.inbox.add = lambda text, **kw: bell_notices.append((text, kw))
store_model(PLAN_MODE)
main._claude_backup_soon()
check(
    'the first probe that finds no backup only starts the count',
    bell_notices == [] and (saved_model().get('claude_backup_since') or 0) > 0,
)
store_model(
    {**saved_model(), 'claude_backup_since': int(NOW) - claude_auth.BACKUP_REMIND_AFTER_S - 60}
)
main._claude_backup_soon()
check(
    'CANARY: due: the probe rings the bell once, important, and marks it sent',
    len(bell_notices) == 1
    and bell_notices[0][1].get('dedup', '').startswith('claude-no-backup:')
    and bell_notices[0][1].get('level') == 'important'
    and saved_model().get('claude_backup_reminded'),
    bell_notices,
)
notice_text = bell_notices[0][0]
check(
    'the notice names the button on the card',
    'Get the backup token' in notice_text or 'L\u1ea5y token d\u1ef1 ph\u00f2ng' in notice_text,
)
check('the notice has no em or en dash', not any(dash in notice_text for dash in '\u2014\u2013'))
write_login()  # a refresh after the notice went out
for _ in range(3):
    main._claude_backup_soon()
check(
    'CANARY: refreshes and later probes never ring it again',
    len(bell_notices) == 1,
    len(bell_notices),
)

bell_notices.clear()
main._claude_token_save(TOKEN)
check(
    "saving the token clears the bell's state",
    not any(key in saved_model() for key in ('claude_backup_since', 'claude_backup_reminded')),
)
main._claude_backup_soon()
check('with the token saved, the probe says nothing', bell_notices == [])

main._claude_token_forget()
store_model({**saved_model(), 'claude_backup_reminded': True, 'claude_backup_since': 5})
main.claude_cli._LOGIN['finalized'] = False
main._plan_main_signed_in = lambda *a, **k: None
main.connect_health.engine_reconnected = lambda *a, **k: None
main._claude_main_signed_in()
model_after_sign_in = saved_model()
check(
    'a sign-in on the card restarts the count from now and allows one notice',
    not model_after_sign_in.get('claude_backup_reminded')
    and model_after_sign_in.get('claude_backup_since', 0) >= int(NOW),
    model_after_sign_in,
)

check_order = []
main._claude_account_tokens_soon = lambda: (check_order.append('acc'), 1 / 0)
main._claude_backup_soon = lambda: check_order.append('backup')
main._claude_probe_checks()
check(
    'the probe runs both Claude checks, one failing never stops the other',
    check_order == ['acc', 'backup'],
    check_order,
)
main_src = (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
check(
    'the probe hook is the combined one',
    'connect_health.on_probe = _claude_probe_checks' in main_src,
)
check(
    "the card's status says whether it chains the two",
    'status["auth_login_first"] = claude_auth.login_then_token()' in main_src,
)

print()
if _failed_names:
    print(f'FAILED {len(_failed_names)}: {_failed_names}')
    sys.exit(1)
print('All passed')
