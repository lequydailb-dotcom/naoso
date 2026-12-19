"""Signing in to Claude Code has to work on every machine, whatever CLI version it carries.

    python tests/run.py claude_signin_ready     (no network, no real CLI)

The report behind it: after a Naota update many owners could no longer sign in. Their card read
"Not signed in", and under Connect Claude it said the machine could not fetch the token by itself
and that they should open a terminal, run claude setup-token and paste the token. Three separate
faults produced that, and each one has a part below:

  1. Connect Claude was picked from `auth_token_auto`, a field /claude/status never sent, so a
     machine with no pseudo-terminal (Windows) got a `setup-token` button that could only fail.
     The status route now reports the field, and on such a machine Connect Claude runs the full
     `claude auth login` over plain pipes, extra accounts included.
  2. `claude auth` only exists from Claude Code 2.1.41, and `auth login` only accepts a pasted
     code from 2.1.126. Owners with the daily update switched off stayed on an older CLI and
     every sign-in failed. Each sign-in now brings an older CLI up to date first, once, whatever
     the daily switch says.
  3. An old CLI answers `claude auth status --json` with no JSON at all, which the card read as
     "Not signed in" for good. That answer now means "could not check", never "signed out".
"""

from _paths import ROOT
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-claude-signin-')
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

import claude_cli  # noqa: E402
import claude_setup_token  # noqa: E402
import claude_update  # noqa: E402
import config  # noqa: E402
import deploy_info  # noqa: E402
import main  # noqa: E402
import plan_accounts  # noqa: E402

failures = []
DASHES = '\u2013\u2014'
CLAUDE = 'anthropic-cli'


def check(name, cond, extra=''):
    detail = f'  [{extra}]' if not cond and extra else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failures.append(name)


def snapshot(*targets):
    """Remember attributes before a section swaps them; the returned function puts them back."""
    saved = [(owner, name, getattr(owner, name)) for owner, name in targets]

    def restore():
        for owner, name, value in saved:
            setattr(owner, name, value)

    return restore


class Completed:
    """The three fields of a finished process that the code under test reads."""

    def __init__(self, returncode, stdout, stderr=''):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeClaudeBinary:
    """Answers `claude --version` and `claude update`; once an update works, --version moves on."""

    def __init__(self, before, after, update_rc=0, update_out='Successfully updated', version_rc=0):
        self.before = before
        self.after = after
        self.update_rc = update_rc
        self.update_out = update_out
        self.version_rc = version_rc
        self.updated = False
        self.commands = []

    def __call__(self, cmd, timeout):
        args = cmd[1:]
        self.commands.append(args)
        if args == ['update']:
            self.updated = self.update_rc == 0
            return Completed(self.update_rc, self.update_out)
        if self.version_rc:
            return Completed(self.version_rc, '', 'boom')
        shown = self.after if self.updated else self.before
        return Completed(0, f'{shown} (Claude Code)\n')

    def updates(self):
        return self.commands.count(['update'])

    def version_reads(self):
        return self.commands.count(['--version'])


