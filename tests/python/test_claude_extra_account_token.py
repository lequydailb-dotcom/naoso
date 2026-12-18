"""Extra Claude accounts also sign in with a one-year token.

    python tests/run.py claude_extra_account_token     (offline; a stand-in `claude` plays setup-token)

Account 1 already runs on a long-lived token from `claude setup-token`; accounts
added with the "Add an account" button now go the same way. Their earlier sign-in
(`claude auth login` into the account's own folder) could expire in the middle of
work, exactly as account 1's used to.

Sections below:
  1. the token lives in the account's folder, encrypted, readable only by this
     user, and travels with the folder;
  2. such an account counts as signed in, and its row on the card shows the
     token's dates (account 1 takes them from the card's own token);
  3. a turn on an extra account uses that account's token and never account 1's;
     an account without a token uses its folder;
  4. `claude auth status` for an extra account carries its own token, never the
     server's;
  5. end to end through the API: Add an account, then the link, then the code,
     and the token lands in the folder with the account listed on the card; a
     browser that finishes with no code is picked up by the poll; Cancel stops
     the command;
  6. one week before an extra account's token expires, a daily bell notice names
     that account.
"""

import _paths  # noqa: F401
import json
import os
import stat
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-extra-token-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import config as cfgmod  # noqa: E402
import plan_accounts  # noqa: E402

_failed_names = []
CLAUDE = 'anthropic-cli'
MAIN_TOKEN = 'sk-ant-oat01-' + 'One1_-' * 15 + 'AAAA'
WORK_TOKEN = 'sk-ant-oat01-' + 'Two2_-' * 15 + 'BBBB'
DAY = 86400


def check(name, cond, extra='') -> None:
    print(('ok   ' if cond else 'FAIL ') + name + (f'  [{extra}]' if not cond and extra else ''))
    if not cond:
        _failed_names.append(name)


def claude_accounts():
    return plan_accounts.accounts(cfgmod.read_settings()['model'], CLAUDE)


# Section 1: where and how the token is stored.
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
file_text = token_file.read_text(encoding='utf-8')
file_mode = stat.S_IMODE(token_file.stat().st_mode)
check('encrypted on disk', WORK_TOKEN not in file_text, file_text[:80])
check('readable by this user only', os.name != 'posix' or file_mode == 0o600, oct(file_mode))
check('and reads back as is', plan_accounts.claude_token(work_folder) == WORK_TOKEN)
check(
    'no folder, no token',
    plan_accounts.claude_token(None) == ''
    and not plan_accounts.save_claude_token(None, WORK_TOKEN),
)

# Section 2: signed-in state and the dates on each row.
settings = cfgmod.read_settings()
plan_accounts.add(settings['model'], CLAUDE, 'acc2', 'Work')
settings['model'].update(
    claude_auth='token',
    claude_oauth_token=MAIN_TOKEN,
    claude_oauth_token_at=int(time.time()) - 10 * DAY,
)
cfgmod.write_settings(settings)
check(
    'CANARY: an extra account on a token counts as signed in',
    plan_accounts.signed_in(CLAUDE, 'acc2'),
)
rows_by_id = {row['id']: row for row in plan_accounts.view(cfgmod.read_settings()['model'], CLAUDE)}
work_row = rows_by_id.get('acc2') or {}
main_row = rows_by_id.get(plan_accounts.MAIN) or {}
check(
    "the extra account's row gets its token's dates",
    work_row.get('token_set') and work_row.get('token_days_left') == 365,
    work_row,
)
check(
    "account 1's row gets the card's token dates",
    main_row.get('token_set') and main_row.get('token_days_left') == 355,
    main_row,
)
rows_json = json.dumps(rows_by_id)
check('never a token in the rows', MAIN_TOKEN not in rows_json and WORK_TOKEN not in rows_json)


# Section 3: the environment a turn gets on each account. Every engine starts out
# carrying account 1's token, as the server would hand it.
class EngineWithMainToken:
    def _options(self):
        return SimpleNamespace(env={'PATH': '/bin', 'CLAUDE_CODE_OAUTH_TOKEN': MAIN_TOKEN})


def env_for_account(account_id):
    engine = EngineWithMainToken()
    plan_accounts.use(engine, CLAUDE, account_id)
    return engine._options().env


