"""Extra Claude accounts sign in with a one-year token too.

    python tests/run.py claude_extra_account_token     (offline; a stand-in `claude` plays setup-token)

Account 1 already runs on a long-lived token from `claude setup-token`. Accounts added with the
"Add an account" button now take the same route; their earlier sign-in (`claude auth login` into
the account's own folder) could expire in the middle of work, as account 1's once did.

Sections:
  1. the token sits in the account's folder, encrypted, readable by this user only, and moves
     with the folder;
  2. such an account counts as signed in, and its card row shows the token's dates (account 1's
     row uses the card's own token);
  3. a turn on an extra account uses that account's token, never account 1's; an account with no
     token uses its folder;
  4. `claude auth status` for an extra account carries its own token, never the server's;
  5. end to end over the API: Add an account, the link, the code, and the token lands in the
     folder with the account on the card; a browser that finishes without a code is caught by the
     poll; Cancel stops the command;
  6. a week before an extra account's token runs out, a daily bell notice names that account.
"""

import _paths  # noqa: F401
import contextlib
import json
import os
import stat
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-extra-token-')
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import config  # noqa: E402
import plan_accounts  # noqa: E402

failures = []
CLAUDE = 'anthropic-cli'
FIRST_TOKEN = 'sk-ant-oat01-' + 'One1_-' * 15 + 'AAAA'
WORK_TOKEN = 'sk-ant-oat01-' + 'Two2_-' * 15 + 'BBBB'
ONE_DAY = 86400
TOKEN_VAR = 'CLAUDE_CODE_OAUTH_TOKEN'


def check(name, cond, more='') -> None:
    print(('ok   ' if cond else 'FAIL ') + name + (f'  [{more}]' if not cond and more else ''))
    if cond:
        return
    failures.append(name)


def listed_accounts():
    return plan_accounts.accounts(config.read_settings()['model'], CLAUDE)


# --- 1. where and how the token is kept
work_folder = plan_accounts.home(CLAUDE, 'acc2')
check(
    'an extra account has its own folder',
    work_folder is not None and work_folder.exists(),
    work_folder,
)
check(
    "CANARY: the token is saved in the account's folder",
    plan_accounts.save_claude_token(work_folder, WORK_TOKEN),
)
token_file = Path(work_folder) / plan_accounts._CLAUDE_TOKEN
on_disk = token_file.read_text(encoding='utf-8')
mode_bits = stat.S_IMODE(token_file.stat().st_mode)
check('encrypted on disk', WORK_TOKEN not in on_disk, on_disk[:80])
check('readable by this user only', os.name != 'posix' or mode_bits == 0o600, oct(mode_bits))
check('and reads back as is', plan_accounts.claude_token(work_folder) == WORK_TOKEN)
check(
    'no folder, no token',
    plan_accounts.claude_token(None) == ''
    and not plan_accounts.save_claude_token(None, WORK_TOKEN),
)

# --- 2. signed-in state and the dates on each row
current = config.read_settings()
plan_accounts.add(current['model'], CLAUDE, 'acc2', 'Work')
current['model'].update(
    claude_auth='token',
    claude_oauth_token=FIRST_TOKEN,
    claude_oauth_token_at=int(time.time()) - 10 * ONE_DAY,
)
config.write_settings(current)
check(
    'CANARY: an extra account on a token counts as signed in',
    plan_accounts.signed_in(CLAUDE, 'acc2'),
)
rows = {row['id']: row for row in plan_accounts.view(config.read_settings()['model'], CLAUDE)}
work_row = rows.get('acc2') or {}
first_row = rows.get(plan_accounts.MAIN) or {}
check(
    "the extra account's row gets its token's dates",
    work_row.get('token_set') and work_row.get('token_days_left') == 365,
    work_row,
)
check(
    "account 1's row gets the card's token dates",
    first_row.get('token_set') and first_row.get('token_days_left') == 355,
    first_row,
)
rows_dump = json.dumps(rows)
check('never a token in the rows', FIRST_TOKEN not in rows_dump and WORK_TOKEN not in rows_dump)


# --- 3. the environment a turn gets on each account. Each engine starts out carrying account 1's
# token, just as the server hands it out.
class EngineFromServer:
    def _options(self):
        return SimpleNamespace(env={'PATH': '/bin', TOKEN_VAR: FIRST_TOKEN})


