"""A model card signed in after the usage order was saved still counts as a fallback.

    python tests/run.py routing_signed_in_late     (no network, no real CLI)

What happened: Claude Code and ChatGPT lost their sign-in together while Antigravity was signed
in, yet Antigravity never stepped in to answer customers or carry on with jobs.

Why: the Models page shows the usage order as the saved order followed by every card signed in
since (`_routing_view`), but routing only read the saved part. Adding an API key writes it into
the saved order; a plan card signed in later (Antigravity signs in with `agy` in a terminal,
outside Naota) never got written there, so it was displayed as the last fallback and never tried.

Checked below:
  1. `_routing_order` gives the saved order, then the later sign-ins, as the page shows it;
  2. `_chat_provider` starts a chat or bot turn on Antigravity when MAIN and fallback 1 are known
     to be signed out;
  3. `_chat_next_route` moves a turn refused for a lost sign-in on to Antigravity;
  4. end to end, a customer bot whose Claude Code prints a lost sign-in and whose ChatGPT refuses
     is answered by Antigravity within the same turn;
  5. background jobs (`aux_engine.swap`) reach Antigravity as well;
  6. a team turn falls back to a card that can run, never to a signed-out MAIN.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-route-late-'))
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import aux_engine  # noqa: E402
import main  # noqa: E402
import model_routing  # noqa: E402

_fails = []
CLAUDE = 'anthropic-cli'
CHATGPT = 'openai-oauth'
AGY = 'antigravity-cli'
# What Claude Code prints as its "answer" once its login can no longer be renewed.
CLAUDE_LOGIN_EXPIRED = (
    'Failed to authenticate: this login reached its time limit and cannot be renewed. Run claude auth login to '
    'sign in again, or use claude setup-token and set CLAUDE_CODE_OAUTH_TOKEN for unattended jobs'
)
CHATGPT_REFRESH_USED = (
    'Your access token could not be refreshed because your refresh token was already used. '
    'Please log out and sign in again.'
)
SHOP_REPLY = 'Dạ shop còn hàng ạ.'
SIGN_OUT_SECONDS = 600

# The owner's settings as reported: the order was saved with Claude Code and ChatGPT only;
# Antigravity was signed in afterwards.
SAVED_MODEL = {
    'order': [CLAUDE, CHATGPT],
    'main': {'provider': CLAUDE, 'model': 'opus'},
    'routing_version': 1,
    'profiles': {
        CLAUDE: {'model': 'opus', 'reasoning': 'off'},
        CHATGPT: {'model': 'gpt-5.6-luna', 'reasoning': 'off'},
    },
}
SIGNED_IN_NOW = [CLAUDE, CHATGPT, AGY]


def check(name, cond, extra=''):
    detail = f'  [{extra}]' if not cond and extra else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        _fails.append(name)


class _Patch:
    """Minimal stand-in for pytest's monkeypatch when the file runs as a script."""

    def __init__(self):
        self._undo = []

    def setattr(self, obj, name, value):
        self._undo.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def undo(self):
        for obj, name, old in reversed(self._undo):
            setattr(obj, name, old)


def forget_sign_in_state():
    for store in (main._PIN_LIMITED, main._SIGNED_OUT, main._SIGNED_OUT_TOLD):
        store.clear()


def mark_signed_out(*providers):
    for provider in providers:
        main._SIGNED_OUT[provider] = main.time.time() + SIGN_OUT_SECONDS


def use_saved_settings(mp, signed_in=None):
    """Serve SAVED_MODEL as settings and `signed_in` (default: all three) as the live cards."""
    mp.setattr(main.cfgmod, 'read_settings', lambda: {'model': SAVED_MODEL})
    live_cards = list(signed_in or SIGNED_IN_NOW)
    mp.setattr(main, '_routing_connected_ids', lambda _settings: list(live_cards))
    mp.setattr(main.inbox, 'add', lambda text, **kw: {})
    return live_cards


def check_routing_order(mp):
    use_saved_settings(mp)
    check(
        'CANARY: the saved order alone never had Antigravity',
        AGY not in model_routing.order(SAVED_MODEL),
    )
    walked = main._routing_order(SAVED_MODEL, SIGNED_IN_NOW)
    check(
        'the order a turn walks ends with Antigravity, as on the Models page',
        walked == [CLAUDE, CHATGPT, AGY],
        str(walked),
    )
    check(
        'an unknown list of signed-in cards keeps the saved order',
        main._routing_order(SAVED_MODEL, None) == [CLAUDE, CHATGPT],
    )
    check(
        'an empty list keeps the saved order too',
        main._routing_order(SAVED_MODEL, []) == [CLAUDE, CHATGPT],
    )


def check_starting_provider(mp):
    use_saved_settings(mp)
    forget_sign_in_state()
    mark_signed_out(CLAUDE, CHATGPT)
    first_pick = main._chat_provider(SAVED_MODEL)[0]
    check(
        'CANARY: MAIN and fallback 1 signed out -> the turn starts on Antigravity',
        first_pick == AGY,
        first_pick,
    )
    main._SIGNED_OUT.pop(CHATGPT)
    check(
        'ChatGPT still signed in -> it takes the turn first',
        main._chat_provider(SAVED_MODEL)[0] == CHATGPT,
    )
    forget_sign_in_state()
    check('nothing signed out -> MAIN', main._chat_provider(SAVED_MODEL)[0] == CLAUDE)