work_env = env_for_account('acc2')
check(
    "CANARY: an extra account runs on ITS token, never account 1's",
    work_env.get('CLAUDE_CODE_OAUTH_TOKEN') == WORK_TOKEN
    and work_env.get('CLAUDE_CONFIG_DIR') == str(work_folder),
    work_env,
)
plan_accounts.home(CLAUDE, 'acc3')
check(
    "an extra account still on its old sign-in runs on its folder, without account 1's token",
    'CLAUDE_CODE_OAUTH_TOKEN' not in env_for_account('acc3'),
)
check(
    "account 1 keeps the card's token",
    env_for_account(plan_accounts.MAIN).get('CLAUDE_CODE_OAUTH_TOKEN') == MAIN_TOKEN,
)

# Section 4: `claude auth status` for an extra account, with a token also set
# server-wide to prove it never leaks in.
import claude_cli  # noqa: E402

last_status_env = {}
original_run = claude_cli.subprocess.run
original_find = claude_cli.find_claude_cli


def answer_auth_status(args, **kw):
    last_status_env['env'] = kw.get('env') or {}
    return SimpleNamespace(
        stdout=json.dumps({'loggedIn': True, 'authMethod': 'oauth_token'}), returncode=0
    )


os.environ['CLAUDE_CODE_OAUTH_TOKEN'] = 'sk-ant-oat01-server-wide-token-xxxxxxxxxxxxxxxx'
claude_cli.find_claude_cli = lambda: '/usr/bin/claude'
claude_cli.subprocess.run = answer_auth_status
work_status = claude_cli.auth_status_folder(work_folder)
work_status_env = dict(last_status_env.get('env') or {})
claude_cli.auth_status_folder(plan_accounts.home(CLAUDE, 'acc3'))
tokenless_status_env = dict(last_status_env.get('env') or {})
claude_cli.subprocess.run = original_run
claude_cli.find_claude_cli = original_find
os.environ.pop('CLAUDE_CODE_OAUTH_TOKEN', None)
check(
    "CANARY: an extra account's status is asked with its own token",
    work_status_env.get('CLAUDE_CODE_OAUTH_TOKEN') == WORK_TOKEN and work_status.get('connected'),
    work_status_env.get('CLAUDE_CODE_OAUTH_TOKEN'),
)
check(
    "never with the server's token",
    'CLAUDE_CODE_OAUTH_TOKEN' not in tokenless_status_env,
    tokenless_status_env.get('CLAUDE_CODE_OAUTH_TOKEN'),
)

# Section 5: end to end through the HTTP API.
import claude_setup_token  # noqa: E402
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

