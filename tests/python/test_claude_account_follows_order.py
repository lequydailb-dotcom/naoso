"""Every Claude run obeys the account order on the Claude Code card, and the card says which
claude.ai sign-in is the one running.

    python tests/run.py claude_account_follows_order

The report (Docker on a VPS, two Claude accounts, Pro and Max): account 1's claude.ai sign-in had
ended up on the Pro account. Getting a new long-lived token replaced only the backup (the sign-in
with claude.ai connectors goes first), and the card never said which account the sign-in belonged
to. The customer then added the Max account, moved it to the top and switched account 1 off, and
still:
  - the no-tool shortcut, titles, bots with tools, the wiki lint, workflow steps and voice calls
    kept running on account 1, because only dashboard chat, Telegram and background work chose an
    account;
  - the usage ring kept showing the Pro account's 71% and plan name, read from account 1 whatever
    was running.
Now the engine factory starts every engine on the account that should run, the voice call does
the same, the meter is stored per account, the ring names the account in use, and the card names
the claude.ai sign-in and offers to switch it.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-claude-acc-order-')
os.environ.pop('CLAUDE_CODE_OAUTH_TOKEN', None)

import config  # noqa: E402
import plan_accounts  # noqa: E402
import plan_limits  # noqa: E402

failed = []


def check(name, cond, more=''):
    shown = f'  {str(more)[:300]}' if more and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        failed.append(name)


CLAUDE = 'anthropic-cli'
MAX_TOKEN = 'sk-ant-oat01-' + 'M' * 60
FIRST_TOKEN = 'sk-ant-oat01-' + 'A' * 60
MAX_FIRST = [
    {'id': 'acc_max', 'label': 'Claude Max', 'enabled': True},
    {'id': 'main', 'label': '', 'enabled': False},
]
MAIN_FIRST = [
    {'id': 'main', 'label': '', 'enabled': True},
    {'id': 'acc_max', 'label': 'Claude Max', 'enabled': True},
]


def save_order(accounts):
    current = config.read_settings()
    model = current.setdefault('model', {})
    model['claude_auth'] = 'token'
    model['claude_oauth_token'] = FIRST_TOKEN
    model.setdefault('accounts', {})[CLAUDE] = accounts
    config.write_settings(current)
    return model


def read_i18n(lang):
    return json.loads((ROOT / f'dashboard/i18n/{lang}.json').read_text(encoding='utf-8'))


max_folder = plan_accounts.home(CLAUDE, 'acc_max')
check(
    'an extra account has its own folder',
    max_folder is not None and Path(max_folder).is_dir(),
    max_folder,
)
check('its long-lived token is kept there', plan_accounts.save_claude_token(max_folder, MAX_TOKEN))

# 1. Max on top, account 1 off: the account that should run is Max.
model = save_order(MAX_FIRST)
in_use = plan_accounts.current(model, CLAUDE)
check('the account in use is the Max one', in_use == 'acc_max', in_use)

# 2. Every engine starts on it (via the factory), not only the chat turns that applied it themselves.
import claude_cli  # noqa: E402

try:
    engine = claude_cli.claude_engine(
        system_prompt='x', cwd=os.environ['NAOTA_STATE_DIR'], tag='lint'
    )
    config_dir = getattr(engine, 'claude_config_dir', None)
    check(
        "a new engine runs on the Max account's folder", config_dir == str(max_folder), config_dir
    )
    check(
        "with the Max account's own token, not account 1's",
        getattr(engine, 'claude_account_token', '') == MAX_TOKEN,
    )
except Exception as exc:  # noqa: BLE001
    check('the engine factory builds an engine here', False, f'{type(exc).__name__}: {exc}')

# 3. A voice call builds its own options, on the same account.
direct_env = plan_accounts.claude_env(
    model, {'PATH': '/bin', 'CLAUDE_CODE_OAUTH_TOKEN': FIRST_TOKEN}
)
check(
    'a direct run gets the Max folder',
    direct_env.get('CLAUDE_CONFIG_DIR') == str(max_folder),
    direct_env,
)
check(
    "and the Max token in place of account 1's",
    direct_env.get('CLAUDE_CODE_OAUTH_TOKEN') == MAX_TOKEN,
    direct_env,
)
check(
    'the voice call uses it',
    'plan_accounts.claude_env(' in (SERVER / 'voice_brain.py').read_text(encoding='utf-8'),
)
main_first_model = save_order(MAIN_FIRST)
untouched = {'PATH': '/bin', 'CLAUDE_CODE_OAUTH_TOKEN': FIRST_TOKEN}
check(
    'account 1 first: the environment is left as it was',
    plan_accounts.claude_env(main_first_model, untouched) is untouched,
)

# 4. The usage meter is kept per account.
FAR_FUTURE = 4102444800
plan_limits.ghi(
    'claude',
    {
        'five_hour': {'pct': 71, 'resets_at': FAR_FUTURE},
        'seven_day': {'pct': 22, 'resets_at': FAR_FUTURE},
    },
    acc='main',
)
check(
    'account 1 runs: its meter shows',
    (plan_limits.doc().get('claude') or {}).get('max') == 71,
    plan_limits.doc(),
)
save_order(MAX_FIRST)
check(
    "the Max account runs: account 1's 71% is not shown for it",
    plan_limits.doc().get('claude') is None,
    plan_limits.doc().get('claude'),
)
plan_limits.ghi('claude', {'five_hour': {'pct': 4, 'resets_at': FAR_FUTURE}}, acc='acc_max')
meter = plan_limits.doc().get('claude') or {}
check(
    "the Max account's first report starts afresh (no Pro week left over)",
    meter.get('max') == 4 and 'seven_day' not in meter,
    meter,
)
check(
    'the meter hook names the account in use',
    'acc=claude_account_now()' in (SERVER / 'plan_limits.py').read_text(encoding='utf-8'),
)

# 5. The ring's plan name is the account in use.
import main  # noqa: E402

ring_label = main._claude_plan_name_now()
check(
    'the ring names the Max account (its plan, else the name given to it)',
    ring_label == 'Claude Max',
    ring_label,
)

# 6. The card: the claude.ai sign-in is named and can be switched.
console_js = (ROOT / 'dashboard/console.js').read_text(encoding='utf-8')
check(
    "token mode names the sign-in's e-mail and plan while it runs",
    "acctLine('anthropic-cli', d.auth_runs_on === 'login' ? [d.email, d.plan] : [])" in console_js,
)
check(
    'the token row says which claude.ai account is in use',
    'models.conn_who' in console_js and 'whoRow' in console_js,
)
check(
    'a button switches the claude.ai account',
    all(
        snippet in console_js
        for snippet in (
            'data-conn-switch',
            "startClaudeToken(el, box, 'relogin')",
            "CLAUDE_FLOWS.relogin = { ...CLAUDE_FLOWS.login, s1: 'models.conn_s1_switch' }",
        )
    ),
)
for lang in ('vi', 'en'):
    words = read_i18n(lang)
    check(
        f'its words exist in {lang}',
        all(
            words.get(key)
            for key in ('models.conn_who', 'models.conn_switch', 'models.conn_s1_switch')
        ),
    )

# 7. Connect Claude: step 2 (the backup token) failing after step 1 signed in (same customer, 23:12).
import claude_setup_token  # noqa: E402

check(
    'setup-token gets 45 s to print its link on a busy machine',
    claude_setup_token.START_WAIT_S >= 45,
)
setup_src = (SERVER / 'claude_setup_token.py').read_text(encoding='utf-8')
check(
    'nothing printed at all is told apart from a refused sign-in',
    'chưa in ra gì sau' in setup_src and 'printed nothing in' in setup_src,
)
check(
    'step 2 failing says step 1 is done, with a retry and Later that draws the card connected',
    all(
        snippet in console_js
        for snippet in (
            "t('models.tok_backup_fail', { err: errText })",
            'data-tok-retry',
            'data-tok-done',
            'if (msgEl && F.later)',
        )
    ),
)
for lang in ('vi', 'en'):
    check(
        f'the step-2 words exist in {lang}',
        '{err}' in (read_i18n(lang).get('models.tok_backup_fail') or ''),
    )

if failed:
    print(f'\nFAIL - test_claude_account_follows_order: {len(failed)}')
    raise SystemExit(1)
print('\nOK - test_claude_account_follows_order: all pass')