def turn_env(account_id):
    engine = EngineFromServer()
    plan_accounts.use(engine, CLAUDE, account_id)
    return engine._options().env


env_on_work = turn_env('acc2')
check(
    "CANARY: an extra account runs on ITS token, never account 1's",
    env_on_work.get(TOKEN_VAR) == WORK_TOKEN
    and env_on_work.get('CLAUDE_CONFIG_DIR') == str(work_folder),
    env_on_work,
)
plan_accounts.home(CLAUDE, 'acc3')
check(
    "an extra account still on its old sign-in runs on its folder, without account 1's token",
    TOKEN_VAR not in turn_env('acc3'),
)
check(
    "account 1 keeps the card's token", turn_env(plan_accounts.MAIN).get(TOKEN_VAR) == FIRST_TOKEN
)

# --- 4. `claude auth status` for an extra account, while a token is also set server-wide, to show
# it never slips in.
import claude_cli  # noqa: E402

status_calls = []


def fake_status_run(args, **kwargs):
    status_calls.append(dict(kwargs.get('env') or {}))
    return SimpleNamespace(
        stdout=json.dumps({'loggedIn': True, 'authMethod': 'oauth_token'}), returncode=0
    )


saved_cli = (claude_cli.subprocess.run, claude_cli.find_claude_cli)
os.environ[TOKEN_VAR] = 'sk-ant-oat01-server-wide-token-xxxxxxxxxxxxxxxx'
claude_cli.find_claude_cli = lambda: '/usr/bin/claude'
claude_cli.subprocess.run = fake_status_run
work_status = claude_cli.auth_status_folder(work_folder)
claude_cli.auth_status_folder(plan_accounts.home(CLAUDE, 'acc3'))
claude_cli.subprocess.run, claude_cli.find_claude_cli = saved_cli
os.environ.pop(TOKEN_VAR, None)
env_with_token = status_calls[-2] if len(status_calls) > 1 else {}
env_without_token = status_calls[-1] if status_calls else {}
check(
    "CANARY: an extra account's status is asked with its own token",
    env_with_token.get(TOKEN_VAR) == WORK_TOKEN and work_status.get('connected'),
    env_with_token.get(TOKEN_VAR),
)
check(
    "never with the server's token",
    TOKEN_VAR not in env_without_token,
    env_without_token.get(TOKEN_VAR),
)

# --- 5. end to end over HTTP
import claude_setup_token  # noqa: E402
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