# The stand-in prints a different token depending on whose folder it runs in, so
# the test can tell an extra account's token from account 1's. FAKE_MODE=browser
# finishes without ever reading a code.
STAND_IN_SCRIPT = r"""#!/usr/bin/env python3
import os, sys, time
if sys.argv[1:] == ["--version"]:   # Every sign-in first checks the CLI is new enough
    print("2.1.332 (Claude Code)"); sys.exit(0)
if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
    print("token leaked into setup-token"); sys.exit(3)
url = "https://claude.ai/oauth/authorize?Extra42"
sys.stdout.write("Welcome\r\n\x1b]8;;" + url + "\x07" + url + "\x1b]8;;\x07\r\n Paste code here if prompted > ")
sys.stdout.flush()
if os.environ.get("FAKE_MODE") == "browser":
    time.sleep(0.5)
else:
    code = sys.stdin.readline().strip()
    if code != "good#state":
        sys.stdout.write("\r\nOAuth error: That code wasn't accepted.\r\n"); sys.stdout.flush(); time.sleep(30); sys.exit(1)
cfg = os.environ.get("CLAUDE_CONFIG_DIR", "")
tok = "sk-ant-oat01-" + ("Acc4_-" if cfg.endswith(os.sep + "claude") else "Main_-") * 15 + "CCCC"
sys.stdout.write("\r\nYour OAuth token (valid for 1 year):\r\n\r\n" + tok + "\r\n\r\nStore this token securely.\r\n")
sys.stdout.flush(); time.sleep(0.3)
"""
NEW_ACCOUNT_TOKEN = 'sk-ant-oat01-' + 'Acc4_-' * 15 + 'CCCC'
stand_in_cli = Path(tempfile.mkdtemp(prefix='fake-claude-')) / 'claude'
stand_in_cli.write_text(STAND_IN_SCRIPT, encoding='utf-8')
stand_in_cli.chmod(stand_in_cli.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

if not claude_setup_token.supported():
    print('skip the end-to-end checks: no pseudo-terminal on this machine')
else:
    main.find_claude_cli = lambda: str(stand_in_cli)
    main.warm_pool.POOL.drop_kind = lambda kind: None
    client = TestClient(main.app, base_url='http://127.0.0.1:8080')

    def api_post(path, **body):
        return client.post(path, json={'provider': CLAUDE, **body}).json()

    start_reply = api_post('/plan-accounts/login-start', label='Shop')
    shop_id = start_reply.get('account_id')
    check(
        'CANARY: Add an account gives the sign-in link and asks for a code',
        start_reply.get('ok')
        and start_reply.get('url') == 'https://claude.ai/oauth/authorize?Extra42'
        and start_reply.get('needs_code'),
        start_reply,
    )
    wrong_code_reply = api_post('/plan-accounts/login-code', account_id=shop_id, code='wrong')
    check(
        'a refused code says so and adds nothing',
        wrong_code_reply.get('ok') is False and 'accepted' in wrong_code_reply.get('error', ''),
        wrong_code_reply,
    )
    claude_setup_token.stop()
    api_post('/plan-accounts/login-start', label='Shop', account_id=shop_id)
    code_reply = api_post('/plan-accounts/login-code', account_id=shop_id, code='good#state')
    shop_folder = plan_accounts.home(CLAUDE, shop_id)
    listed_ids = [account['id'] for account in claude_accounts()]
    check(
        'CANARY: the code gives the account its own token, kept in its folder',
        code_reply.get('ok')
        and code_reply.get('connected')
        and plan_accounts.claude_token(shop_folder) == NEW_ACCOUNT_TOKEN,
        code_reply,
    )
    check(
        'and the account is on the card, named',
        shop_id in listed_ids and any(account['label'] == 'Shop' for account in claude_accounts()),
        listed_ids,
    )
    check(
        'the command was stopped and forgets the token',
        claude_setup_token.poll() == {'waiting': False},
    )
    check(
        "account 1's token is untouched",
        cfgmod.read_settings()['model']['claude_oauth_token'] == MAIN_TOKEN,
    )

    # When a browser on the Naota machine completes the sign-in, no code is ever
    # typed; polling has to notice and keep the token.
    os.environ['FAKE_MODE'] = 'browser'
    home_id = api_post('/plan-accounts/login-start', label='Home').get('account_id')
    poll_reply = {}
    for _ in range(40):
        poll_reply = client.get(
            f'/plan-accounts/login-poll?provider={CLAUDE}&account_id={home_id}'
        ).json()
        if poll_reply.get('connected'):
            break
        time.sleep(0.2)
    check(
        'a sign-in finished in the browser is caught by the poll',
        poll_reply.get('connected')
        and plan_accounts.claude_token(plan_accounts.home(CLAUDE, home_id)),
        poll_reply,
    )
    os.environ.pop('FAKE_MODE', None)

    later_id = api_post('/plan-accounts/login-start', label='Later').get('account_id')
    api_post('/plan-accounts/login-cancel', account_id=later_id)
    later_folder = plan_accounts.home(CLAUDE, later_id, create=False) or Path('/nonexistent')
    check(
        "cancelling stops the command and drops the unfinished account's folder",
        claude_setup_token.poll() == {'waiting': False} and not later_folder.exists(),
    )

# Section 6: the reminder shortly before an extra account's token runs out.
bell_notices = []
main.inbox.add = lambda text, **kw: bell_notices.append((text, kw))
main._claude_account_tokens_soon()
check('a fresh token: no reminder', bell_notices == [], bell_notices)
stored_entry = json.loads(token_file.read_text(encoding='utf-8'))
stored_entry['at'] = int(time.time()) - 360 * DAY
token_file.write_text(json.dumps(stored_entry), encoding='utf-8')
main._claude_account_tokens_soon()
check(
    'CANARY: a week before, one bell notice names the account and the step',
    len(bell_notices) == 1
    and 'Work' in bell_notices[0][0]
    and bell_notices[0][1].get('dedup', '').startswith('claude-token-soon:acc2:'),
    bell_notices,
)

print()
if _failed_names:
    print(f'FAILED {len(_failed_names)}: {_failed_names}')
    sys.exit(1)
print('All passed')
