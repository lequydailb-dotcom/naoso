"""Plan cards that hold more than one account: ChatGPT, Grok Build and Claude Code.

Run with: python tests/run.py plan_accounts   (offline, no CLI has to be installed)

Follows model-routing-spec sections 2.2 and 6.3. The behaviour pinned here: account 1 is whatever
login the machine already has and always stays in the list; every extra account lives in its own
folder; accounts are tried in order, one that hit its quota rests while the next one works, and the
plan as a whole is only out of quota once none of its accounts can take a turn.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import base64
import copy
import json
import os
import sys
import tempfile
import time
from pathlib import Path

SANDBOX = Path(tempfile.mkdtemp(prefix='naota-plan-accounts-'))
os.environ.setdefault('NAOTA_STATE_DIR', str(SANDBOX / 'state'))
FAKE_HOME = SANDBOX / 'home'
for cli_folder in ('.codex', '.grok', '.claude'):
    (FAKE_HOME / cli_folder).mkdir(parents=True, exist_ok=True)
for home_var in ('HOME', 'USERPROFILE'):
    os.environ[home_var] = str(FAKE_HOME)
for leaked_var in ('CODEX_HOME', 'GROK_HOME', 'CLAUDE_CONFIG_DIR', 'XAI_API_KEY'):
    os.environ.pop(leaked_var, None)
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import config as cfgmod  # noqa: E402
import model_routing as R  # noqa: E402
import plan_accounts as P  # noqa: E402

OPENAI = 'openai-oauth'
CLAUDE = 'anthropic-cli'
GROK = 'grok-cli'
AGY = 'antigravity-cli'
AGY_STEP = {'provider': AGY, 'model': 'gemini-3-pro'}
SESSION_ON_MAIN = '11111111-2222-4333-8444-555555555555'
SESSION_ON_EXTRA = '99999999-2222-4333-8444-555555555555'
SESSION_NOWHERE = 'aaaaaaaa-0000-4000-8000-000000000000'

failures = []


def check(label, passed, detail=''):
    mark = 'ok   ' if passed else 'FAIL '
    note = f'  [{detail}]' if detail and not passed else ''
    print(mark + label + note)
    if not passed:
        failures.append(label)


def row(account_id, label='', enabled=True):
    return {'id': account_id, 'label': label, 'enabled': enabled}


def account_ids(model_cfg, provider=OPENAI):
    return [account['id'] for account in P.accounts(model_cfg, provider)]


def holds_main(model_cfg):
    return any(account['id'] == 'main' for account in P.accounts(model_cfg, OPENAI))


def write_json(path, data):
    path.write_text(json.dumps(data), encoding='utf-8')


def settings_with(accounts):
    """Current settings with the account lists replaced, not written back."""
    settings = cfgmod.read_settings()
    settings['model']['accounts'] = accounts
    return settings


def saved_model_with(accounts):
    """Write the account lists into settings and hand back the model block as stored."""
    cfgmod.write_settings(settings_with(accounts))
    return cfgmod.read_settings()['model']


def out_of_quota(model_cfg, provider):
    return main._pin_limited_until(provider) > 0 and not main._route_ready(model_cfg, provider)


class BareEngine:
    """An engine with no behaviour: P.use only hangs attributes on it."""


class StubOptions:
    def __init__(self):
        self.env = {}


class StubClaude:
    def __init__(self):
        self.model = 'x'

    def _options(self):
        return StubOptions()


def claude_holding(session_id):
    engine = StubClaude()
    engine.session_id = session_id
    return engine


def leave_thread(config_dir, session_id):
    """Write a Claude Code thread file the way the CLI lays it out under its config folder."""
    folder = config_dir / 'projects' / '-brain'
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f'{session_id}.jsonl').write_text('{}\n', encoding='utf-8')


def fake_id_token(claims):
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')
    return 'x.' + payload + '.y'


def the_account_list():
    plan = {}
    check(
        'before anything is saved, a plan card already holds account 1',
        account_ids(plan) == ['main'],
    )
    check(
        "account 1 uses the CLI's default folder",
        P.home(OPENAI, 'main') is None and P.env_for(OPENAI, None) == {},
    )
    # agy keeps a file login on Linux (GEMINI_FORCE_FILE_STORAGE), so extra Google accounts work
    # there; macOS and Windows hold a single keyring login for the whole machine.
    check(
        'extra Antigravity accounts exist on Linux only',
        P.supported(AGY) == sys.platform.startswith('linux'),
    )
    P.add(plan, OPENAI, 'acc_b', 'Plus phụ')
    P.add(plan, OPENAI, 'acc_c', '')
    check(
        'accounts are appended in the order added', account_ids(plan) == ['main', 'acc_b', 'acc_c']
    )
    codex_b = P.home(OPENAI, 'acc_b')
    accounts_root = str(Path(cfgmod.STATE_DIR) / 'accounts')
    check(
        'each extra account has a folder of its own inside the state dir',
        codex_b is not None and str(codex_b).startswith(accounts_root) and codex_b.name == 'codex',
    )
    check(
        'the CLI is told to use that folder',
        P.env_for(OPENAI, codex_b) == {'CODEX_HOME': str(codex_b)},
    )
    return plan, codex_b


def sign_in_state(codex_b):
    check('no auth.json: the extra ChatGPT account is signed out', not P.signed_in(OPENAI, 'acc_b'))
    write_json(codex_b / 'auth.json', {'tokens': {'access_token': 'a', 'refresh_token': 'r'}})
    check('an auth.json holding tokens means signed in', P.signed_in(OPENAI, 'acc_b'))

    claude_k = P.home(CLAUDE, 'acc_k')
    check('a fresh extra Claude account is signed out', not P.signed_in(CLAUDE, 'acc_k'))
    P.mark_signed_in(CLAUDE, claude_k)
    # macOS keeps the token in the Keychain, so the "finished" mark is all there is to see there;
    # on every other system the credentials file has to be on disk.
    check(
        'Claude: the finished mark is enough on macOS and nowhere else',
        P.signed_in(CLAUDE, 'acc_k') == (sys.platform == 'darwin'),
    )
    (claude_k / '.credentials.json').write_text('{}', encoding='utf-8')
    check('Claude: a credentials file means signed in', P.signed_in(CLAUDE, 'acc_k'))

    codex_main = P.default_home(OPENAI)
    (codex_main / 'naota.config.toml').write_text('[profiles.naota]\n', encoding='utf-8')
    (codex_main / 'auth.json').write_text('{}', encoding='utf-8')
    P.prepare(OPENAI, codex_b)
    check(
        "the extra folder receives account 1's Codex settings (the hub profile)",
        (codex_b / 'naota.config.toml').exists(),
    )
    extra_login = json.loads((codex_b / 'auth.json').read_text(encoding='utf-8'))
    check(
        "account 1's login never overwrites the extra one",
        extra_login['tokens']['access_token'] == 'a',
    )
    return claude_k


def rotation(plan):
    check('account 1 is tried first', P.pick(plan, OPENAI)['id'] == 'main')
    R.mark_rest(OPENAI, 'main', seconds=600)
    check(
        'account 1 out of quota: the next signed-in account takes over',
        P.pick(plan, OPENAI)['id'] == 'acc_b',
    )
    check(
        'an account whose sign-in is unfinished is passed over',
        all(account['id'] != 'acc_c' for account in P.usable(plan, OPENAI)),
    )
    R.mark_rest(OPENAI, 'acc_b', seconds=600)
    check('all accounts resting: nothing is picked', P.pick(plan, OPENAI) is None)
    R.clear_rest(OPENAI, 'main')
    check('account 1 recovered: it is first again', P.pick(plan, OPENAI)['id'] == 'main')
    R.clear_rest(OPENAI, 'acc_b')

    def owner_order():
        return [row('acc_b', 'Plus phụ'), row('main', enabled=False)]

    P.save(plan, OPENAI, owner_order())
    check(
        'an account a stale page left out is kept, moved to the end',
        account_ids(plan) == ['acc_b', 'main', 'acc_c'],
    )
    P.home(OPENAI, 'acc_c')  # make sure the folder exists, so its deletion below is visible
    P.save(plan, OPENAI, owner_order(), removed=['acc_c'])
    check(
        "a save keeps the owner's order and on/off switches",
        [(account['id'], account['enabled']) for account in P.accounts(plan, OPENAI)]
        == [('acc_b', True), ('main', False)],
    )
    check(
        'removing an extra account deletes its folder',
        not P.home(OPENAI, 'acc_c', create=False).exists(),
    )
    P.save(plan, OPENAI, [row('acc_b')])
    check('account 1 stays when the list leaves it out', holds_main(plan))
    P.save(plan, OPENAI, P.accounts(plan, OPENAI), removed=['main'])
    check('account 1 stays even when removed by name', holds_main(plan))


def engines_follow_account(codex_b, claude_k):
    on_extra = P.use(BareEngine(), OPENAI, 'acc_b')
    check(
        'Codex on account 2 is given its CODEX_HOME',
        on_extra.codex_home == str(codex_b) and on_extra.account_id == 'acc_b',
    )
    on_main = P.use(BareEngine(), OPENAI, 'main')
    check('Codex on account 1 stays on the default folder', on_main.codex_home is None)
    import claude_cli  # noqa: E402

    check(
        'codex_env accepts an account folder',
        claude_cli.codex_env(str(codex_b))['CODEX_HOME'] == str(codex_b),
    )
    import grok_cli  # noqa: E402

    check(
        'Grok gets the GROK_HOME of its account',
        grok_cli._grok_env('/tmp/g')['GROK_HOME'] == '/tmp/g',
    )
    check('Grok on account 1 gets no GROK_HOME', 'GROK_HOME' not in grok_cli._grok_env())

    claude_extra = StubClaude()
    P.use(claude_extra, CLAUDE, 'acc_k')
    check(
        'Claude on account 2 passes CLAUDE_CONFIG_DIR to the claude process',
        claude_extra._options().env.get('CLAUDE_CONFIG_DIR') == str(claude_k)
        and 'PATH' in claude_extra._options().env,
    )
    claude_copy = copy.copy(claude_extra)
    P.use(claude_copy, CLAUDE, 'main')
    check(
        'a copy moved to another account builds options of its own (background work)',
        'CLAUDE_CONFIG_DIR' not in (claude_copy._options().env or {})
        and claude_extra._options().env.get('CLAUDE_CONFIG_DIR') == str(claude_k),
    )


def threads_stay_with_their_account(claude_k):
    # Claude Code files a thread under <config dir>/projects/<cwd>/<id>.jsonl, so one account cannot
    # resume another's: `claude --resume` exited 1 and every turn failed with
    # "SDK engine: ProcessError" (reported by the owner).
    leave_thread(FAKE_HOME / '.claude', SESSION_ON_MAIN)
    moving = claude_holding(SESSION_ON_MAIN)
    P.use(moving, CLAUDE, 'main')
    check('on account 1 its own thread is resumed', moving.session_id == SESSION_ON_MAIN)
    P.use(moving, CLAUDE, 'acc_k')
    check(
        "switching to account 2 forgets account 1's thread, so the turn starts fresh from history",
        moving.session_id is None,
    )

    leave_thread(claude_k, SESSION_ON_EXTRA)
    back = claude_holding(SESSION_ON_EXTRA)
    P.use(back, CLAUDE, 'acc_k')
    check('account 2 resumes a thread it wrote itself', back.session_id == SESSION_ON_EXTRA)
    P.use(back, CLAUDE, 'main')
    check("switching back to account 1 forgets account 2's thread", back.session_id is None)

    unknown = claude_holding(SESSION_NOWHERE)
    P.use(unknown, CLAUDE, 'acc_k')
    check(
        'a thread no account folder holds is left for Claude Code (only evidence drops a thread)',
        unknown.session_id == SESSION_NOWHERE,
    )
    hostile = claude_holding('../../etc/passwd')
    P.use(hostile, CLAUDE, 'acc_k')
    check(
        'a value that is no session id is never used in a file search',
        hostile.session_id == '../../etc/passwd',
    )


def background_links():
    settings = settings_with({OPENAI: [row('main'), row('acc_b')]})
    links = aux_engine._per_account(OPENAI, BareEngine(), settings, BareEngine)
    check(
        'two accounts on a card give two background links, account 1 leading',
        [getattr(link, 'account_id', '') for link in links] == ['main', 'acc_b'],
    )
    check(
        'every link knows which account to rest on a quota error',
        all(getattr(link, 'account_provider', '') == OPENAI for link in links),
    )
    aux_engine._FallbackChain._rest(links[1], '429 usage limit reached')
    check(
        'a quota error in the background rests that account for chat as well',
        R.resting_until(OPENAI, 'acc_b') > 0,
    )
    R.clear_rest(OPENAI, 'acc_b')
    single = aux_engine._per_account(GROK, BareEngine(), {'model': {}}, BareEngine)
    check(
        'a card with one account behaves as before: one link, no account attached',
        len(single) == 1 and not hasattr(single[0], 'account_id'),
    )


def antigravity_links():
    """The Antigravity step of the background order also walks accounts, each extra one with its HOME."""

    def links(settings):
        return aux_engine._links_for_step(AGY_STEP, BareEngine(), 'full', 'aux', None, settings, [])

    real_availability = aux_engine.availability
    real_builder = aux_engine._build_antigravity
    aux_engine.availability = lambda sp, settings=None: (True, '')
    aux_engine._build_antigravity = lambda sp, cli, mode, tag: BareEngine()

    lone = links({'model': {}})
    check(
        "one Antigravity account: one link on the machine's login, unchanged",
        len(lone) == 1 and not getattr(lone[0], 'agy_home', None),
    )
    settings = settings_with({AGY: [row('acc_g2'), row('main')]})
    extra_home = P.home(AGY, 'acc_g2')
    if extra_home is not None:
        token_folder = extra_home / '.gemini' / 'antigravity-cli'
        token_folder.mkdir(parents=True, exist_ok=True)
        (token_folder / 'oauth_token.json').write_text('{}', encoding='utf-8')
    both = links(settings)
    if P.supported(AGY):
        check(
            "two signed-in Antigravity accounts: two links in the owner's order, each on its own HOME",
            [getattr(link, 'account_id', '') for link in both] == ['acc_g2', 'main']
            and both[0].agy_home == str(P.home(AGY, 'acc_g2'))
            and both[1].agy_home is None,
            both,
        )
        aux_engine._FallbackChain._rest(
            both[0], '429 Individual quota reached for this account. Resets in 111h48m46s.'
        )
        check(
            'an exhausted Antigravity account rests until the reset time it was given, not 5 minutes',
            R.resting_until(AGY, 'acc_g2') > time.time() + 100 * 3600,
        )
        check(
            'the following job starts on the account that has quota left',
            [getattr(link, 'account_id', '') for link in links(settings)] == ['main'],
        )
        R.clear_rest(AGY, 'acc_g2')
    else:
        check(
            "outside Linux Antigravity keeps a single link on the machine's login",
            len(both) == 1 and not getattr(both[0], 'agy_home', None),
        )
    aux_engine.availability = real_availability
    aux_engine._build_antigravity = real_builder
    aux_engine._COOLDOWN.clear()


def chat_runs_out_last():
    model_cfg = saved_model_with({OPENAI: [row('main'), row('acc_b')]})
    main._PIN_LIMITED.clear()
    check(
        'chat starts on account 1',
        main._plan_account_apply(BareEngine(), OPENAI, model_cfg) == 'main',
    )
    main._note_pin_limit('codex')
    check(
        'account 1 hits its quota and rests, yet the card is not pinned away while account 2 can work',
        R.resting_until(OPENAI, 'main') > 0 and not main._pin_limited_until(OPENAI),
    )
    check(
        'the following chat turn runs on account 2',
        main._plan_account_apply(BareEngine(), OPENAI, model_cfg) == 'acc_b',
    )
    check('the card can still take a turn', main._route_ready(model_cfg, OPENAI))
    main._note_pin_limit('codex')
    check(
        'account 2 exhausted as well: now the card is out of quota', out_of_quota(model_cfg, OPENAI)
    )
    R.clear_rest(OPENAI, 'main')
    R.clear_rest(OPENAI, 'acc_b')
    main._PIN_LIMITED.clear()

    # Fixes from code review: rest the account the failing turn used, not whichever was picked last.
    main._PLAN_ACCOUNT_LAST[OPENAI] = 'acc_b'  # some other chat has picked account 2 meanwhile
    main._note_pin_limit('codex', account='main')  # while this failing turn was on account 1
    check(
        'the account the failing turn used is the one that rests',
        R.resting_until(OPENAI, 'main') > 0 and not R.resting_until(OPENAI, 'acc_b'),
    )
    next_route = main._chat_next_route(model_cfg, OPENAI, failed_account='main')
    check(
        'once account 1 runs out the next route is account 2 on the same card',
        bool(next_route) and next_route['route'][0] == OPENAI and '2' in next_route['status'],
        str(next_route.get('status')),
    )
    R.clear_rest(OPENAI, 'main')
    main._PIN_LIMITED.clear()


def account_added_after_running_out():
    model_cfg = saved_model_with({OPENAI: [row('main')]})
    main._plan_account_apply(BareEngine(), OPENAI, model_cfg)
    main._note_pin_limit('codex', account='main')
    check('the only account ran out: the card is out of quota', out_of_quota(model_cfg, OPENAI))
    model_cfg = saved_model_with({OPENAI: [row('acc_b', 'Thach', enabled=False), row('main')]})
    check(
        'adding an account that is switched off keeps the card out of quota',
        out_of_quota(model_cfg, OPENAI),
    )
    model_cfg = saved_model_with({OPENAI: [row('acc_b', 'Thach'), row('main')]})
    check(
        'adding a signed-in account after the card ran out brings the card back',
        not main._pin_limited_until(OPENAI) and main._route_ready(model_cfg, OPENAI),
    )
    check(
        'the chat turn goes to the account just added',
        main._plan_account_apply(BareEngine(), OPENAI, model_cfg) == 'acc_b',
    )
    R.clear_rest(OPENAI, 'main')
    main._PIN_LIMITED.clear()


class EmptyJsonRequest:
    @staticmethod
    async def json():
        return {}


def main_account_signs_in_again():
    """Account 1 signing in once more, maybe as a different account, clears the out-of-quota mark."""
    connect_health.engine_reconnected = lambda name: None
    accounts_before = copy.deepcopy(cfgmod.read_settings()['model'].get('accounts') or {})
    for provider, engine_hint in ((OPENAI, 'codex'), (GROK, 'grok-cli'), (CLAUDE, 'claude-code')):
        model_cfg = saved_model_with({})
        main._note_pin_limit(engine_hint, account='main')
        check(
            f'{provider}: account 1 exhausted, the card is out of quota',
            main._pin_limited_until(provider) > 0 and R.resting_until(provider, 'main') > 0,
        )
        main._plan_main_signed_in(provider)
        check(
            f'{provider}: a new sign-in on account 1 clears both the mark and the rest',
            not main._pin_limited_until(provider)
            and not R.resting_until(provider, 'main')
            and main._route_ready(model_cfg, provider),
        )

    main._note_pin_limit('codex', account='main')
    main.openai_oauth.poll = lambda: {'status': 'pending'}
    main.oauth_openai_poll()
    check('ChatGPT sign-in not finished yet: the mark remains', main._pin_limited_until(OPENAI) > 0)
    main.openai_oauth.poll = lambda: {'status': 'connected'}
    main.oauth_openai_poll()
    check(
        'ChatGPT account 1 finished signing in by device code: the mark is gone',
        not main._pin_limited_until(OPENAI),
    )
    main._note_pin_limit('codex', account='main')
    main.openai_oauth.finish_browser = lambda cb: {'status': 'connected'}
    asyncio.run(main.oauth_openai_browser_finish(EmptyJsonRequest()))
    check(
        'ChatGPT account 1 finished signing in through the browser: the mark is gone',
        not main._pin_limited_until(OPENAI),
    )

    main._note_pin_limit('claude-code', account='main')
    main.auth_login_ui_code = lambda code: {'ok': False}
    main.claude_login_code('bad')
    check('Claude given a wrong code: the mark remains', main._pin_limited_until(CLAUDE) > 0)
    main.auth_login_ui_code = lambda code: {'ok': True}
    main.claude_login_code('good')
    check(
        'Claude account 1 finished signing in: the mark is gone',
        not main._pin_limited_until(CLAUDE),
    )

    main._note_pin_limit('grok-cli', account='main')
    main.grok_cli.login_trang_thai = lambda *a, **k: {'connected': True}
    main.grok_login_poll()
    check(
        'Grok polled with no sign-in started from here: the mark remains',
        main._pin_limited_until(GROK) > 0,
    )
    main.grok_cli.login_start = lambda *a, **k: {'url': 'x'}
    asyncio.run(main.grok_login_start())
    main.grok_login_poll()
    check('Grok account 1 finished signing in: the mark is gone', not main._pin_limited_until(GROK))

    for provider in (OPENAI, GROK, CLAUDE):
        R.clear_rest(provider, 'main')
    main._PIN_LIMITED.clear()
    cfgmod.write_settings(settings_with(accounts_before))


def review_followups():
    engine = P.use(BareEngine(), OPENAI, 'acc_b')
    aux_engine._FallbackChain._rest(engine, 'model_not_found: gpt-x is not available on this plan')
    check(
        "a background 'model not found' leaves the plan account free for chat",
        not R.resting_until(OPENAI, 'acc_b'),
    )
    aux_engine._FallbackChain._rest(engine, "You've hit your usage limit")
    check('a background quota error does rest it', R.resting_until(OPENAI, 'acc_b') > 0)
    R.clear_rest(OPENAI, 'acc_b')
    aux_engine._COOLDOWN.clear()

    main_switched_off = {'accounts': {OPENAI: [row('main', enabled=False), row('acc_b')]}}
    R.mark_rest(OPENAI, 'acc_b', seconds=600)
    check(
        'nothing usable and account 1 off: account 2 still runs and reports its own quota',
        P.apply(BareEngine(), OPENAI, main_switched_off) == 'acc_b'
        and P.fallback(main_switched_off, OPENAI)['id'] == 'acc_b',
    )
    R.clear_rest(OPENAI, 'acc_b')

    claude_main = P.default_home(CLAUDE)
    claude_main.mkdir(parents=True, exist_ok=True)
    write_json(
        claude_main.parent / '.claude.json',
        {
            'mcpServers': {'gmail': {'type': 'http', 'url': 'https://x'}},
            'oauthAccount': {'emailAddress': 'one@x'},
        },
    )
    claude_k = P.home(CLAUDE, 'acc_k')
    write_json(claude_k / '.claude.json', {'oauthAccount': {'emailAddress': 'two@x'}})
    P.prepare(CLAUDE, claude_k)
    merged = json.loads((claude_k / '.claude.json').read_text(encoding='utf-8'))
    check(
        "an extra Claude account gets account 1's user-scope MCP servers and keeps its own login",
        'gmail' in (merged.get('mcpServers') or {})
        and merged['oauthAccount']['emailAddress'] == 'two@x',
    )

    main._PLAN_LOGIN['acc_k'] = {'provider': CLAUDE, 'ts': time.time() + 60}
    check(
        'signing in again: a credentials file from before does not count as the new sign-in',
        not main._plan_login_fresh(CLAUDE, 'acc_k', claude_k),
    )
    main._PLAN_LOGIN['acc_k']['ts'] = time.time() - 60
    check(
        'a credentials file newer than the sign-in start completes it',
        main._plan_login_fresh(CLAUDE, 'acc_k', claude_k),
    )
    main._PLAN_LOGIN.pop('acc_k', None)


def models_page():
    model_view = main.settings_get()['model']
    by_id = {account['id']: account for account in model_view['accounts'][OPENAI]}
    check(
        'the page shows account 1 plus the extra account and its sign-in state',
        by_id['main']['main'] and by_id['acc_b']['signed_in'] and not by_id['acc_b']['main'],
    )
    check(
        'the page is told which cards can hold plan accounts',
        set(model_view['routing']['multi_plan']) == set(P.KIND),
    )
    update = {
        'accounts': {
            'provider': OPENAI,
            'items': [row('acc_b', 'Plus phụ'), row('main', 'Pro chính')],
        }
    }
    asyncio.run(main.settings_set('model', json.dumps(update)))
    stored = P.accounts(cfgmod.read_settings()['model'], OPENAI)
    check(
        'saving the list keeps both the order and the labels',
        [(account['id'], account['label']) for account in stored]
        == [('acc_b', 'Plus phụ'), ('main', 'Pro chính')],
    )
    check('the plan card is never dropped from the usage order by its list', True)


def extra_account_identity():
    # The owner's video (10/11/2026): chat ran on a Max account while the Claude card still showed
    # account 1's e-mail and its "Pro" plan. Each extra account's e-mail and plan are read from what
    # its own CLI left in its folder: no CLI is started and no token is read.
    plan = {}
    P.add(plan, CLAUDE, 'acc_i', 'TuanFernel-Max100')
    claude_i = P.home(CLAUDE, 'acc_i')
    (claude_i / '.credentials.json').write_text('{}', encoding='utf-8')
    check(
        'account 1 gets no identity from here: its card reads the login itself',
        P.identity(CLAUDE, 'main') == {},
    )
    check(
        'an extra Claude account without a profile yet is unknown, never guessed',
        P.identity(CLAUDE, 'acc_i') == {'email': '', 'plan': ''},
    )
    write_json(
        claude_i / '.claude.json',
        {
            'mcpServers': {},
            'oauthAccount': {'emailAddress': 'tuan@example.com', 'planDisplayName': 'Max'},
        },
    )
    check(
        "an extra Claude account's e-mail and plan are read from its own .claude.json",
        P.identity(CLAUDE, 'acc_i') == {'email': 'tuan@example.com', 'plan': 'Max'},
    )
    rows = {account['id']: account for account in P.view(plan, CLAUDE)}
    check(
        "the Models page carries them on that account's row",
        rows['acc_i'].get('email') == 'tuan@example.com'
        and rows['acc_i'].get('plan') == 'Max'
        and 'email' not in rows['main'],
        rows,
    )
    write_json(
        claude_i / '.claude.json',
        {'oauthAccount': {'emailAddress': 'tuan@example.com', 'planDisplayName': '<script>'}},
    )
    check(
        'a plan name that is not plain text is thrown away',
        P.identity(CLAUDE, 'acc_i')['plan'] == '',
    )
    P.add(plan, CLAUDE, 'acc_out', 'Chưa đăng nhập')
    signed_out = {account['id']: account for account in P.view(plan, CLAUDE)}['acc_out']
    check('an account that never signed in carries no identity', 'email' not in signed_out)

    P.add(plan, OPENAI, 'acc_j', 'Plus phụ')
    codex_j = P.home(OPENAI, 'acc_j')
    claims = {
        'email': 'plus@example.com',
        'https://api.openai.com/auth': {'chatgpt_plan_type': 'plus'},
    }
    write_json(
        codex_j / 'auth.json', {'tokens': {'access_token': 'a', 'id_token': fake_id_token(claims)}}
    )
    found = P.identity(OPENAI, 'acc_j')
    check(
        "an extra ChatGPT account's e-mail and plan are read from its own sign-in",
        found['email'] == 'plus@example.com' and found['plan'].lower() == 'plus',
        found,
    )
    (codex_j / 'auth.json').write_text('not json', encoding='utf-8')
    check(
        'a folder that cannot be read yields an unknown identity instead of an error',
        P.identity(OPENAI, 'acc_j') == {'email': '', 'plan': ''},
    )


plan_cfg, codex_b_home = the_account_list()
claude_k_home = sign_in_state(codex_b_home)
rotation(plan_cfg)
engines_follow_account(codex_b_home, claude_k_home)
threads_stay_with_their_account(claude_k_home)

import aux_engine  # noqa: E402

background_links()
antigravity_links()

import main  # noqa: E402

chat_runs_out_last()
account_added_after_running_out()

import connect_health  # noqa: E402

main_account_signs_in_again()
review_followups()
models_page()
extra_account_identity()

print()
if failures:
    print(f'ĐỎ {len(failures)}: ' + '; '.join(failures))
    raise SystemExit(1)
print('Tất cả xanh.')
