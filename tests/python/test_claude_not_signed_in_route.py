"""A Claude Code that is installed but never signed in must not sit in front of a card that can run.

    python tests/run.py claude_not_signed_in_route     (no network, no real CLI)

What was seen that day: only OpenRouter was connected, on a machine that shipped with `claude`
installed but never signed in. The status bar read "No AI model connected", the composer read
"Using OpenRouter because Claude Code lost its sign-in", and a channel could reply with Claude
Code's own "Not logged in · Please run /login". The server counted Claude Code as connected (it has
no key to inspect) and kept it as MAIN, the app default, while the Models page asked the CLI and
showed OpenRouter as MAIN.

Covered here:
  1. what the CLI itself last said (`claude_cli.last_signed_in`): nothing, fresh, stale, unknown;
  2. routing skips Claude Code once the CLI says it is not signed in, while an API key or a
     long-lived token saved in Naota keeps it in play;
  3. the status bar lamp follows the card a turn actually runs on (`connect_health.chat_route`);
  4. the saved MAIN steps aside for the first card that can run, keeps that memory through saves of
     MAIN's model, hands the top back once Claude Code signs in, and forgets it when the owner puts
     another card on top;
  5. the composer chip says "not signed in", never "lost its sign-in", for a Claude Code that never
     was signed in;
  6. a channel turn that fell through to Claude Code never posts its "Not logged in" line as an
     answer.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-claude-not-signed-in-'))

import claude_cli  # noqa: E402
import config as cfgmod  # noqa: E402
import connect_health  # noqa: E402
import main  # noqa: E402
import model_routing  # noqa: E402

_fails = []
CLAUDE = 'anthropic-cli'
NOT_LOGGED_IN = 'Not logged in · Please run /login'
FAKE_CLAUDE_PATH = '/opt/fake/claude'
PINNED_TO_CLAUDE = {'pinned_provider': CLAUDE, 'pinned_model': 'opus'}

# Model settings a fresh start would not have; cleared before every scenario.
ROUTING_FIELDS = (
    'order',
    'main',
    'profiles',
    'main_stood_aside',
    'main_stood_aside_order',
    'routing_version',
    'claude_auth',
    'anthropic_api_key',
    'claude_oauth_token',
    'openrouter_key',
    'groq_api_key',
)
KEY_FIELD = {'openrouter': 'openrouter_key', 'groq': 'groq_api_key'}


def check(label, passed, extra=''):
    detail = f'  [{extra}]' if not passed and extra else ''
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        _fails.append(label)


def cli_says(connected, age=0.0, unknown=False):
    """Leave in the auth cache what `claude auth status` last reported for account 1.

    connected=None (and not unknown) means the CLI has not been asked at all."""
    if connected is None and not unknown:
        claude_cli.auth_quen_cache()
        return
    answer = {'connected': False, 'unknown': True} if unknown else {'connected': bool(connected)}
    claude_cli._AUTH_CACHE.update(ts=time.time() - age, val=answer)


def first_start(keys=('openrouter',)):
    """A first start, after which the owner pastes keys on the Models page (what POST /settings
    does for a key)."""
    settings = cfgmod.read_settings()
    model = settings.setdefault('model', {})
    for field in ROUTING_FIELDS:
        model.pop(field, None)
    model['main'] = {'provider': CLAUDE, 'model': ''}
    cfgmod.write_settings(settings)
    settings = cfgmod.read_settings()
    main._routing_migrate(settings)
    model = settings['model']
    for card in keys:
        field = KEY_FIELD[card]
        model[field] = 'sk-test-' + card
        main._routing_key_saved(model, field)
    cfgmod.write_settings(settings)
    main._SIGNED_OUT.clear()
    return cfgmod.read_settings()['model']


def model_settings():
    return cfgmod.read_settings().get('model') or {}


def update_model_settings(**fields):
    settings = cfgmod.read_settings()
    settings['model'].update(fields)
    cfgmod.write_settings(settings)


def post_model(payload):
    return asyncio.run(main.settings_set(section='model', data=json.dumps(payload)))


def top_card():
    return model_routing.main_provider(model_settings())


def card_order():
    return model_settings().get('order')


def claude_is_installed(mp):
    mp.setattr(main, 'find_claude_cli', lambda: FAKE_CLAUDE_PATH)


def check_cli_word(mp):
    cases = [
        ('word: nobody asked the CLI yet -> unknown', dict(connected=None), None),
        ('word: the CLI said not signed in -> False', dict(connected=False), False),
        ('word: the CLI said signed in -> True', dict(connected=True), True),
        (
            'word: an old answer is no answer',
            dict(connected=False, age=claude_cli.SIGNIN_WORD_MAX_AGE + 5),
            None,
        ),
        (
            'word: a CLI that could not be asked is no answer',
            dict(connected=None, unknown=True),
            None,
        ),
    ]
    for label, said, expected in cases:
        cli_says(**said)
        check(label, claude_cli.last_signed_in() is expected)
    cli_says(None)


def check_routing(mp):
    claude_is_installed(mp)
    model = first_start()
    check(
        'setup: Claude Code is MAIN by default, OpenRouter after it',
        model.get('order') == [CLAUDE, 'openrouter'],
        str(model.get('order')),
    )
    cli_says(None)
    check(
        'route: with no word from the CLI Claude Code is tried, as before',
        main._chat_provider(model)[0] == CLAUDE,
    )
    cli_says(False)
    check(
        'route: the CLI says not signed in -> the turn starts on OpenRouter',
        main._chat_provider(model)[0] == 'openrouter',
        str(main._chat_provider(model)),
    )
    check(
        'route: an assistant pinned to Claude Code runs on the main route instead',
        main._chat_provider_for_session(model, PINNED_TO_CLAUDE)[0] == 'openrouter',
    )
    cli_says(True)
    check('route: signed in -> Claude Code again', main._chat_provider(model)[0] == CLAUDE)

    mp.setattr(main, 'find_claude_cli', lambda: None)
    cli_says(None)
    check(
        'route: a machine without `claude` routes as before (the turn reports it)',
        main._chat_provider(model)[0] == CLAUDE,
        str(main._chat_provider(model)),
    )
    claude_is_installed(mp)

    # Claude Code running on a credential saved in Naota does not depend on the CLI's login.
    cli_says(False)
    update_model_settings(claude_auth='api_key', anthropic_api_key='sk-ant-api03-test')
    check(
        'route: Claude Code on an API key is kept, whatever the login says',
        main._chat_provider(model_settings())[0] == CLAUDE,
    )
    update_model_settings(
        claude_auth='token', claude_oauth_token='sk-ant-oat01-test', anthropic_api_key=''
    )
    check(
        'route: Claude Code on a long-lived token is kept too',
        main._chat_provider(model_settings())[0] == CLAUDE,
    )
    update_model_settings(claude_auth='subscription', claude_oauth_token='')

    # Nothing else can run: Claude Code stays, so the turn reports its own error as before.
    only_claude = first_start(keys=())
    cli_says(False)
    check(
        'route: Claude Code alone stays where it is', main._chat_provider(only_claude)[0] == CLAUDE
    )
    cli_says(None)


def check_status_bar(mp):
    claude_is_installed(mp)
    mp.setattr(connect_health, 'chat_route', lambda: main._chat_provider(model_settings())[0])
    first_start()
    cli_says(False)
    check(
        'bar: no Claude light while every turn runs on OpenRouter',
        'claude' not in connect_health.engines_in_use(),
        str(connect_health.engines_in_use()),
    )
    connect_health._engines['claude'] = {
        'ok': False,
        'message': 'Chưa đăng nhập Claude Code.',
        'source': 'probe',
        'ts': time.time(),
        'notified': False,
    }
    check(
        'bar: an old red light for Claude Code is not shown',
        'claude' not in connect_health.engines_snapshot(),
        str(connect_health.engines_snapshot()),
    )
    connect_health._engines.pop('claude', None)
    cli_says(True)
    check(
        'bar: Claude Code taking the turns again is watched again',
        'claude' in connect_health.engines_in_use(),
    )
    cli_says(None)


def check_stand_aside(mp):
    claude_is_installed(mp)
    cli_asked = []

    def cli_reports_signed_out(bo_qua_cache=False):
        cli_asked.append(bo_qua_cache)
        cli_says(False)
        return {'connected': False}

    def cli_reports_signed_in(bo_qua_cache=False):
        cli_asked.append(bo_qua_cache)
        cli_says(True)
        return {'connected': True}

    mp.setattr(claude_cli, 'auth_status', cli_reports_signed_out)
    login_file = {'ok': True}
    mp.setattr(connect_health, 'probe_claude_credentials', lambda path=None: (login_file['ok'], ''))
    first_start()
    cli_says(None)
    check(
        'ask: a machine with a login file is not asked every round',
        not main._routing_main_fix(ask_claude=True) and not cli_asked,
        str(cli_asked),
    )
    login_file['ok'] = False
    check(
        'aside: the health round asks the CLI when the login file is missing',
        main._routing_main_fix(ask_claude=True) and cli_asked == [True],
        str(cli_asked),
    )
    model = model_settings()
    check(
        'aside: OpenRouter is MAIN, as the Models page shows',
        model_routing.main_provider(model) == 'openrouter'
        and model.get('order') == ['openrouter', CLAUDE],
        str(model.get('order')),
    )
    check(
        'aside: the settings remember Claude Code stood aside',
        model.get('main_stood_aside') == CLAUDE,
    )
    cli_asked.clear()
    check(
        'aside: a fresh word is not asked again',
        not main._routing_main_fix(ask_claude=True) and not cli_asked,
        str(cli_asked),
    )

    # Saving MAIN's model or effort is not a decision against Claude Code.
    reply = post_model(
        {'profile': {'provider': 'openrouter', 'model': 'openai/gpt-5.5', 'reasoning': 'high'}}
    )
    check(
        'aside: a MAIN model save keeps the memory',
        model_settings().get('main_stood_aside') == CLAUDE,
        str(reply),
    )
    reply = post_model({'main': {'provider': 'openrouter', 'model': 'openai/gpt-5.6'}})
    check(
        'aside: picking another model of MAIN keeps it too',
        model_settings().get('main_stood_aside') == CLAUDE,
        str(reply),
    )
    cli_says(None)
    cli_asked.clear()
    post_model({'reasoning': 'high'})
    check('save: a model settings save never waits on the CLI', not cli_asked, str(cli_asked))

    # The word goes stale while Claude Code stands aside (no login file, so nobody asks again):
    # it stays out.
    cli_says(False, age=claude_cli.SIGNIN_WORD_MAX_AGE + 5)
    check(
        'aside: an old word keeps a stood-aside Claude Code out of pinned turns',
        main._chat_provider_for_session(model_settings(), PINNED_TO_CLAUDE)[0] == 'openrouter',
        str(main._chat_provider_for_session(model_settings(), PINNED_TO_CLAUDE)),
    )
    note = main._agent_spec_available({'provider': CLAUDE, 'model': 'opus'})
    check(
        'team note: an assistant on Claude Code falls back, and the note says not signed in',
        note[0] is False and 'chưa đăng nhập' in note[1] and 'mất đăng nhập' not in note[1],
        str(note),
    )

    # Claude Code signs in: it takes the top back on its own.
    cli_says(False)
    main._plan_main_signed_in(CLAUDE)
    model = model_settings()
    check(
        'return: signed in -> Claude Code is MAIN again',
        model_routing.main_provider(model) == CLAUDE
        and model.get('order') == [CLAUDE, 'openrouter']
        and not model.get('main_stood_aside'),
        str(model.get('order')),
    )
    check(
        'return: OpenRouter keeps its model',
        model_routing.profile(model, 'openrouter').get('model') == 'openai/gpt-5.6',
        str(model_routing.profile(model, 'openrouter')),
    )

    # The CLI's word alone brings it back too (signed in from a terminal, noticed by the next
    # health round).
    cli_says(False)
    main._routing_main_fix()
    check('aside: it stands aside again on the next word', top_card() == 'openrouter')
    cli_says(None)
    cli_asked.clear()
    login_file['ok'] = False
    main._routing_main_fix(ask_claude=True)
    check('ask: stood aside with still no login file -> not asked', not cli_asked, str(cli_asked))

    mp.setattr(claude_cli, 'auth_status', cli_reports_signed_in)
    login_file['ok'] = True
    main._routing_main_fix(ask_claude=True)
    check(
        'return: a login file appeared -> the CLI is asked and Claude Code is MAIN again',
        cli_asked == [True] and top_card() == CLAUDE,
        str(cli_asked),
    )
    mp.setattr(claude_cli, 'auth_status', cli_reports_signed_out)

    # The owner deliberately puts another card on top: Claude Code no longer reclaims the top.
    first_start(keys=('openrouter', 'groq'))
    cli_says(False)
    main._routing_main_fix()
    check(
        'aside: with two cards the first one that can run is MAIN',
        top_card() == 'openrouter',
        str(card_order()),
    )
    post_model({'order': ['groq', 'openrouter']})
    check(
        'owner: a new top card chosen by hand clears the memory',
        not model_settings().get('main_stood_aside'),
        str(model_settings().get('main_stood_aside')),
    )
    cli_says(True)
    main._routing_main_fix()
    check(
        "owner: Claude Code signing in later leaves the owner's MAIN alone",
        top_card() == 'groq',
        str(card_order()),
    )

    # An unconnected card sat between Claude Code and OpenRouter: the return restores the old
    # order in full.
    first_start()
    update_model_settings(order=[CLAUDE, 'groq', 'openrouter'])
    cli_says(False)
    main._routing_main_fix()
    check(
        'aside: the first card that can run goes on top',
        card_order() == ['openrouter', CLAUDE, 'groq'],
        str(card_order()),
    )
    cli_says(True)
    main._routing_main_fix()
    check(
        "return: the fallback order is the owner's again",
        card_order() == [CLAUDE, 'groq', 'openrouter'],
        str(card_order()),
    )

    # The Models page omits a Claude Code that is not signed in: reordering below the top keeps
    # its claim.
    first_start(keys=('openrouter', 'groq'))
    cli_says(False)
    main._routing_main_fix()
    post_model({'order': ['openrouter', 'groq']})
    model = model_settings()
    check(
        'page: a save without Claude Code keeps it in the order and remembers it',
        CLAUDE in (model.get('order') or []) and model.get('main_stood_aside') == CLAUDE,
        str(model.get('order')),
    )
    cli_says(True)
    main._routing_main_fix()
    check(
        'page: Claude Code still takes the top back once signed in',
        top_card() == CLAUDE,
        str(card_order()),
    )

    # No other card can run: nothing moves.
    first_start(keys=())
    cli_says(False)
    check(
        'aside: Claude Code alone is never moved',
        not main._routing_main_fix() and top_card() == CLAUDE,
    )
    cli_says(None)


def check_composer_chip(mp):
    claude_is_installed(mp)
    model = first_start()
    cli_says(False)
    view = main._route_view(model, PINNED_TO_CLAUDE)
    chip = view.get('content', '')
    check(
        'chip: the turn runs on OpenRouter',
        view.get('provider') == 'openrouter' and view.get('fallback') is True,
        str(view),
    )
    check(
        'chip: it says Claude Code is not signed in',
        'chưa đăng nhập' in chip or 'is not signed in' in chip,
        chip,
    )
    check(
        'chip: it never says Claude Code lost a sign-in it never had',
        'mất đăng nhập' not in chip and 'lost its sign-in' not in chip,
        chip,
    )
    main._note_signin_lost(CLAUDE)
    chip = main._route_view(model, PINNED_TO_CLAUDE).get('content', '')
    check(
        'chip: a sign-in lost during a turn is still called lost',
        'mất đăng nhập' in chip or 'lost its sign-in' in chip,
        chip,
    )
    main._SIGNED_OUT.clear()
    cli_says(None)


def check_channels(mp):
    claude_is_installed(mp)
    first_start(keys=('groq',))
    mp.setattr(main.inbox, 'add', lambda text, **kw: {})
    check(
        "channel: an API card with no key is Claude Code's turn",
        main._tg_signin_card('ollama-local', 'api', '') == CLAUDE
        and main._tg_signin_card('groq', 'api', 'gsk') == 'groq',
    )
    tried = []

    async def engine_stub(text, meta, progress, *, prov, kind, api_key, **_kw):
        tried.append(prov)
        if kind == 'api' and not api_key:
            return {'text': NOT_LOGGED_IN, 'files': []}  # the signed-out Claude Code branch
        return {'text': 'Doanh thu hôm nay 12 triệu.', 'files': []}

    async def silent(*_a, **_k):
        return ''

    mp.setattr(main, '_tg_answer_engine', engine_stub)
    mp.setattr(
        main, '_chat_provider_kenh', lambda _m, _c, _k='': ('ollama-local', 'api', '', 'qwen3')
    )
    mp.setattr(main, '_canh_bao_hua_suong', silent)
    mp.setattr(main, '_record_quality_shadow', lambda *a, **k: None)
    result = asyncio.run(
        main._tg_answer(
            'Doanh thu hôm nay?',
            {'chat_id': 'owner-z'},
            None,
            channel='zalo_personal',
            ghi_kho=False,
        )
    )
    text = result.get('text') if isinstance(result, dict) else str(result)
    check(
        "channel: Claude Code's 'Not logged in' is never posted as the answer",
        NOT_LOGGED_IN not in text,
        text,
    )
    check(
        'channel: the turn is answered by the next card',
        tried[:1] == ['ollama-local'] and 'groq' in tried and isinstance(result, dict),
        str(tried),
    )
    main._SIGNED_OUT.clear()


def main_test(mp, tmp):
    for scenario in (
        check_cli_word,
        check_routing,
        check_status_bar,
        check_stand_aside,
        check_composer_chip,
        check_channels,
    ):
        scenario(mp)


def test_claude_not_signed_in_route(monkeypatch, tmp_path):
    main_test(monkeypatch, tmp_path)
    assert not _fails, _fails


if __name__ == '__main__':

    class UndoablePatch:
        """The slice of pytest's monkeypatch this file uses, for running without pytest."""

        def __init__(self):
            self._undo = []

        def setattr(self, obj, name, value):
            self._undo.append((obj, name, getattr(obj, name)))
            setattr(obj, name, value)

        def undo(self):
            for obj, name, old in reversed(self._undo):
                setattr(obj, name, old)

    patcher = UndoablePatch()
    scratch = Path(tempfile.mkdtemp(prefix='naota-claude-not-signed-in-run-'))
    try:
        main_test(patcher, scratch)
    finally:
        patcher.undo()
    print(('\nFAILED: ' + ', '.join(_fails)) if _fails else '\nAll passed')
    sys.exit(1 if _fails else 0)
