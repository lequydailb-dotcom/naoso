"""The ChatGPT model list is read from the account a Codex run would use right now, not always from
account 1.

    python tests/run.py chatgpt_model_list_account      (no network, no Codex CLI)

The bug: the Models page offered only 3 GPT models. Account 1 (a Free plan) was switched off on the
ChatGPT card and an extra Plus account was switched on. Chat turns ran on Plus, but
`openai_oauth.list_models` always asked account 1: it copied account 1's tokens into the shared
~/.codex and queried the Codex app-server there, so the picker showed the Free plan's 3 models
instead of the Plus plan's 10, and every refresh wrote the 3 back over the 10. The picker then kept
that stale list for good, since it opened from `peek` and only asked when it had nothing.

The scene is rebuilt here with a fake Codex that answers one list per login folder.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import importlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

SCRATCH = Path(tempfile.mkdtemp(prefix='naota-gpt-list-'))
os.environ['NAOTA_STATE_DIR'] = str(SCRATCH / 'state')
FAKE_HOME = SCRATCH / 'home'
(FAKE_HOME / '.codex').mkdir(parents=True, exist_ok=True)
os.environ['HOME'] = str(FAKE_HOME)
os.environ['USERPROFILE'] = str(FAKE_HOME)
os.environ.pop('CODEX_HOME', None)
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import codex_models  # noqa: E402
import config  # noqa: E402
import model_routing  # noqa: E402
import openai_oauth  # noqa: E402
import plan_accounts  # noqa: E402

failures = []


def check(name, cond, more=''):
    shown = ('  [' + str(more) + ']') if more and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        failures.append(name)


PROVIDER = 'openai-oauth'
FREE_MODELS = ['gpt-6-luna', 'gpt-5.6-terra', 'gpt-5.6-luna']
PLUS_MODELS = [
    'gpt-6.2-sol',
    'gpt-6.2-astra',
    'gpt-6.1-terra',
    'gpt-6.1-sol',
    'gpt-6-astra',
    'gpt-6-sol',
    'gpt-6-luna',
    'gpt-5.6-sol',
    'gpt-5.6-terra',
    'gpt-5.6-luna',
]

# --- the scene: account 1 signed in through Naota (Free), plus one extra signed-in account (Plus)
settings = config.read_settings()
settings['model']['openai_oauth'] = {
    'access_token': 'free-at',
    'refresh_token': 'free-rt',
    'id_token': '',
    'account_id': 'acct-free',
    'plan': 'free',
    'expires_at': 9e12,
}
plan_accounts.add(settings['model'], PROVIDER, 'acc_plus', 'Plus')
config.write_settings(settings)
PLUS_HOME = plan_accounts.home(PROVIDER, 'acc_plus')
plus_tokens = {
    'tokens': {'access_token': 'plus-at', 'refresh_token': 'plus-rt', 'account_id': 'acct-plus'}
}
(PLUS_HOME / 'auth.json').write_text(json.dumps(plus_tokens), encoding='utf-8')
SHARED_AUTH = FAKE_HOME / '.codex' / 'auth.json'

# A fake Codex app-server: every login folder answers with its own plan's list.
queried_homes = []


def fake_codex_list(timeout=20.0, cli_path=None, popen_factory=None, codex_home=None):
    queried_homes.append(codex_home)
    ids = PLUS_MODELS if codex_home == str(PLUS_HOME) else FREE_MODELS
    return {'models': list(ids), 'items': [], 'default_model': ids[0], 'source': 'codex-app-server'}


bridge_writes = []


def record_bridge():
    bridge_writes.append(1)
    return True


codex_models.list_models = fake_codex_list
openai_oauth.write_codex_auth = record_bridge


def arrange_accounts(main_on=True, plus_on=True, order=('main', 'acc_plus')):
    current = config.read_settings()
    switched_on = {'main': main_on, 'acc_plus': plus_on}
    plan_accounts.save(
        current['model'],
        PROVIDER,
        [{'id': account, 'label': '', 'enabled': switched_on[account]} for account in order],
    )
    config.write_settings(current)
    return current['model']


class EngineStub:
    codex_home = None


def chat_account(model_cfg):
    """Which account a chat turn is aimed at, through the path chat itself uses."""
    return plan_accounts.apply(EngineStub(), PROVIDER, model_cfg)


def fresh():
    queried_homes.clear()
    bridge_writes.clear()


# --- 1. the owner's scene: account 1 (Free) off, Plus on
model_cfg = arrange_accounts(main_on=False, plus_on=True)
fresh()
listed = openai_oauth.list_models()
check(
    "account 1 switched off: the list is the Plus account's 10 models",
    listed == PLUS_MODELS,
    listed,
)
check(
    "...asked in the Plus account's own login folder",
    queried_homes == [str(PLUS_HOME)],
    queried_homes,
)
check(
    "...without writing account 1's tokens into the shared ~/.codex",
    bridge_writes == [] and not SHARED_AUTH.exists(),
)
check(
    'the list comes from the same account a chat turn runs on',
    plan_accounts.current(model_cfg, PROVIDER) == chat_account(model_cfg) == 'acc_plus',
    (plan_accounts.current(model_cfg, PROVIDER), chat_account(model_cfg)),
)

# --- 2. a refresh asks the same account again, and nothing writes the 3 back
check(
    "asking again still gives 10, never falls back to account 1's 3",
    openai_oauth.list_models() == PLUS_MODELS and len(queried_homes) == 2,
)

# --- 3. one account only, or account 1 first and on: exactly as before
model_cfg = arrange_accounts(main_on=True, plus_on=True)
fresh()
check('account 1 on and first: its own list, as before', openai_oauth.list_models() == FREE_MODELS)
check(
    "...asked in account 1's folder after bridging its tokens, as before",
    queried_homes == [None] and bridge_writes == [1],
)
check('...and the chat runs there too', chat_account(model_cfg) == 'main')

model_cfg = arrange_accounts(main_on=True, plus_on=True, order=('acc_plus', 'main'))
queried_homes.clear()
check(
    'Plus moved first: the list follows the order',
    openai_oauth.list_models() == PLUS_MODELS and chat_account(model_cfg) == 'acc_plus',
)

# --- 4. Plus is resting after running out of quota: the list follows whichever account answers now
model_cfg = arrange_accounts(main_on=True, plus_on=True, order=('acc_plus', 'main'))
model_routing.mark_rest(PROVIDER, 'acc_plus', seconds=3600)
queried_homes.clear()
check(
    'Plus resting, account 1 on: list and chat both on account 1',
    openai_oauth.list_models() == FREE_MODELS
    and chat_account(model_cfg) == 'main'
    and queried_homes == [None],
)
model_routing.clear_rest(PROVIDER, 'acc_plus')

# --- 5. every account off: the same answer as chat gives (account 1, which reports its own error)
model_cfg = arrange_accounts(main_on=False, plus_on=False)
check(
    'every account off: listing and chat agree',
    plan_accounts.current(model_cfg, PROVIDER) == chat_account(model_cfg) == 'main',
)

# --- 6. an account named explicitly is asked as named (image generation asks the account it draws on)
arrange_accounts(main_on=True, plus_on=True)
queried_homes.clear()
check(
    "account_key='acc_plus' asks that account even when account 1 runs chat",
    openai_oauth.list_models('acc_plus') == PLUS_MODELS and queried_homes == [str(PLUS_HOME)],
)
check(
    "an extra account that is not signed in gives no list (not account 1's)",
    openai_oauth.list_models('acc_gone') is None,
)

# --- 7. an old Codex CLI without model/list: the backend is asked with that SAME account's token
codex_models.list_models = lambda **_kw: None
backend_tokens = []
real_backend = openai_oauth._list_models_backend
real_creds_for = openai_oauth.valid_creds_for


def recording_backend(creds):
    backend_tokens.append((creds or {}).get('access_token'))
    return ['x']


openai_oauth._list_models_backend = recording_backend
openai_oauth.valid_creds_for = lambda key: {'access_token': key + '-at', 'account_id': ''}
arrange_accounts(main_on=False, plus_on=True)
openai_oauth.list_models()
check(
    "fallback path uses the Plus account's token, not account 1's",
    backend_tokens == ['acc_plus-at'],
    backend_tokens,
)
openai_oauth._list_models_backend = real_backend
openai_oauth.valid_creds_for = real_creds_for
codex_models.list_models = fake_codex_list

# --- 8. codex_models really starts the app-server in the folder it is given
reloaded = importlib.reload(codex_models)
spawn_env = {}


def stop_at_spawn(argv, **kwargs):
    spawn_env['home'] = (kwargs.get('env') or {}).get('CODEX_HOME')
    raise OSError('stop here')


reloaded.list_models(
    timeout=1, cli_path='codex-fake', popen_factory=stop_at_spawn, codex_home=str(PLUS_HOME)
)
check(
    "app-server spawned for an extra account gets that account's CODEX_HOME",
    spawn_env.get('home') == str(PLUS_HOME),
    spawn_env,
)
reloaded.list_models(timeout=1, cli_path='codex-fake', popen_factory=stop_at_spawn)
check(
    "without codex_home it keeps account 1's folder, as before",
    spawn_env.get('home') == str(FAKE_HOME / '.codex'),
    spawn_env,
)
codex_models.list_models = fake_codex_list
openai_oauth.codex_models = codex_models

# --- 9. /provider/models: a list cached for one account is not served for another
import main  # noqa: E402

main.openai_oauth.list_models = lambda key=None: list(
    PLUS_MODELS if key == 'acc_plus' else FREE_MODELS
)
main._PROV_MODELS_CACHE.clear()


def server_list():
    return asyncio.run(main.provider_models_index(PROVIDER))


arrange_accounts(main_on=True, plus_on=True)
on_account_one = server_list()
arrange_accounts(main_on=False, plus_on=True)
after_switch = server_list()
check('server list on account 1', on_account_one.get('models') == FREE_MODELS, on_account_one)
check(
    'account 1 switched off: the 10-minute cache does not repeat its 3 models',
    after_switch.get('models') == PLUS_MODELS and not after_switch.get('cached'),
    after_switch,
)
repeat = server_list()
check(
    '...and the Plus list is kept for the Plus account',
    repeat.get('models') == PLUS_MODELS and repeat.get('cached'),
    repeat,
)

# --- 10. the Models page picker asks again every time it opens
console_js = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')
alias_match = re.search(r'const (\w+) = window\.NaotaModelList;', console_js)
alias = alias_match.group(1)
picker_src = console_js[
    alias_match.start() : console_js.index('Background model: the composer-style')
]
check(
    'the Models page picker asks the server on every open (refresh), not only when nothing is cached',
    alias + '.refresh(pid)' in picker_src and 'ids == null && ' + alias not in picker_src,
)
check('...and says it is loading while it asks', 'loading ? loadingHtml' in picker_src)

print()
if failures:
    print(f'{len(failures)} FAIL: ' + ', '.join(failures))
    sys.exit(1)
print('All ChatGPT model list account tests passed.')
