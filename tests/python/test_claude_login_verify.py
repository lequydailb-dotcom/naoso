"""The Models page may only report a Claude sign-in once the CLI is truly signed in.

    python tests/run.py claude_login_verify      (offline: a fake `claude` plays the CLI)

Background: `claude auth login` prints "Login successful." and exits 0 even when it failed
to STORE the credentials (on macOS they belong in the Keychain). Naota trusted that line,
showed a success, and the card's follow-up check then said "Not signed in" with no
explanation; one MacBook user retried four or five times. Two more traps are covered here:
a plain "logged in" no longer counts as success (it also matches "not logged in"), and a
wrong code followed by a correct one is not answered with the first code's error.
"""

import _paths  # noqa: F401
import os
import stat
import sys
import tempfile
from pathlib import Path

import claude_cli  # noqa: E402

_fails = []


def check(name, cond) -> None:
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _fails.append(name)


if os.name == 'nt':
    print('skip: the fake CLI is a POSIX script')
    sys.exit(0)

_WORKDIR = Path(tempfile.mkdtemp(prefix='naota-claude-login-'))
_MACHINE_LOGIN = _WORKDIR / 'main-state'
_FAKE_CLI = _WORKDIR / 'claude'

# Behaviour of the stand-in CLI.
#   auth login  -> prints the same banner as the real 2.1.x CLI, then reads codes:
#                  "good#s" stores the login and succeeds, "nosave#s" claims success
#                  without storing (the Keychain failure), "wrong#s" is refused with exit 1,
#                  and a code without "#" is rejected while the CLI keeps waiting.
#   auth status -> signed in exactly when the state file exists.
_FAKE_CLI.write_text(
    f"""#!{sys.executable}
import json, os, sys
state = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "state") if os.environ.get("CLAUDE_CONFIG_DIR") \\
    else {str(_MACHINE_LOGIN)!r}
if sys.argv[1:3] == ["auth", "status"]:
    print(json.dumps({{"loggedIn": os.path.exists(state), "email": "a@b.c", "subscriptionType": "max"}}))
    sys.exit(0)
if sys.argv[1:3] == ["auth", "login"]:
    print("Opening browser to sign in\\u2026", flush=True)
    print("If the browser didn't open, visit: https://claude.com/cai/oauth/authorize?code=true&state=s", flush=True)
    sys.stdout.write("Paste code here if prompted > "); sys.stdout.flush()
    for line in sys.stdin:
        code = line.strip()
        if "#" not in code:
            sys.stderr.write("Invalid code. Please make sure the full code was copied.\\n"); sys.stderr.flush()
            continue
        if code == "good#s":
            open(state, "w").close()
            print("Login successful.", flush=True); sys.exit(0)
        if code == "nosave#s":
            print("Login successful.", flush=True); sys.exit(0)
        sys.stderr.write("Login failed: That code wasn't accepted.\\n"); sys.stderr.flush(); sys.exit(1)
sys.exit(2)
""",
    encoding='utf-8',
)
_FAKE_CLI.chmod(_FAKE_CLI.stat().st_mode | stat.S_IEXEC)
claude_cli.find_claude_cli = lambda: str(_FAKE_CLI)


def begin_sign_in(env=None):
    """Forget any earlier login, open a new sign-in and confirm the link comes back."""
    _MACHINE_LOGIN.unlink(missing_ok=True)
    claude_cli.auth_quen_cache()
    opened = claude_cli.auth_login_ui_start(env)
    check(
        'the sign-in link comes back',
        opened.get('ok') and opened.get('url', '').startswith('https://claude.com/'),
    )
    return opened


def submit(code):
    return claude_cli.auth_login_ui_code(code)


def error_text(reply):
    return reply.get('error') or ''


def case_success_line_without_saved_login():
    # The card has to learn why it failed instead of getting a silent yes.
    begin_sign_in()
    reply = submit('nosave#s')
    check('success line without saved credentials -> ok False', reply.get('ok') is False)
    check('the error says the sign-in was not saved', 'claude auth login' in error_text(reply))
    check('the error has no em dash', '\u2014' not in error_text(reply))


def case_real_sign_in():
    begin_sign_in()
    reply = submit('good#s')
    check('a saved sign-in -> ok True', reply.get('ok') is True)
    check(
        "the card reads signed in right away (no stale 'not signed in' cache)",
        claude_cli.auth_status().get('connected') is True,
    )


def case_bad_code_then_good_code():
    begin_sign_in()
    first_reply = submit('nohash')
    check(
        "malformed code -> the CLI's own reason",
        first_reply.get('ok') is False and 'Invalid code' in error_text(first_reply),
    )
    second_reply = submit('good#s')
    check('the next, right code signs in', second_reply.get('ok') is True)


def case_refused_code_ends_the_cli():
    begin_sign_in()
    reply = submit('wrong#s')
    check(
        "refused code -> ok False with the CLI's reason",
        reply.get('ok') is False and 'accepted' in error_text(reply),
    )
    late_reply = submit('good#s')
    check(
        'pasting into an ended sign-in asks for a new link',
        late_reply.get('ok') is False and late_reply.get('error'),
    )


def case_extra_account_uses_its_own_folder():
    extra_account_dir = _WORKDIR / 'acc2'
    extra_account_dir.mkdir()
    begin_sign_in({'CLAUDE_CONFIG_DIR': str(extra_account_dir)})
    reply = submit('good#s')
    check('extra account saved in its folder -> ok True', reply.get('ok') is True)
    check("the machine's own login was not touched", not _MACHINE_LOGIN.exists())


def case_success_wording():
    check(
        "'Not logged in' is not success",
        not claude_cli._login_line_done('not logged in. run claude auth login'),
    )
    check("'Login successful.' is success", claude_cli._login_line_done('login successful.'))


case_success_line_without_saved_login()
case_real_sign_in()
case_bad_code_then_good_code()
case_refused_code_ends_the_cli()
case_extra_account_uses_its_own_folder()
case_success_wording()

if _fails:
    print(f'\n{len(_fails)} FAIL')
    sys.exit(1)
print('\nall ok')
