"""A chat keeps its pinned model when a turn only borrows the fallback.

    python tests/run.py pin_survives_fallback     (no network)

When the card a chat is pinned to is resting (plan out of quota, or signed
out), the turn is served by the main model instead. The bug: the stamp that ties
each dashboard chat to a model recorded that borrowed model as the chat's new
pin, so after the quota refilled the chat never went back. A stamp is still the
right move for a brand new chat and for a pin that can no longer work (card
deleted, key removed, card disconnected), but never for a card that is merely
resting."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-pinfb-')

from sessions import SessionStore  # noqa: E402
import main  # noqa: E402

failed_labels = []


def expect(label, passed, note=''):
    print(('ok   ' if passed else 'FAIL ') + label + (f'  [{note}]' if note and not passed else ''))
    if not passed:
        failed_labels.append(label)


# Pretend every card is signed in, so a fallback is free to pick the next card in the order.
main._routing_connected_ids = lambda cfg: ['anthropic-cli', 'openai-oauth', 'groq', 'openrouter']

ONE_HOUR = 3600

# Three model configs, named after their main card.
GROQ_MAIN = {
    'main': {'provider': 'groq', 'model': 'qwen3-32b'},
    'groq_api_key': 'gsk_test',
    'order': ['groq', 'anthropic-cli'],
}
CLAUDE_MAIN = {
    'main': {'provider': 'anthropic-cli', 'model': 'opus'},
    'groq_api_key': 'gsk_test',
    'order': ['anthropic-cli', 'groq'],
    'profiles': {'groq': {'model': 'qwen3-32b'}},
}
OPENROUTER_MAIN = {
    'main': {'provider': 'openrouter', 'model': 'x/y'},
    'groq_api_key': 'gsk_test',
    'order': ['openrouter', 'groq'],
    'profiles': {'groq': {'model': 'qwen3-32b'}},
}

# Session rows: a healthy Claude pin, and an OpenRouter pin with no key behind it.
CLAUDE_PIN = {'pinned_provider': 'anthropic-cli', 'pinned_model': 'opus'}
KEYLESS_PIN = {'pinned_provider': 'openrouter', 'pinned_model': 'x/y'}
GROQ_STAMP = ('groq', 'qwen3-32b')


def clear_rests():
    main._PIN_LIMITED.clear()
    main._SIGNED_OUT.clear()


def rest_claude(table):
    """Put the Claude card to rest for an hour via the given table (quota or sign-out)."""
    table['anthropic-cli'] = time.time() + ONE_HOUR


def route_and_stamp(model_cfg, session_row):
    """Return (route the turn takes, pin the dashboard would write or None)."""
    route = main._chat_provider_for_session(model_cfg, session_row)
    return route, main._pin_to_stamp(model_cfg, session_row, route[0], route[3])


# ---- 1. The reported bug: the pinned plan is resting ----
for reason, table, pin_label in (
    ('out of quota', main._PIN_LIMITED, 'the pin is NOT replaced by the fallback'),
    ('signed out', main._SIGNED_OUT, 'the pin stays'),
):
    clear_rests()
    rest_claude(table)
    route, stamp = route_and_stamp(GROQ_MAIN, CLAUDE_PIN)
    expect(f'pinned card {reason}: the turn runs on the main model', route[0] == 'groq', route)
    expect(f'pinned card {reason}: {pin_label}', stamp is None, stamp)

clear_rests()
route, stamp = route_and_stamp(GROQ_MAIN, CLAUDE_PIN)
expect(
    'healthy pin: the turn runs on the pin and nothing is written',
    route[0] == 'anthropic-cli' and stamp is None,
    (route, stamp),
)

# ---- 2. The cases where stamping is still wanted ----
clear_rests()
route, stamp = route_and_stamp(GROQ_MAIN, {})
expect('new chat: stamped with the model it runs on', stamp == GROQ_STAMP, stamp)

route, stamp = route_and_stamp(GROQ_MAIN, KEYLESS_PIN)
expect(
    'broken pin (key removed): replaced by the main model that really runs',
    stamp == GROQ_STAMP,
    stamp,
)

route, stamp = route_and_stamp(
    GROQ_MAIN, {'pinned_provider': 'no-such-provider', 'pinned_model': 'm'}
)
expect('broken pin (provider gone): replaced by the main model', stamp == GROQ_STAMP, stamp)

openrouter_ready = dict(GROQ_MAIN, openrouter_key='sk-or', openrouter_model='a/b')
route, stamp = route_and_stamp(
    openrouter_ready, {'pinned_provider': 'openrouter', 'pinned_model': ''}
)
expect(
    'pin on the right card, model filled in: stamped as before',
    stamp == ('openrouter', 'a/b'),
    (route, stamp),
)

route, stamp = route_and_stamp(OPENROUTER_MAIN, {})
expect(
    'main card broken too: the card that runs is stamped (nothing else to anchor on)',
    route[0] == 'groq' and stamp == GROQ_STAMP,
    (route, stamp),
)

# ---- 3. The main card is the one resting: new chats must not latch onto the fallback ----
clear_rests()
rest_claude(main._PIN_LIMITED)
route, stamp = route_and_stamp(CLAUDE_MAIN, {})
expect('main card out of quota: a new chat runs on the next card', route[0] == 'groq', route)
expect('main card out of quota: a new chat is NOT stamped with the fallback', stamp is None, stamp)
route, stamp = route_and_stamp(CLAUDE_MAIN, KEYLESS_PIN)
expect(
    'broken pin while the main card rests: the fallback is not stamped either',
    route[0] == 'groq' and stamp is None,
    (route, stamp),
)


# ---- 4. Through a real session store: the chat returns to its pin once quota is back ----
def play_turn(store, session_id, model_cfg):
    """One dashboard turn: route it, and write the stamp the way main.py does."""
    row = store.get_session(session_id) or {}
    route, stamp = route_and_stamp(model_cfg, row)
    if stamp:
        store.set_pinned_model(session_id, *stamp)
    return route


def stored_pin(row):
    return row['pinned_provider'], row['pinned_model']


with tempfile.TemporaryDirectory() as tmp_dir:
    store = SessionStore(db_path=Path(tmp_dir) / 'conv.db')
    pinned_chat = store.create_session(brain='brain-a')
    store.set_pinned_model(pinned_chat, 'anthropic-cli', 'opus')

    clear_rests()
    rest_claude(main._PIN_LIMITED)
    first = play_turn(store, pinned_chat, GROQ_MAIN)
    second = play_turn(store, pinned_chat, GROQ_MAIN)
    row = store.get_session(pinned_chat)
    expect(
        'two turns during the rest run on the fallback',
        first[0] == second[0] == 'groq',
        (first, second),
    )
    expect(
        "the stored pin is still the owner's choice",
        stored_pin(row) == ('anthropic-cli', 'opus'),
        row,
    )
    clear_rests()  # quota has refilled
    after_reset = play_turn(store, pinned_chat, GROQ_MAIN)
    expect(
        'after the reset the chat is back on its pinned model',
        after_reset[0] == 'anthropic-cli' and after_reset[3] == 'opus',
        after_reset,
    )

    fresh_chat = store.create_session(brain='brain-a')
    rest_claude(main._PIN_LIMITED)
    play_turn(store, fresh_chat, CLAUDE_MAIN)
    expect(
        "new chat during the main card's rest stays unpinned",
        not store.get_session(fresh_chat).get('pinned_provider'),
    )
    clear_rests()
    back_on_main = play_turn(store, fresh_chat, CLAUDE_MAIN)
    row = store.get_session(fresh_chat)
    expect(
        'first turn back on the main card stamps the main model',
        back_on_main[0] == 'anthropic-cli' and stored_pin(row) == ('anthropic-cli', 'opus'),
        row,
    )

# ---- 5. main.py really routes its stamps through the helper ----
main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
ws_src = main_src[main_src.index('async def websocket_endpoint(') :]
expect(
    'the dashboard stamp goes through _pin_to_stamp',
    'pin_stamp = _pin_to_stamp(mcfg, session_row, prov, api_model)' in ws_src
    and 'store.set_pinned_model(conv_sid, *pin_stamp)' in ws_src,
)
heal_at = ws_src.index('_set_main_model(settings, "openai-oauth", model)')
expect(
    "Codex self-heal fixes the chat's pin only when that pin is ChatGPT",
    '(t.row.get("pinned_provider") or "").strip() == "openai-oauth"'
    in ws_src[heal_at - 1200 : heal_at],
    ws_src[heal_at - 1200 : heal_at],
)
expect(
    'Codex self-heal writes the main model only when ChatGPT IS the main model, else only its own card',
    '_effective_main(settings)["provider"] == "openai-oauth"' in ws_src[heal_at - 200 : heal_at]
    and 'model_routing.set_profile(settings.setdefault("model", {}), "openai-oauth", model=model)'
    in ws_src[heal_at : heal_at + 400],
)

# The new helpers in main.py, and this file itself, must be free of long dashes.
for path in (SERVER / 'main.py', Path(__file__)):
    text = path.read_text(encoding='utf-8')
    if path.name == 'main.py':
        text = text[text.find('def _card_broken(') : text.find('def _route_rest_until(')]
    expect(
        f'no em or en dash in the new code ({path.name})',
        chr(0x2014) not in text and chr(0x2013) not in text,
    )

clear_rests()
print()
if failed_labels:
    print(f'FAIL - test_pin_survives_fallback: {len(failed_labels)}: {failed_labels}')
    sys.exit(1)
print('OK - test_pin_survives_fallback: all pass')