class HeldUpdate(FakeClaudeBinary):
    """Like FakeClaudeBinary, but `claude update` hangs until the test opens the gate."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.gate = threading.Event()

    def __call__(self, cmd, timeout):
        if cmd[1:] == ['update']:
            self.gate.wait(10)
        return super().__call__(cmd, timeout)


def use_binary(binary):
    claude_update._chay = binary
    return binary


def forget_signin_update():
    claude_update._SIGNIN_UPDATE.update(
        thread=None, from_ver='', to_ver='', done_at=0.0, error='', told=False
    )


def wait_for_background_update():
    worker = claude_update._SIGNIN_UPDATE.get('thread')
    if worker is not None:
        worker.join(10)


def forget_version():
    claude_update._VERSION_CACHE.update(key=None, ver='', ts=0.0)


def below_floor(version):
    return claude_update.older_than(version, claude_update.MIN_SIGNIN)


def has_dash(text):
    return any(ch in text for ch in DASHES)


# ============================================================
# 1. which versions are too old to sign in
# ============================================================
def check_version_floor():
    check('CANARY: 2.1.125 is too old to sign in', below_floor('2.1.125'))
    check('2.1.126 is enough', not below_floor('2.1.126'))
    check(
        '2.1.332 and 2.2.0 are enough',
        not below_floor('2.1.332 (Claude Code)') and not below_floor('2.2.0'),
    )
    check('numbers compare as numbers, not text (2.1.99 < 2.1.126)', below_floor('2.1.99'))
    check('1.0.99 is too old', below_floor('1.0.99'))
    check(
        'an unknown version is never called old (no update on a guess)',
        not below_floor('') and not below_floor('garbage'),
    )
    check(
        'the floor is the version whose `auth login` takes a pasted code',
        claude_update.MIN_SIGNIN == '2.1.126' and claude_update.MIN_AUTH_CMD == '2.1.41',
    )


# ============================================================
# 2. the update check that runs before each sign-in
# ============================================================
def check_up_to_date_and_old_cli():
    forget_signin_update()
    binary = use_binary(FakeClaudeBinary('2.1.332', '2.1.332'))
    answer = claude_update.ensure_for_signin()
    check(
        'a recent CLI signs in as it is, no update',
        answer.get('ok')
        and not answer.get('updated')
        and binary.updates() == 0
        and answer.get('version') == '2.1.332',
        answer,
    )

    # An old CLI is updated in the background; the request returns at once and the card asks again.
    forget_signin_update()
    binary = use_binary(FakeClaudeBinary('2.1.40', '2.1.332'))
    started_at = time.time()
    answer = claude_update.ensure_for_signin()
    check(
        'CANARY: an old CLI is updated before the sign-in, even with the daily update off',
        answer.get('ok') is False and answer.get('updating') and answer.get('version') == '2.1.40',
        answer,
    )
    check(
        'the request does not wait for the update (a tunnel cuts a request at about 100 s)',
        time.time() - started_at < 5,
    )
    wait_for_background_update()
    check('the update ran once, in the background', binary.updates() == 1, binary.commands)
    answer = claude_update.ensure_for_signin()
    check(
        'asked again once it is done: the sign-in goes on and says from which version to which',
        answer.get('ok')
        and answer.get('updated')
        and (answer.get('from'), answer.get('to')) == ('2.1.40', '2.1.332'),
        answer,
    )
    state = claude_update.doc_trang_thai
    check(
        "the card's version line hears of it (state file, reason dang-nhap)",
        state().get('sau') == '2.1.332' and state().get('ly_do') == 'dang-nhap',
    )
    answer = claude_update.ensure_for_signin()
    check('the update note is given once', answer.get('ok') and not answer.get('updated'), answer)


def check_double_click_runs_one_update():
    forget_signin_update()
    binary = use_binary(HeldUpdate('2.1.40', '2.1.332'))
    first = claude_update.ensure_for_signin()
    second = claude_update.ensure_for_signin()
    binary.gate.set()
    wait_for_background_update()
    check(
        "a second click while it runs gets 'updating', not a second update",
        first.get('updating') and second.get('updating') and binary.updates() == 1,
        (first, second, binary.commands),
    )


def check_failed_update():
    forget_signin_update()
    brew_note = 'Checking...\nClaude is managed by Homebrew. Run brew upgrade.'
    binary = use_binary(FakeClaudeBinary('2.1.100', '2.1.100', update_rc=1, update_out=brew_note))
    claude_update.ensure_for_signin()
    wait_for_background_update()
    answer = claude_update.ensure_for_signin(strict=True)
    error = answer.get('error', '')
    check(
        'CANARY: `claude auth login` on a CLI that stays too old stops with the one command to run',
        answer.get('ok') is False
        and answer.get('outdated')
        and 'claude update' in error
        and '2.1.100' in error,
        answer,
    )
    check("and the CLI's own reason", 'Homebrew' in error, answer)
    check('no em or en dash in it', not has_dash(error))
    answer = claude_update.ensure_for_signin(strict=False)
    check(
        'CANARY: `setup-token` goes on there (it works on older versions, as before this change)',
        answer.get('ok'),
        answer,
    )
    check(
        'clicks right after a failed update do not run it again',
        binary.updates() == 1,
        binary.commands,
    )
    later = time.time() + claude_update.RETRY_AFTER_S + 1
    answer = claude_update.ensure_for_signin(now=later)
    wait_for_background_update()
    check(
        'ten minutes later a click tries the update again',
        answer.get('updating') and binary.updates() == 2,
        (answer, binary.commands),
    )

    forget_signin_update()
    use_binary(FakeClaudeBinary('2.1.100', '2.1.110'))
    claude_update.ensure_for_signin()
    wait_for_background_update()
    answer = claude_update.ensure_for_signin()
    check(
        'an update that lands still below the floor is reported, not signed in',
        answer.get('ok') is False and '2.1.110' in answer.get('error', ''),
        answer,
    )


def check_update_not_allowed_here():
    forget_signin_update()
    os.environ[claude_update._ENV] = '0'
    binary = use_binary(FakeClaudeBinary('2.1.100', '2.1.332'))
    answer = claude_update.ensure_for_signin()
    check(
        'NAOTA_CLAUDE_AUTO_UPDATE=0 pins the CLI: no update, the command to run instead',
        answer.get('ok') is False
        and binary.updates() == 0
        and claude_update._ENV in answer.get('error', ''),
        answer,
    )
    loose = claude_update.ensure_for_signin(strict=False)
    check('there `setup-token` still goes on', loose.get('ok'))
    os.environ.pop(claude_update._ENV, None)

    deploy_info.deploy_mode = lambda: 'docker'
    binary = use_binary(FakeClaudeBinary('2.1.100', '2.1.332'))
    answer = claude_update.ensure_for_signin()
    check(
        'Docker: no update (the image ships Claude Code), says to update Naota',
        answer.get('ok') is False and binary.updates() == 0 and 'Docker' in answer.get('error', ''),
        answer,
    )
    deploy_info.deploy_mode = lambda: 'linux'


def check_check_never_blocks():
    binary = use_binary(FakeClaudeBinary('', '', version_rc=1))
    answer = claude_update.ensure_for_signin()
    check(
        'a version that cannot be read lets the sign-in go on, no update',
        answer.get('ok') and binary.updates() == 0,
        answer,
    )

    claude_cli.find_claude_cli = lambda: None
    check(
        'no CLI: the sign-in itself says Claude Code is missing',
        claude_update.ensure_for_signin().get('ok'),
    )
    claude_cli.find_claude_cli = lambda: '/fake/claude'

    def crash(cmd, timeout):
        raise RuntimeError('x')

    use_binary(crash)
    check('a broken check never blocks the sign-in', claude_update.ensure_for_signin().get('ok'))


def check_version_cache():
    # The card hint uses a remembered version: one `--version` per binary, not one per redraw.
    forget_version()
    binary = use_binary(FakeClaudeBinary('2.1.100', '2.1.332'))
    first = claude_update.cli_version()
    second = claude_update.cli_version()
    check(
        "the card's version is remembered",
        first == second == '2.1.100' and binary.version_reads() == 1,
        binary.commands,
    )
    check('an old one is flagged for the card', claude_update.outdated_for_signin())
    an_hour_on = time.time() + claude_update.VERSION_TTL + 1
    check(
        'an hour later it is read again',
        claude_update.cli_version(now=an_hour_on) == '2.1.100' and binary.version_reads() == 2,
    )
    check(
        'Check again reads it anew',
        claude_update.cli_version(fresh=True) == '2.1.100' and binary.version_reads() == 3,
    )
    claude_update.cap_nhat('tay')
    check(
        'after an update it is read again at once',
        claude_update.cli_version() == '2.1.332',
        claude_update._VERSION_CACHE,
    )

    forget_version()
    binary = use_binary(FakeClaudeBinary('', '', version_rc=1))
    claude_update.cli_version()
    claude_update.cli_version()
    check(
        'a version that cannot be read is not asked for on every page draw',
        binary.version_reads() == 1,
        binary.commands,
    )
    claude_update.cli_version(now=time.time() + claude_update.VERSION_FAIL_TTL + 1)
    check('but a few minutes later it is', binary.version_reads() == 2, binary.commands)


def check_signin_update():
    claude_cli.find_claude_cli = lambda: '/fake/claude'
    deploy_info.deploy_mode = lambda: 'linux'
    os.environ.pop(claude_update._ENV, None)
    # As in the owner's screenshot the daily update is off; a sign-in must still lift an old CLI.
    settings = config.read_settings()
    config.write_settings({**settings, 'model': {claude_update.SETTING_KEY: False}})
    check('the daily update is off in these checks', not claude_update.bat())

    check_up_to_date_and_old_cli()
    check_double_click_runs_one_update()
    check_failed_update()
    check_update_not_allowed_here()
    check_check_never_blocks()
    check_version_cache()


# ============================================================
# 3. no JSON from an old CLI means "could not check", not "signed out"
# ============================================================
real_run = subprocess.run
status_reply = {}


def run_with_scripted_status(cmd, *args, **kwargs):
    if list(cmd[1:]) == ['auth', 'status', '--json']:
        return status_reply['now']
    return real_run(cmd, *args, **kwargs)


def status_for(reply):
    status_reply['now'] = reply
    claude_cli.auth_quen_cache()
    return claude_cli.auth_status(bo_qua_cache=True)


def check_status_reading():
    status = status_for(Completed(1, '', "error: unknown option '--json'"))
    check(
        'CANARY: a CLI with no `auth` command reads as unknown, not as signed out',
        status.get('unknown') and not status.get('connected'),
        status,
    )
    check('and says why', 'unknown option' in (status.get('error') or ''), status)

    status = status_for(Completed(1, '{"loggedIn": false, "authMethod": "none"}'))
    check(
        'a real signed-out answer is still signed out',
        status.get('connected') is False and not status.get('unknown'),
        status,
    )

    noisy = 'Warning: something\n{"loggedIn": true, "email": "a@b.c", "subscriptionType": "max"}'
    status = status_for(Completed(0, noisy))
    check(
        'a line printed before the JSON does not hide the answer',
        status.get('connected') and status.get('email') == 'a@b.c',
        status,
    )

    # Other tests build their fakes without stderr, so this one leaves it out as well.
    status_reply['now'] = SimpleNamespace(returncode=0, stdout='')
    check(
        "an extra account's folder: no JSON is unknown too",
        claude_cli.auth_status_folder('/tmp/x').get('unknown'),
    )


# ============================================================
# 4. the routes behind Connect Claude and the extra accounts
# ============================================================
calls = []
strict_flags = []
pasted = {}


def scripted_check(answer):
    """A stand-in for ensure_for_signin that notes the strict flag and returns a fixed answer."""

    def ensure(cli=None, strict=True, now=None):
        strict_flags.append(strict)
        return dict(answer)

    return ensure


def fake_login_start(env=None):
    calls.append(('login', env))
    return {'ok': True, 'url': 'https://x/oauth/authorize?a'}


def fake_token_start(cli, env=None):
    calls.append(('token', env))
    return {'ok': True, 'url': 'https://x/oauth/authorize?b'}


def fake_code(code):
    pasted.setdefault('code', code)
    return {'ok': True}


def fake_drop(kind):
    calls.append(('drop', kind))


def kinds_called(kind):
    return [entry for entry in calls if entry[0] == kind]


def check_status_route():
    # /claude/status tells the card whether Connect Claude may run `setup-token` on this machine.
    claude_setup_token.supported = lambda: False
    status = main.claude_status()
    check(
        'CANARY: /claude/status says when this machine cannot run setup-token (Windows)',
        status.get('auth_token_auto') is False,
        {key: status.get(key) for key in ('auth_token_auto', 'auth_login_first')},
    )
    check('and that the full sign-in is not chained there', status.get('auth_login_first') is False)
    check(
        'and flags a CLI too old to sign in, with its version',
        status.get('cli_outdated') is True
        and status.get('cli_version') == '2.1.40'
        and status.get('cli_min') == claude_update.MIN_SIGNIN,
        status,
    )
    claude_setup_token.supported = lambda: True
    check(
        'a machine that can: auth_token_auto is true',
        main.claude_status().get('auth_token_auto') is True,
    )


def check_connect_claude():
    # Connect Claude brings the CLI up to date first and tells the card it did.
    claude_update.ensure_for_signin = scripted_check(
        {'ok': True, 'updated': True, 'from': '2.1.40', 'to': '2.1.332'}
    )
    main.auth_login_ui_start = fake_login_start
    claude_setup_token.start = fake_token_start
    main._PROV_MODELS_CACHE[CLAUDE] = {'ids': ['old']}
    reply = main.claude_login_start()
    check(
        'CANARY: the sign-in starts after the update and says it ran',
        reply.get('ok')
        and reply.get('cli_updated') == {'from': '2.1.40', 'to': '2.1.332'}
        and ('login', None) in calls,
        reply,
    )
    check(
        "the newer CLI's models are read again, warm processes of the old binary dropped",
        CLAUDE not in main._PROV_MODELS_CACHE and ('drop', 'claude') in calls,
    )
    reply = main.claude_token_start()
    check(
        "the token's start gets the same check",
        reply.get('ok') and reply.get('cli_updated') and kinds_called('token'),
        reply,
    )
    check(
        'CANARY: strict for `claude auth login`, not for `setup-token` (it works on older versions)',
        strict_flags == [True, False],
        strict_flags,
    )

    calls.clear()
    claude_update.ensure_for_signin = scripted_check(
        {'ok': False, 'updating': True, 'version': '2.1.40', 'error': 'updating'}
    )
    reply = main.claude_login_start()
    check(
        "while the update runs, the start answers at once with 'updating' and starts nothing",
        reply.get('updating') and not calls,
        (reply, calls),
    )
    claude_update.ensure_for_signin = scripted_check(
        {'ok': False, 'outdated': True, 'error': 'too old: claude update'}
    )
    reply = main.claude_login_start()
    check(
        'CANARY: a CLI that stays too old: no sign-in is started, the reason goes to the card',
        reply.get('ok') is False and reply.get('outdated') and not calls,
        (reply, calls),
    )
    check(
        'the same for the token',
        main.claude_token_start().get('ok') is False and not calls,
        calls,
    )
    claude_update.ensure_for_signin = scripted_check({'ok': True, 'version': '2.1.332'})
    check('an up-to-date CLI: no update note', 'cli_updated' not in main.claude_login_start())


def check_extra_accounts():
    from fastapi.testclient import TestClient

    client = TestClient(main.app, base_url='http://127.0.0.1:8080')

    def start(label):
        body = {'provider': CLAUDE, 'label': label}
        return client.post('/plan-accounts/login-start', json=body).json()

    def poll(account_id):
        url = f'/plan-accounts/login-poll?provider={CLAUDE}&account_id={account_id}'
        return client.get(url).json()

    def credentials_file(account_id):
        return Path(plan_accounts.home(CLAUDE, account_id)) / '.credentials.json'

    def account_folders():
        return sorted(entry.name for entry in plan_accounts.root().iterdir())

    calls.clear()
    strict_flags.clear()
    claude_setup_token.supported = lambda: False
    reply = start('Win')
    account_id = reply.get('account_id')
    folder = plan_accounts.home(CLAUDE, account_id)
    logins = kinds_called('login')
    check(
        'CANARY: Windows: an extra account signs in with `claude auth login` into its own folder',
        reply.get('ok')
        and reply.get('needs_code')
        and logins
        and logins[-1][1].get('CLAUDE_CONFIG_DIR') == str(folder)
        and not kinds_called('token'),
        (reply, calls),
    )
    check(
        'its version check is strict (it is `claude auth login`)',
        strict_flags == [True],
        strict_flags,
    )

    main.auth_login_ui_code = fake_code
    credentials_file(account_id).write_text(
        '{"claudeAiOauth": {"accessToken": "a"}}', encoding='utf-8'
    )
    body = {'provider': CLAUDE, 'account_id': account_id, 'code': 'abc#1'}
    reply = client.post('/plan-accounts/login-code', json=body).json()
    model_settings = config.read_settings()['model']
    known_ids = [entry['id'] for entry in plan_accounts.accounts(model_settings, CLAUDE)]
    check(
        'its code goes to that sign-in, and the account is added',
        reply.get('ok')
        and reply.get('connected')
        and pasted.get('code') == 'abc#1'
        and account_id in known_ids,
        reply,
    )

    second_id = start('Win2').get('account_id')
    claude_cli.auth_login_ui_poll = lambda: {'ok': True, 'waiting': True, 'connected': False}
    still_waiting = poll(second_id)
    credentials_file(second_id).write_text('{}', encoding='utf-8')
    claude_cli.auth_login_ui_poll = lambda: {'ok': True, 'connected': True}
    finished = poll(second_id)
    check(
        'a sign-in finished in the browser is caught by the poll',
        still_waiting.get('connected') is False and finished.get('connected') is True,
        (still_waiting, finished),
    )

    calls.clear()
    strict_flags.clear()
    claude_setup_token.supported = lambda: True
    reply = start('Linux')
    check(
        'Linux and Mac: extra accounts keep the long-lived token',
        reply.get('ok') and kinds_called('token') and not kinds_called('login'),
        calls,
    )
    check('and their version check is not strict', strict_flags == [False], strict_flags)
    cancel = {'provider': CLAUDE, 'account_id': reply.get('account_id')}
    client.post('/plan-accounts/login-cancel', json=cancel)

    calls.clear()
    folders_before = account_folders()
    claude_update.ensure_for_signin = scripted_check(
        {'ok': False, 'updating': True, 'version': '2.1.40', 'error': 'updating'}
    )
    reply = start('Wait')
    check(
        "CANARY: an extra account waiting for the update: 'updating' at once, no folder left behind",
        reply.get('updating') and not calls and account_folders() == folders_before,
        (reply, calls),
    )
    claude_update.ensure_for_signin = scripted_check(
        {'ok': False, 'outdated': True, 'error': 'too old'}
    )
    reply = start('Old')
    check(
        'an extra account on a CLI that stays too old: nothing starts, the reason shows',
        reply.get('ok') is False and reply.get('error') == 'too old' and not calls,
        (reply, calls),
    )


def check_routes():
    main.find_claude_cli = lambda: '/fake/claude'
    main.warm_pool.POOL.drop_kind = fake_drop

    def signed_out(bo_qua_cache=False):
        return {'connected': False}

    def old_version(cli=None, fresh=False, now=None):
        return '2.1.40'

    main.claude_auth_status = signed_out
    claude_update.cli_version = old_version
    check_status_route()
    check_connect_claude()
    check_extra_accounts()


# ============================================================
# 5. the card's strings
# ============================================================
def check_card_strings():
    i18n_dir = ROOT / 'dashboard' / 'i18n'
    vi = json.loads((i18n_dir / 'vi.json').read_text(encoding='utf-8'))
    en = json.loads((i18n_dir / 'en.json').read_text(encoding='utf-8'))
    for key in (
        'models.tok_info_manual',
        'models.tok_info_manual_on',
        'models.cc_old',
        'models.cc_upd_first',
        'models.cc_upd_signin',
        'models.tok_skip',
    ):
        check(
            f'{key} in vi and en, no em or en dash',
            vi.get(key) and en.get(key) and not has_dash(vi[key] + en[key]),
        )
    windows_hint_vi = vi['models.tok_info_manual']
    check(
        'the Windows (i) gives the command to run on this machine',
        'claude setup-token' not in windows_hint_vi
        and 'PowerShell' in windows_hint_vi
        and 'PowerShell' in en['models.tok_info_manual'],
    )


check_version_floor()

saved_env = os.environ.get(claude_update._ENV)
restore_update_patches = snapshot(
    (claude_update, '_chay'),
    (claude_cli, 'find_claude_cli'),
    (deploy_info, 'deploy_mode'),
)
try:
    check_signin_update()
finally:
    restore_update_patches()
    if saved_env is None:
        os.environ.pop(claude_update._ENV, None)
    else:
        os.environ[claude_update._ENV] = saved_env
    forget_signin_update()

claude_cli.find_claude_cli = lambda: '/fake/claude'
subprocess.run = run_with_scripted_status
try:
    check_status_reading()
finally:
    subprocess.run = real_run
    claude_cli.auth_quen_cache()

restore_route_patches = snapshot(
    (main, 'find_claude_cli'),
    (main, 'auth_login_ui_start'),
    (main, 'auth_login_ui_code'),
    (claude_setup_token, 'start'),
    (claude_setup_token, 'supported'),
    (claude_update, 'ensure_for_signin'),
    (main, 'claude_auth_status'),
    (claude_cli, 'auth_login_ui_poll'),
    (claude_update, 'cli_version'),
)
try:
    check_routes()
finally:
    restore_route_patches()

check_card_strings()

print()
if failures:
    print(f'FAILED {len(failures)}: ' + ' | '.join(failures))
    sys.exit(1)
print('All passed')