# The stand-in prints a token that depends on whose folder it runs in, so an extra account's token
# can be told apart from account 1's. With FAKE_MODE=browser it finishes without reading a code.
STAND_IN_CLAUDE = r"""#!/usr/bin/env python3
import os
import sys
import time

def say(text):
    sys.stdout.write(text)
    sys.stdout.flush()

if sys.argv[1:] == ["--version"]:  # each sign-in first checks the CLI is recent enough
    print("2.1.332 (Claude Code)")
    sys.exit(0)
if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
    print("token leaked into setup-token")
    sys.exit(3)
link = "https://claude.ai/oauth/authorize?Extra42"
say("Welcome\r\n\x1b]8;;" + link + "\x07" + link + "\x1b]8;;\x07\r\n Paste code here if prompted > ")
if os.environ.get("FAKE_MODE") != "browser":
    if sys.stdin.readline().strip() != "good#state":
        say("\r\nOAuth error: That code wasn't accepted.\r\n")
        time.sleep(30)
        sys.exit(1)
else:
    time.sleep(0.5)
in_extra_folder = os.environ.get("CLAUDE_CONFIG_DIR", "").endswith(os.sep + "claude")
token = "sk-ant-oat01-" + ("Acc4_-" if in_extra_folder else "Main_-") * 15 + "CCCC"
say("\r\nYour OAuth token (valid for 1 year):\r\n\r\n" + token + "\r\n\r\nStore this token securely.\r\n")
time.sleep(0.3)
"""
ADDED_ACCOUNT_TOKEN = 'sk-ant-oat01-' + 'Acc4_-' * 15 + 'CCCC'
fake_claude = Path(tempfile.mkdtemp(prefix='fake-claude-')) / 'claude'
fake_claude.write_text(STAND_IN_CLAUDE, encoding='utf-8')
fake_claude.chmod(fake_claude.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

if claude_setup_token.supported():
    main.find_claude_cli = lambda: str(fake_claude)
    main.warm_pool.POOL.drop_kind = lambda _kind: None
    http = TestClient(main.app, base_url='http://127.0.0.1:8080')

    def post(path, **body):
        return http.post(path, json={'provider': CLAUDE, **body}).json()

    started = post('/plan-accounts/login-start', label='Shop')
    shop_id = started.get('account_id')
    check(
        'CANARY: Add an account gives the sign-in link and asks for a code',
        started.get('ok')
        and started.get('url') == 'https://claude.ai/oauth/authorize?Extra42'
        and started.get('needs_code'),
        started,
    )
    refused = post('/plan-accounts/login-code', account_id=shop_id, code='wrong')
    check(
        'a refused code says so and adds nothing',
        refused.get('ok') is False and 'accepted' in refused.get('error', ''),
        refused,
    )
    claude_setup_token.stop()
    post('/plan-accounts/login-start', label='Shop', account_id=shop_id)
    accepted = post('/plan-accounts/login-code', account_id=shop_id, code='good#state')
    shop_folder = plan_accounts.home(CLAUDE, shop_id)
    account_ids = [account['id'] for account in listed_accounts()]
    check(
        'CANARY: the code gives the account its own token, kept in its folder',
        accepted.get('ok')
        and accepted.get('connected')
        and plan_accounts.claude_token(shop_folder) == ADDED_ACCOUNT_TOKEN,
        accepted,
    )
    check(
        'and the account is on the card, named',
        shop_id in account_ids and any(account['label'] == 'Shop' for account in listed_accounts()),
        account_ids,
    )
    check(
        'the command was stopped and forgets the token',
        claude_setup_token.poll() == {'waiting': False},
    )
    check(
        "account 1's token is untouched",
        config.read_settings()['model']['claude_oauth_token'] == FIRST_TOKEN,
    )

    # When a browser on the Naota machine completes the sign-in, nobody types a code; polling has
    # to notice and keep the token.
    os.environ['FAKE_MODE'] = 'browser'
    home_id = post('/plan-accounts/login-start', label='Home').get('account_id')
    polled = {}
    tries_left = 40
    while tries_left and not polled.get('connected'):
        tries_left -= 1
        polled = http.get(
            f'/plan-accounts/login-poll?provider={CLAUDE}&account_id={home_id}'
        ).json()
        if not polled.get('connected'):
            time.sleep(0.2)
    check(
        'a sign-in finished in the browser is caught by the poll',
        polled.get('connected') and plan_accounts.claude_token(plan_accounts.home(CLAUDE, home_id)),
        polled,
    )
    os.environ.pop('FAKE_MODE', None)

    later_id = post('/plan-accounts/login-start', label='Later').get('account_id')
    post('/plan-accounts/login-cancel', account_id=later_id)
    later_folder = plan_accounts.home(CLAUDE, later_id, create=False) or Path('/nonexistent')
    check(
        "cancelling stops the command and drops the unfinished account's folder",
        claude_setup_token.poll() == {'waiting': False} and not later_folder.exists(),
    )
else:
    print('skip the end-to-end checks: no pseudo-terminal on this machine')

# --- 6. the reminder shortly before an extra account's token expires
notices = []
main.inbox.add = lambda text, **kwargs: notices.append((text, kwargs))
main._claude_account_tokens_soon()
check('a fresh token: no reminder', notices == [], notices)
entry = json.loads(token_file.read_text(encoding='utf-8'))
entry['at'] = int(time.time()) - 360 * ONE_DAY
token_file.write_text(json.dumps(entry), encoding='utf-8')
main._claude_account_tokens_soon()
check(
    'CANARY: a week before, one bell notice names the account and the step',
    len(notices) == 1
    and 'Work' in notices[0][0]
    and notices[0][1].get('dedup', '').startswith('claude-token-soon:acc2:'),
    notices,
)

print()
if failures:
    print(f'FAILED {len(failures)}: {failures}')
    sys.exit(1)
print('All passed')
