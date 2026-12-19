"""A Claude sign-in only counts on the Models page once the CLI has really stored it.

    python tests/run.py claude_login_verify      (offline: a fake `claude` plays the CLI)

Why this exists: `claude auth login` can print "Login successful." and exit 0 while the
credentials never reached storage (the macOS Keychain case). Naota used to believe that line,
the card flashed success, and the follow-up status check then showed "Not signed in" with no
reason given; one MacBook user tried four or five times. Two more traps live here: the words
"logged in" alone are not success (they sit inside "not logged in" too), and a wrong code
followed by a good one must not be answered with the first code's error.
"""

import _paths  # noqa: F401
import os
import stat
import sys
import tempfile
from pathlib import Path

import claude_cli  # noqa: E402

failures = []


def check(name, cond) -> None:
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


if os.name == 'nt':
    print('skip: the fake CLI is a POSIX script')
    sys.exit(0)

work_dir = Path(tempfile.mkdtemp(prefix='naota-claude-login-'))
machine_state_file = work_dir / 'main-state'
fake_cli_path = work_dir / 'claude'

# The stand-in CLI. `auth status` reports signed in exactly when its state file exists.
# `auth login` prints the banner of the real 2.1.x CLI and then reads pasted codes:
#   good#s    stores the login and succeeds
#   nosave#s  claims success but stores nothing (the Keychain failure)
#   wrong#s   is refused and the CLI exits 1
#   no "#"    is rejected while the CLI keeps waiting for another code
# With CLAUDE_CONFIG_DIR set (an extra account) the state lives in that folder instead.
FAKE_CLI_TEMPLATE = r"""#!@PYTHON@
import json
import os
import sys

CONFIG_DIR = os.environ.get('CLAUDE_CONFIG_DIR')
STATE_FILE = os.path.join(CONFIG_DIR, 'state') if CONFIG_DIR else @MACHINE_STATE@
LINK = 'https://claude.com/cai/oauth/authorize?code=true&state=s'


def say(text, stream=sys.stdout):
    stream.write(text)
    stream.flush()


def report_status():
    status = {'loggedIn': os.path.exists(STATE_FILE), 'email': 'a@b.c', 'subscriptionType': 'max'}
    say(json.dumps(status) + '\n')
    return 0


def sign_in():
    say('Opening browser to sign in\u2026\n')
    say("If the browser didn't open, visit: " + LINK + '\n')
    say('Paste code here if prompted > ')
    for raw in sys.stdin:
        code = raw.strip()
        if '#' not in code:
            say('Invalid code. Please make sure the full code was copied.\n', sys.stderr)
            continue
        if code == 'good#s':
            open(STATE_FILE, 'w').close()
        if code in ('good#s', 'nosave#s'):
            say('Login successful.\n')
            return 0
        say("Login failed: That code wasn't accepted.\n", sys.stderr)
        return 1
    return 2


command = sys.argv[1:3]
if command == ['auth', 'status']:
    sys.exit(report_status())
if command == ['auth', 'login']:
    sys.exit(sign_in())
sys.exit(2)
"""

fake_cli_path.write_text(
    FAKE_CLI_TEMPLATE.replace('@PYTHON@', sys.executable).replace(
        '@MACHINE_STATE@', repr(str(machine_state_file))
    ),
    encoding='utf-8',
)
fake_cli_path.chmod(fake_cli_path.stat().st_mode | stat.S_IEXEC)
claude_cli.find_claude_cli = lambda: str(fake_cli_path)


def open_fresh_sign_in(env=None):
    """Drop any earlier login and cached status, start a sign-in, and check the link."""
    machine_state_file.unlink(missing_ok=True)
    claude_cli.auth_quen_cache()
    started = claude_cli.auth_login_ui_start(env)
    link = started.get('url', '')
    check(
        'the sign-in link comes back', started.get('ok') and link.startswith('https://claude.com/')
    )
    return started


def paste(code):
    return claude_cli.auth_login_ui_code(code)


def reason(reply):
    return reply.get('error') or ''


def unsaved_success_is_reported_as_failure():
    # A silent yes would leave the card with no idea why the next status check says no.
    open_fresh_sign_in()
    reply = paste('nosave#s')
    check('success line without saved credentials -> ok False', reply.get('ok') is False)
    check('the error says the sign-in was not saved', 'claude auth login' in reason(reply))
    check('the error has no em dash', '\u2014' not in reason(reply))


def saved_sign_in_shows_at_once():
    open_fresh_sign_in()
    reply = paste('good#s')
    check('a saved sign-in -> ok True', reply.get('ok') is True)
    status_now = claude_cli.auth_status()
    check(
        "the card reads signed in right away (no stale 'not signed in' cache)",
        status_now.get('connected') is True,
    )


def malformed_code_leaves_room_for_a_retry():
    open_fresh_sign_in()
    malformed = paste('nohash')
    check(
        "malformed code -> the CLI's own reason",
        malformed.get('ok') is False and 'Invalid code' in reason(malformed),
    )
    retry = paste('good#s')
    check('the next, right code signs in', retry.get('ok') is True)


def refused_code_closes_the_session():
    open_fresh_sign_in()
    refused = paste('wrong#s')
    check(
        "refused code -> ok False with the CLI's reason",
        refused.get('ok') is False and 'accepted' in reason(refused),
    )
    too_late = paste('good#s')
    check(
        'pasting into an ended sign-in asks for a new link',
        too_late.get('ok') is False and too_late.get('error'),
    )


def extra_account_keeps_its_own_folder():
    account_dir = work_dir / 'acc2'
    account_dir.mkdir()
    open_fresh_sign_in({'CLAUDE_CONFIG_DIR': str(account_dir)})
    reply = paste('good#s')
    check('extra account saved in its folder -> ok True', reply.get('ok') is True)
    check("the machine's own login was not touched", not machine_state_file.exists())


def only_real_success_wording_counts():
    negative_line = 'not logged in. run claude auth login'
    check("'Not logged in' is not success", not claude_cli._login_line_done(negative_line))
    check("'Login successful.' is success", claude_cli._login_line_done('login successful.'))


for scenario in (
    unsaved_success_is_reported_as_failure,
    saved_sign_in_shows_at_once,
    malformed_code_leaves_room_for_a_retry,
    refused_code_closes_the_session,
    extra_account_keeps_its_own_folder,
    only_real_success_wording_counts,
):
    scenario()

if failures:
    print(f'\n{len(failures)} FAIL')
    sys.exit(1)
print('\nall ok')
