"""A Claude sign-in finished in the browser, where no code ever appears, completes the Models card
without a page reload.

    python tests/run.py claude_login_browser      (offline: a stand-in `claude` script plays the CLI)

Why: on a machine with a browser, `claude auth login` opens the sign-in page itself and gets the
answer back on localhost. The page just says the user is set up and never shows a code to paste.
The CLI saves the login and exits, yet the card kept waiting for a code and kept asking
`/claude/status`, whose 90 s cache still said "signed out". On Windows the owner had to reload to
see it. The card now polls `/claude/login-poll`, which looks at the running sign-in process rather
than the cache.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import stat
import sys
import tempfile
import time
from pathlib import Path

import claude_cli  # noqa: E402

failures = []


def check(name, cond) -> None:
    print(('ok   ' if cond else 'FAIL ') + name)
    if cond:
        return
    failures.append(name)


if os.name == 'nt':
    print('skip: the fake CLI is a POSIX script')
    sys.exit(0)

scratch = Path(tempfile.mkdtemp(prefix='naota-claude-browser-'))
saved_login = scratch / 'state'
browser_done = scratch / 'browser-done'
fake_cli = scratch / 'claude'

# What the stand-in does:
# - `auth status` says signed in exactly when the saved-login file exists;
# - `auth login` prints the sign-in link like the real CLI, then waits until the "browser" answers
#   (the trigger file shows up). FAKE_MODE=ok saves the login and exits 0; FAKE_MODE=fail exits 1
#   and saves nothing.
FAKE_CLI_SOURCE = f"""#!{sys.executable}
import json
import os
import sys
import time

saved, answered = {str(saved_login)!r}, {str(browser_done)!r}
command = sys.argv[1:3]
if command == ["auth", "status"]:
    print(json.dumps({{"loggedIn": os.path.exists(saved), "email": "a@b.c", "subscriptionType": "max"}}))
    sys.exit(0)
if command != ["auth", "login"]:
    sys.exit(2)
print("Opening browser to sign in\\u2026", flush=True)
print("If the browser didn't open, visit: https://claude.com/cai/oauth/authorize?code=true&state=s", flush=True)
sys.stdout.write("Paste code here if prompted > ")
sys.stdout.flush()
while not os.path.exists(answered):
    time.sleep(0.05)
if os.environ.get("FAKE_MODE") == "fail":
    sys.stderr.write("OAuth error: access denied\\n")
    sys.stderr.flush()
    sys.exit(1)
open(saved, "w").close()
print("Login successful.", flush=True)
sys.exit(0)
"""
fake_cli.write_text(FAKE_CLI_SOURCE, encoding='utf-8')
fake_cli.chmod(fake_cli.stat().st_mode | stat.S_IEXEC)
claude_cli.find_claude_cli = lambda: str(fake_cli)
poll = claude_cli.auth_login_ui_poll


def clean_slate():
    """Drop any earlier login and cached status before a scenario."""
    for leftover in (saved_login, browser_done):
        leftover.unlink(missing_ok=True)
    claude_cli.auth_quen_cache()


def poll_to_the_end(timeout=10.0):
    """Poll until the sign-in connects or ends, or the time is up."""
    give_up_at = time.time() + timeout
    answer = poll()
    while time.time() < give_up_at and not (answer.get('connected') or answer.get('ended')):
        time.sleep(0.1)
        answer = poll()
    return answer


# 1. The browser finishes the sign-in: the poll says connected and the cached status is refreshed,
# so it no longer reads signed out.
clean_slate()
check('before: status says signed out', claude_cli.auth_status().get('connected') is False)
started = claude_cli.auth_login_ui_start({'FAKE_MODE': 'ok'})
check(
    'the sign-in link comes back',
    started.get('ok') and started.get('url', '').startswith('https://claude.com/'),
)
pending = poll()
check(
    'while the browser has not answered: waiting',
    pending.get('waiting') is True and not pending.get('connected'),
)
browser_done.touch()
check('browser finished: poll says connected', poll_to_the_end().get('connected') is True)
check(
    'the cached status now says signed in (no reload needed)',
    claude_cli.auth_status().get('connected') is True,
)
check('asking again keeps saying connected', poll().get('connected') is True)

# 2. The CLI gives up without saving a login: the poll says the process ended and passes on the
# CLI's own reason.
clean_slate()
claude_cli.auth_login_ui_start({'FAKE_MODE': 'fail'})
browser_done.touch()
ended = poll_to_the_end()
reason = ended.get('error') or ''
check('failed sign-in: poll says ended', ended.get('ended') is True and not ended.get('connected'))
check("failed sign-in: the CLI's reason is passed on", 'access denied' in reason)
check('the error has no em dash', '\u2014' not in reason)

# 3. No sign-in process at all, so nothing to wait for.
claude_cli._LOGIN['proc'] = None
idle = poll()
check(
    'no sign-in: not waiting, not connected', not idle.get('waiting') and not idle.get('connected')
)

# 4. The dashboard card. Its only way in is a long-lived token (`claude setup-token`), which a
# local browser can also finish without a code, so the same rule applies: poll the running
# command, and poll again when the user comes back to the tab. The card can also run
# `claude auth login` for the claude.ai connectors. Both flows keep their endpoints in
# CLAUDE_FLOWS just above the function, so that table counts as part of the card's code.
console_js = (Path(ROOT) / 'dashboard' / 'console.js').read_text(encoding='utf-8')
table_start = console_js.index('const CLAUDE_FLOWS')
# console.js uses tab indentation: the function ends on a line with one tab and a brace.
function_end = console_js.index(
    '\n\t}\n', console_js.index('async function startClaudeToken', table_start)
)
card = console_js[table_start:function_end]
check('the card polls the command itself (/claude/token/poll)', '/claude/token/poll' in card)
check(
    'the connectors sign-in polls its own command too (/claude/login-poll)',
    "'/claude/login-poll'" in card,
)
check('the card does not poll the cached /claude/status', '/claude/status' not in card)
check(
    'the card asks again when the tab gets focus', "'focus'" in card and 'visibilitychange' in card
)
server_src = (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
check('the server has /claude/login-poll', '@app.get("/claude/login-poll")' in server_src)

if failures:
    print(f'\n{len(failures)} FAIL')
    sys.exit(1)
print('\nall ok')