def check_next_route(mp):
    use_saved_settings(mp)
    forget_sign_in_state()
    mark_signed_out(CLAUDE)
    next_route = main._chat_next_route(SAVED_MODEL, CLAUDE, tried=[CHATGPT], reason='signin')
    check(
        'CANARY: Claude and ChatGPT tried -> the turn moves to Antigravity',
        (next_route.get('route') or ('',))[0] == AGY,
        str(next_route),
    )
    status_line = str(next_route.get('status'))
    check(
        'the status line names why',
        'Antigravity' in status_line or 'antigravity' in status_line.lower(),
        status_line,
    )
    use_saved_settings(mp, [CLAUDE, CHATGPT])
    check(
        'Antigravity not signed in -> nothing is left',
        main._chat_next_route(SAVED_MODEL, CLAUDE, tried=[CHATGPT], reason='signin') == {},
    )
    forget_sign_in_state()


def check_customer_bot_end_to_end(mp):
    use_saved_settings(mp)
    forget_sign_in_state()
    engines_called = []
    progress_lines = []

    async def fake_answer_engine(text, meta, progress, *, prov, **_kw):
        engines_called.append(prov)
        if prov == CLAUDE:
            # Claude Code returns its lost sign-in as if it were the answer.
            return {'text': CLAUDE_LOGIN_EXPIRED, 'files': []}
        if prov == CHATGPT:
            return '⚠ ' + CHATGPT_REFRESH_USED
        return {'text': SHOP_REPLY, 'files': []}

    async def record_progress(line):
        progress_lines.append(line)

    mp.setattr(main, '_tg_answer_engine', fake_answer_engine)
    mp.setattr(main, '_chat_provider_bot', lambda _m, _b: (CLAUDE, 'cli', '', 'opus'))
    mp.setattr(main, '_record_quality_shadow', lambda *a, **k: None)
    shop_bot = {
        'id': 'b1',
        'slug': 'shop',
        'brain': 'brain',
        'muc_quyen': 'full',
        'agent': {'brain': 'brain', 'slug': 's'},
    }
    answer = asyncio.run(
        main._tg_answer(
            'Shop còn hàng không?',
            {'chat_id': 'c9'},
            record_progress,
            channel='telegram',
            bot=shop_bot,
            ghi_kho=False,
        )
    )
    check(
        'CANARY: Claude and ChatGPT both refuse -> Antigravity answers the customer',
        engines_called == [CLAUDE, CHATGPT, AGY]
        and isinstance(answer, dict)
        and answer.get('text') == SHOP_REPLY,
        f'{engines_called} {answer}',
    )
    check(
        'both plan cards are marked, so the next turns start on Antigravity',
        main._signed_out_until(CLAUDE) > 0 and main._signed_out_until(CHATGPT) > 0,
    )
    check(
        'the customer never sees a routing line',
        not any('↻' in str(line) for line in progress_lines),
        str(progress_lines),
    )
    forget_sign_in_state()


def check_background_chain(mp):
    providers_tried = []

    def record_step(step, *_a, **_k):
        providers_tried.append(step['provider'])
        return []

    mp.setattr(aux_engine, '_links_for_step', record_step)
    mp.setattr(aux_engine, 'CONNECTED_IDS', lambda _s: list(SIGNED_IN_NOW))
    base_engine = object()
    aux_engine.swap(base_engine, tag='kanban', settings={'model': SAVED_MODEL})
    check(
        "CANARY: a background job's chain reaches Antigravity",
        AGY in providers_tried,
        str(providers_tried),
    )
    last_saved_position = max(
        providers_tried.index(p) for p in (CLAUDE, CHATGPT) if p in providers_tried
    )
    check(
        'after the saved cards',
        providers_tried.index(AGY) > last_saved_position,
        str(providers_tried),
    )
    providers_tried.clear()
    mp.setattr(aux_engine, 'CONNECTED_IDS', None)
    aux_engine.swap(base_engine, tag='kanban', settings={'model': SAVED_MODEL})
    check(
        'with no signed-in list the chain is the saved order, as before',
        AGY not in providers_tried,
        str(providers_tried),
    )


def check_team_fallback(mp):
    settings = {'model': SAVED_MODEL}
    use_saved_settings(mp)
    forget_sign_in_state()

    def team_provider(**kwargs):
        return main._team_main(settings, **kwargs)['provider']

    check('nothing signed out -> a team turn falls back to MAIN', team_provider() == CLAUDE)
    mark_signed_out(CLAUDE)
    check(
        'CANARY: MAIN signed out -> a text-only team turn takes ChatGPT',
        team_provider() == CHATGPT,
    )
    mark_signed_out(CHATGPT)
    check(
        'CANARY: both signed out -> a team turn with tools takes Antigravity',
        team_provider(tools=True) == AGY,
    )
    check(
        'a text-only team turn never lands on Antigravity (it cannot run text-only)',
        team_provider() != AGY,
    )
    forget_sign_in_state()


def main_test(mp):
    check_routing_order(mp)
    check_starting_provider(mp)
    check_next_route(mp)
    check_customer_bot_end_to_end(mp)
    check_background_chain(mp)
    check_team_fallback(mp)


def test_routing_signed_in_late(monkeypatch):
    main_test(monkeypatch)
    assert not _fails, _fails


if __name__ == '__main__':
    patcher = _Patch()
    try:
        main_test(patcher)
    finally:
        patcher.undo()
    print(('\nFAILED: ' + ', '.join(_fails)) if _fails else '\nAll passed')
    sys.exit(1 if _fails else 0)
