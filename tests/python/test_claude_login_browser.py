"""A browser sign-in to Claude, where no code is ever shown, completes the Models card
without a reload.

    python tests/run.py claude_login_browser      (offline: a stand-in `claude` script plays the CLI)

Background: when the machine has a browser, `claude auth login` opens the sign-in
page by itself and receives the result on localhost. The page only tells the user
they are set up and never shows a code to paste. The CLI stores the login and
quits, yet the card went on waiting for a code and kept asking `/claude/status`,
which serves a 90 s cache that still read "signed out". On Windows the owner had
to reload to see the change. The card now polls `/claude/login-poll`, which looks
at the running sign-in process instead of the cache.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import stat
import sys
import tempfile
import time
from pathlib import Path

import claude_cli  # noqa: E402

_failed_names = []


def check(name, cond) -> None:
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _failed_names.append(name)


if os.name == 'nt':
    print('skip: the fake CLI is a POSIX script')
    sys.exit(0)

_WORK_DIR = Path(tempfile.mkdtemp(prefix='naota-claude-browser-'))
_LOGIN_SAVED = _WORK_DIR / 'state'
_BROWSER_ANSWERED = _WORK_DIR / 'browser-done'
_STAND_IN_CLI = _WORK_DIR / 'claude'

# Behaviour of the stand-in:
# - `auth status` reports signed in exactly when the saved-login file exists;
# - `auth login` prints the sign-in link the way the real CLI does, then blocks
#   until the "browser" answers (the trigger file appears). With FAKE_MODE=ok it
#   saves the login and exits 0; with FAKE_MODE=fail it exits 1 and saves nothing.
_STAND_IN_CLI.write_text(
    f"""#!{sys.executable}
import json, os, sys, time
state, go = {str(_LOGIN_SAVED)!r}, {str(_BROWSER_ANSWERED)!r}
if sys.argv[1:3] == ["auth", "status"]:
    print(json.dumps({{"loggedIn": os.path.exists(state), "email": "a@b.c", "subscriptionType": "max"}}))
    sys.exit(0)
if sys.argv[1:3] == ["auth", "login"]:
    print("Opening browser to sign in\\u2026", flush=True)
    print("If the browser didn't open, visit: https://claude.com/cai/oauth/authorize?code=true&state=s", flush=True)
    sys.stdout.write("Paste code here if prompted > "); sys.stdout.flush()
    while not os.path.exists(go):
        time.sleep(0.05)
    if os.environ.get("FAKE_MODE") == "fail":
        sys.stderr.write("OAuth error: access denied\\n"); sys.stderr.flush(); sys.exit(1)
    open(state, "w").close()
    print("Login successful.", flush=True); sys.exit(0)
sys.exit(2)
""",
    encoding='utf-8',
)
_STAND_IN_CLI.chmod(_STAND_IN_CLI.stat().st_mode | stat.S_IEXEC)
claude_cli.find_claude_cli = lambda: str(_STAND_IN_CLI)


def fresh_start():
    """Forget any earlier login and any cached status before a scenario."""
    _LOGIN_SAVED.unlink(missing_ok=True)
    _BROWSER_ANSWERED.unlink(missing_ok=True)
    claude_cli.auth_quen_cache()


def poll_until_settled(timeout=10.0):
    """Keep polling until the sign-in either connects or ends, or time runs out."""
    deadline = time.time() + timeout
    reply = claude_cli.auth_login_ui_poll()
    while not (reply.get('connected') or reply.get('ended')) and time.time() < deadline:
        time.sleep(0.1)
        reply = claude_cli.auth_login_ui_poll()
    return reply


# Scenario 1: the browser completes the sign-in. The poll reports connected and
# the cached status is refreshed so it stops saying signed out.
fresh_start()
check('before: status says signed out', claude_cli.auth_status().get('connected') is False)
reply = claude_cli.auth_login_ui_start({'FAKE_MODE': 'ok'})
check(
    'the sign-in link comes back',
    reply.get('ok') and reply.get('url', '').startswith('https://claude.com/'),
)
reply = claude_cli.auth_login_ui_poll()
check(
    'while the browser has not answered: waiting',
    reply.get('waiting') is True and not reply.get('connected'),
)
_BROWSER_ANSWERED.touch()
reply = poll_until_settled()
check('browser finished: poll says connected', reply.get('connected') is True)
check(
    'the cached status now says signed in (no reload needed)',
    claude_cli.auth_status().get('connected') is True,
)
check(
    'asking again keeps saying connected', claude_cli.auth_login_ui_poll().get('connected') is True
)

# Scenario 2: the CLI gives up without saving a login. The poll reports that the
# process ended and hands back the CLI's own reason.
fresh_start()
claude_cli.auth_login_ui_start({'FAKE_MODE': 'fail'})
_BROWSER_ANSWERED.touch()
reply = poll_until_settled()
error_text = reply.get('error') or ''
check('failed sign-in: poll says ended', reply.get('ended') is True and not reply.get('connected'))
check("failed sign-in: the CLI's reason is passed on", 'access denied' in error_text)
check('the error has no em dash', '\u2014' not in error_text)

# Scenario 3: no sign-in process at all, so there is nothing to wait on.
claude_cli._LOGIN['proc'] = None
reply = claude_cli.auth_login_ui_poll()
check(
    'no sign-in: not waiting, not connected',
    not reply.get('waiting') and not reply.get('connected'),
)

# Scenario 4: the dashboard card. Its only entry point is a long-lived token
# (`claude setup-token`), and a local browser can finish that one without a code
# as well, so the same rule holds: poll the running command, and poll again when
# the user returns to the tab. The card can also run `claude auth login` for the
# claude.ai connectors. The endpoints of both flows live in CLAUDE_FLOWS just above
# the function, so that table is read as part of the card's code.
console_js = (Path(ROOT) / 'dashboard' / 'console.js').read_text(encoding='utf-8')
flows_at = console_js.index('const CLAUDE_FLOWS')
# console.js is indented with tabs: the function closes on a line holding one tab and a brace.
card_end = console_js.index(
    '\n\t}\n', console_js.index('async function startClaudeToken', flows_at)
)
card_code = console_js[flows_at:card_end]
check('the card polls the command itself (/claude/token/poll)', '/claude/token/poll' in card_code)
check(
    'the connectors sign-in polls its own command too (/claude/login-poll)',
    "'/claude/login-poll'" in card_code,
)
check('the card does not poll the cached /claude/status', '/claude/status' not in card_code)
check(
    'the card asks again when the tab gets focus',
    "'focus'" in card_code and 'visibilitychange' in card_code,
)
main_py = (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
check('the server has /claude/login-poll', '@app.get("/claude/login-poll")' in main_py)

if _failed_names:
    print(f'\n{len(_failed_names)} FAIL')
    sys.exit(1)
print('\nall ok')
