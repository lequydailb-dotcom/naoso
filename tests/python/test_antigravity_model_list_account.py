"""The Antigravity model list comes from the account an `agy` run uses now, not always from account 1.

    python tests/run.py antigravity_model_list_account      (no network, no real `agy`)

Report: with several Antigravity accounts, account 1 was offered 4 models and the account placed
first (the one chat turns ran on) 20. The picker ran `agy models` under the server's own HOME
(account 1), so it showed the 4, and the 10-minute cache kept them whichever account was moved to
the top. /voice/options asked the same way.

This rebuilds that scene with a fake `agy`: `agy models` answers with one list per HOME."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path

_SCRATCH = Path(tempfile.mkdtemp(prefix='naota-agy-list-'))
os.environ['NAOTA_STATE_DIR'] = str(_SCRATCH / 'state')
_FAKE_HOME_DIR = _SCRATCH / 'home'
_FAKE_HOME_DIR.mkdir(parents=True, exist_ok=True)
os.environ['HOME'] = str(_FAKE_HOME_DIR)
os.environ['USERPROFILE'] = str(_FAKE_HOME_DIR)
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import antigravity_cli  # noqa: E402
import config as cfg_mod  # noqa: E402
import plan_accounts as accounts_mod  # noqa: E402

_failures = []


def record(label, passed, detail=''):
    print(
        ('ok   ' if passed else 'FAIL ')
        + label
        + (('  [' + str(detail) + ']') if detail and not passed else '')
    )
    if not passed:
        _failures.append(label)


AGY_ID = 'antigravity-cli'

# Extra Antigravity accounts exist only on Linux (file login); the account logic is the same everywhere.
accounts_mod.available = lambda provider: provider in accounts_mod.KIND

MAIN_MODELS = ['gemini-4-hydrogen-low', 'gemini-4-hydrogen-high']
SECOND_MODELS = ['gemini-4-neon-high', 'gemini-4-carbon', 'claude-opus-5-5', 'claude-sonnet-5-5']


# The scene: account 1 (the machine's login) plus one extra account, signed in.
cfg = cfg_mod.read_settings()
accounts_mod.add(cfg['model'], AGY_ID, 'acc_two', 'Two')
cfg_mod.write_settings(cfg)
SECOND_HOME = accounts_mod.home(AGY_ID, 'acc_two')
(SECOND_HOME / '.gemini' / 'antigravity-cli').mkdir(parents=True, exist_ok=True)
(SECOND_HOME / '.gemini' / 'antigravity-cli' / 'antigravity-oauth-token').write_text(
    'tok', encoding='utf-8'
)


# agy, faked: `--help` shows no --output-format (plain `agy models`), and each HOME has its own model list.
asked_homes = []


def fake_run(argv, **kw):
    if argv[1:] == ['--help']:
        return subprocess.CompletedProcess(argv, 0, 'Usage: agy [flags]\n  --model\n', '')
    run_env = kw.get('env')
    asked_homes.append(run_env)
    home = (run_env if run_env is not None else os.environ).get('HOME')
    ids = SECOND_MODELS if home == str(SECOND_HOME) else MAIN_MODELS
    return subprocess.CompletedProcess(
        argv,
        0,
        'Fetching available models...\n' + '\n'.join(i + '\t' + i.title() for i in ids) + '\n',
        '',
    )


antigravity_cli.find_antigravity_cli = lambda: 'agy-fake'
antigravity_cli.subprocess.run = fake_run


def configure_accounts(order=('main', 'acc_two'), main_on=True, two_on=True):
    settings = cfg_mod.read_settings()
    on = {'main': main_on, 'acc_two': two_on}
    accounts_mod.save(
        settings['model'],
        AGY_ID,
        [{'id': acct, 'label': '', 'enabled': on[acct]} for acct in order],
    )
    cfg_mod.write_settings(settings)
    return settings['model']


class _Engine:
    agy_home = None


# Part 1: list_models called with an account's variables must run agy under that HOME.
asked_homes.clear()
listed = antigravity_cli.list_models(
    {'HOME': str(SECOND_HOME), accounts_mod.AGY_FILE_STORAGE: 'true'}
)
record("list_models(env) asks agy under the account's HOME", listed == SECOND_MODELS, listed)
record(
    "...with the server's own variables kept and file storage on",
    asked_homes
    and asked_homes[-1].get('PATH') == os.environ.get('PATH')
    and asked_homes[-1].get(accounts_mod.AGY_FILE_STORAGE) == 'true',
)
asked_homes.clear()
record(
    "list_models() still runs with the server's own environment",
    antigravity_cli.list_models() == MAIN_MODELS and asked_homes == [None],
    asked_homes,
)

import main  # noqa: E402


# Part 2, the reported scene: the extra account is placed first and the picker must show its models.
main._PROV_MODELS_CACHE.clear()
model_cfg = configure_accounts(order=('acc_two', 'main'))
asked_homes.clear()
r1 = asyncio.run(main.provider_models_index(AGY_ID))
record(
    "extra account first: the picker shows its models, not account 1's",
    r1.get('models') == SECOND_MODELS,
    r1,
)
record(
    "...asked under that account's HOME with file storage",
    [(engine or {}).get('HOME') for engine in asked_homes] == [str(SECOND_HOME)]
    and asked_homes[0].get(accounts_mod.AGY_FILE_STORAGE) == 'true',
    asked_homes,
)
engine = _Engine()
accounts_mod.apply(engine, AGY_ID, model_cfg)
record(
    '...the same account a chat turn runs on', engine.agy_home == str(SECOND_HOME), engine.agy_home
)


# Part 3: switching accounts must miss the 10 minute cache.
configure_accounts(order=('main', 'acc_two'))
asked_homes.clear()
index_b = asyncio.run(main.provider_models_index(AGY_ID))
record(
    "account 1 moved first: the cache does not repeat the extra account's list",
    index_b.get('models') == MAIN_MODELS and not index_b.get('cached'),
    index_b,
)
record(
    "...and account 1 is asked exactly as before (the server's own environment)",
    asked_homes == [None],
    asked_homes,
)
index_c = asyncio.run(main.provider_models_index(AGY_ID))
record(
    "...account 1's list is kept for account 1",
    index_c.get('models') == MAIN_MODELS and index_c.get('cached'),
    index_c,
)
configure_accounts(order=('acc_two', 'main'))
index_d = asyncio.run(main.provider_models_index(AGY_ID))
record(
    'moving the extra account back first asks it again',
    index_d.get('models') == SECOND_MODELS and not index_d.get('cached'),
    index_d,
)


# Part 4: with the extra account switched off, the list goes back to account 1.
main._PROV_MODELS_CACHE.clear()
configure_accounts(order=('acc_two', 'main'), two_on=False)
asked_homes.clear()
r5 = asyncio.run(main.provider_models_index(AGY_ID))
record(
    "extra account switched off: account 1's list, asked as before",
    r5.get('models') == MAIN_MODELS and asked_homes == [None],
    (r5, asked_homes),
)


# Part 5: no extra account at all, so everything behaves exactly as before.
settings = cfg_mod.read_settings()
accounts_mod.save(settings['model'], AGY_ID, [{'id': 'main', 'label': '', 'enabled': True}])
cfg_mod.write_settings(settings)
main._PROV_MODELS_CACHE.clear()
asked_homes.clear()
r6 = asyncio.run(main.provider_models_index(AGY_ID))
record(
    "only account 1: its list, with the server's own environment",
    r6.get('models') == MAIN_MODELS and asked_homes == [None],
    (r6, asked_homes),
)


# Part 6: voice. The model lists and the voice agy follow the same account.
import voice_brain  # noqa: E402

settings = cfg_mod.read_settings()
accounts_mod.add(settings['model'], AGY_ID, 'acc_two', 'Two')
cfg_mod.write_settings(settings)
model_cfg = configure_accounts(order=('acc_two', 'main'))
listed = [model['id'] for model in main._voice_brain_models('antigravity', cfg_mod.read_settings())]
record("voice model list: the extra account's models", listed == SECOND_MODELS, listed)
from fastapi.testclient import TestClient  # noqa: E402

options = TestClient(main.app, base_url='http://127.0.0.1').get('/voice/options').json()
agy_item = next(
    (b for b in options.get('brain_providers') or [] if b.get('id') == 'antigravity'), {}
)
record(
    "/voice/options lists the extra account's models",
    [model['id'] for model in agy_item.get('models') or []] == SECOND_MODELS,
    agy_item,
)
voice_env = voice_brain._agy_account_env()
record(
    'the voice agy runs on that account too',
    (voice_env or {}).get('HOME') == str(SECOND_HOME)
    and voice_env.get(accounts_mod.AGY_FILE_STORAGE) == 'true',
    voice_env,
)
configure_accounts(order=('main', 'acc_two'))
record(
    "account 1 first: the voice agy keeps the server's own environment",
    voice_brain._agy_account_env() is None,
)
listed = [model['id'] for model in main._voice_brain_models('antigravity', cfg_mod.read_settings())]
record("...and the voice list is account 1's", listed == MAIN_MODELS, listed)

print()
if _failures:
    print(f'{len(_failures)} FAIL: ' + ', '.join(_failures))
    sys.exit(1)
print('All Antigravity model list account tests passed.')
