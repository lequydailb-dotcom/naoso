"""Connecting Claude: the full sign-in comes first, the long-lived token second (owner's request).

    python tests/run.py claude_login_then_token     (offline, no real CLI)

The owner wants both, in that order, and one sign-in cannot give both: a setup-token carries only
`user:inference`, while the claude.ai connectors need the full login with `user:mcp_servers`. So
the card runs one after the other (tests/js/test_claude_login_then_token.js), and the server side:
  1. tells the card whether the two can be chained (`auth_login_first`): never on a Mac, where the
     login lives in the Keychain, and never without a pseudo-terminal;
  2. notices a connector-capable login with no token behind it (`backup_missing`);
  3. rings the bell about that once per sign-in, and only after a delay, because the owner may
     still be in the middle of step 2.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import contextlib
import itertools
import json
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-claude-first-')
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import claude_auth  # noqa: E402
import claude_setup_token  # noqa: E402
import config  # noqa: E402

failures = []
LONG_TOKEN = 'sk-ant-oat01-' + 'Ab3_x-' * 15 + 'Q9zK'
CLI_LOGIN = Path(tempfile.mkdtemp(prefix='naota-claude-cred-')) / '.credentials.json'
claude_auth.login_file = lambda: CLI_LOGIN

CONNECTOR_SCOPES = ('user:inference', 'user:profile', 'user:mcp_servers')
ON_PLAN = {'claude_auth': 'subscription'}
ON_TOKEN = {'claude_auth': 'token', 'claude_oauth_token': LONG_TOKEN}
LONG_AGO = 9999

# Every rewrite of the login file gets a slightly later mtime, so two writes in the same instant
# still count as two separate refreshes.
write_counter = itertools.count()


def check(name, cond, more='') -> None:
    print(('ok   ' if cond else 'FAIL ') + name + (f'  [{more}]' if not cond and more else ''))
    if cond:
        return
    failures.append(name)


def cli_signs_in(scopes=CONNECTOR_SCOPES, age=0.0) -> None:
    """Write the login file the way `claude auth login` (or a refresh) writes it."""
    expires = int(time.time() * 1000) + 3600_000
    oauth = {'accessToken': 'a', 'refreshToken': 'r', 'expiresAt': expires, 'scopes': list(scopes)}
    CLI_LOGIN.write_text(json.dumps({'claudeAiOauth': oauth}), encoding='utf-8')
    stamp = time.time() - age + next(write_counter) * 1e-3
    os.utime(CLI_LOGIN, (stamp, stamp))


def save_model(model) -> None:
    config.write_settings({**config.read_settings(), 'model': model})


def model_now():
    return config.read_settings()['model']


# --- 1. may the card chain the two sign-ins?
real_supported = claude_setup_token.supported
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
claude_setup_token.supported = real_supported

# --- 2. noticing a full login with no token behind it
missing = claude_auth.backup_missing
cli_signs_in()
check('CANARY: signed in fully, no token: the backup is missing', missing({'model': ON_PLAN}))
check('a token saved next to it: nothing missing', not missing({'model': ON_TOKEN}))
check(
    'an API key runs: nothing missing',
    not missing({'model': {'claude_auth': 'api_key', 'anthropic_api_key': 'k'}}),
)
cli_signs_in(scopes=('user:inference',))
check('a login without the connector scope is not this case', not missing({'model': ON_PLAN}))
CLI_LOGIN.unlink()
check('no login file at all: not this case', not missing({'model': ON_PLAN}))

# --- 3. the reminder key: due only after a delay, once per sign-in, and only where the card
# really offers the backup token button.
claude_auth.login_then_token = lambda platform=None: True
NOW = time.time()
PAST_DUE = NOW - claude_auth.BACKUP_REMIND_AFTER_S - 60
cli_signs_in()


def on_plan(**more):
    return {'model': {**ON_PLAN, **more}}


def key_for(settings):
    return claude_auth.backup_remind_key(settings, now=NOW)


check('no `since` yet: nothing due', key_for(on_plan()) == '')
check(
    'right after the sign-in (step 2 may be on screen): no notice yet',
    key_for(on_plan(claude_backup_since=NOW - 60)) == '',
)
due_key = key_for(on_plan(claude_backup_since=PAST_DUE))
check('a while later: due, keyed to that sign-in', due_key.startswith('claude-no-backup:'), due_key)
cli_signs_in()  # the CLI rewrites its file every time it refreshes the access token
check(
    'CANARY: a token refresh (the CLI rewrites its login file) does not change the key',
    key_for(on_plan(claude_backup_since=PAST_DUE)) == due_key,
)
NEVER_DUE = {
    'once sent, never due again for that sign-in': on_plan(
        claude_backup_since=NOW - LONG_AGO, claude_backup_reminded=True
    ),
    'the token saved: never due': {'model': {**ON_TOKEN, 'claude_backup_since': NOW - LONG_AGO}},
    'API key chosen (even with the key blank): never due': {
        'model': {'claude_auth': 'api_key', 'claude_backup_since': NOW - LONG_AGO}
    },
}
for label, settings in NEVER_DUE.items():
    check(label, key_for(settings) == '')

claude_auth.login_then_token = lambda platform=None: False
check(
    'CANARY: where the card has no Get the backup token button (Windows), the bell stays quiet',
    key_for(on_plan(claude_backup_since=NOW - LONG_AGO)) == '',
)
claude_auth.login_then_token = lambda platform=None: True

state = {'claude_backup_since': 1, 'claude_backup_reminded': True}
claude_auth.backup_state_reset(state, since=NOW)
check(
    'a new sign-in on the card restarts the count and allows one notice',
    state == {'claude_backup_since': int(NOW)},
)
claude_auth.backup_state_reset(state)
check('a token saved or a disconnect clears the state', state == {})

# The same rules, run through the server's probe hook and the bell.
import main  # noqa: E402

rung = []
main.inbox.add = lambda text, **kwargs: rung.append((text, kwargs))
save_model(ON_PLAN)
main._claude_backup_soon()
check(
    'the first probe that finds no backup only starts the count',
    rung == [] and (model_now().get('claude_backup_since') or 0) > 0,
)
save_model(
    {**model_now(), 'claude_backup_since': int(NOW) - claude_auth.BACKUP_REMIND_AFTER_S - 60}
)
main._claude_backup_soon()
first_options = rung[0][1] if rung else {}
check(
    'CANARY: due: the probe rings the bell once, important, and marks it sent',
    len(rung) == 1
    and first_options.get('dedup', '').startswith('claude-no-backup:')
    and first_options.get('level') == 'important'
    and model_now().get('claude_backup_reminded'),
    rung,
)
text = rung[0][0]
check(
    'the notice names the button on the card',
    'Get the backup token' in text or 'L\u1ea5y token d\u1ef1 ph\u00f2ng' in text,
)
check('the notice has no em or en dash', '\u2014' not in text and '\u2013' not in text)
cli_signs_in()  # a refresh after the notice went out
for _probe in range(3):
    main._claude_backup_soon()
check('CANARY: refreshes and later probes never ring it again', len(rung) == 1, len(rung))

rung.clear()
main._claude_token_save(LONG_TOKEN)
check(
    "saving the token clears the bell's state",
    'claude_backup_since' not in model_now() and 'claude_backup_reminded' not in model_now(),
)
main._claude_backup_soon()
check('with the token saved, the probe says nothing', rung == [])

main._claude_token_forget()
save_model({**model_now(), 'claude_backup_reminded': True, 'claude_backup_since': 5})
main.claude_cli._LOGIN['finalized'] = False
main._plan_main_signed_in = lambda *a, **k: None
main.connect_health.engine_reconnected = lambda *a, **k: None
main._claude_main_signed_in()
after = model_now()
check(
    'a sign-in on the card restarts the count from now and allows one notice',
    not after.get('claude_backup_reminded') and after.get('claude_backup_since', 0) >= int(NOW),
    after,
)

ran = []


def account_check_that_breaks():
    ran.append('acc')
    raise ZeroDivisionError


main._claude_account_tokens_soon = account_check_that_breaks
main._claude_backup_soon = lambda: ran.append('backup')
main._claude_probe_checks()
check(
    'the probe runs both Claude checks, one failing never stops the other',
    ran == ['acc', 'backup'],
    ran,
)
server_src = (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
check(
    'the probe hook is the combined one',
    'connect_health.on_probe = _claude_probe_checks' in server_src,
)
check(
    "the card's status says whether it chains the two",
    'status["auth_login_first"] = claude_auth.login_then_token()' in server_src,
)

print()
if failures:
    print(f'FAILED {len(failures)}: {failures}')
    sys.exit(1)
print('All passed')
