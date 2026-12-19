"""Every Models card can be disconnected, and a chat moves off a plan whose quota ran out.

    python tests/run.py disconnect_and_quota_route     (no network, no real `agy`)

Two owner reports behind it:
1. "The Antigravity card has no Disconnect button." Its Google session is kept in the OS keyring,
   so Disconnect now runs the CLI's own sign-out when the binary offers one, and in every case
   switches the card off inside Naota.
2. "Google is out of quota and Naota keeps using it; switching to ChatGPT does not stick." Two
   causes:
   - `_LIMIT_ENGINE_PROVIDER` had no Antigravity entry, so an `agy` quota refusal marked nothing;
   - a quota mark on the card the owner had just picked kept every turn away from it, with no way
     to clear it.
   On top of that the error claimed "no other brain is connected" while ChatGPT was signed in.
"""

from _paths import ROOT, SERVER  # noqa: F401
import os
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-disc-')

import config as cfgmod  # noqa: E402
import antigravity_cli  # noqa: E402
import main  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


def make_fake_agy(help_text: str) -> str:
    """A stand-in `agy`: prints `help_text` for --help, else writes its arguments to ran.txt."""
    folder = Path(tempfile.mkdtemp(prefix='naota-fakeagy-'))
    script = folder / 'agy'
    ran_file = str(folder / 'ran.txt')
    script.write_text(
        '#!/usr/bin/env python3\nimport sys\n'
        f"if '--help' in sys.argv:\n    sys.stdout.write({help_text!r}); sys.exit(0)\n"
        f"open({ran_file!r}, 'w').write(' '.join(sys.argv[1:]))\n"
    )
    script.chmod(0o755)
    return str(script)


def point_at_agy(path: str):
    os.environ['NAOTA_AGY_BIN'] = path
    antigravity_cli._HELP_CACHE.update(path=None, text='', ts=0.0)
    antigravity_cli.forget_status()


def model_settings():
    return cfgmod.read_settings()['model']


# Part 1: whether a sign-out command exists is read from --help, never assumed.
agy_with_logout = make_fake_agy(
    'Usage: agy [command]\n\nCommands:\n  models    List models\n  logout    Sign out\n'
)
point_at_agy(agy_with_logout)
logout_command = antigravity_cli.logout_argv()
check(
    'a binary that lists `logout` gets it run',
    logout_command == [agy_with_logout, 'logout'],
    logout_command,
)
outcome = antigravity_cli.logout()
ran_file = Path(agy_with_logout).parent / 'ran.txt'
check(
    "the CLI's own sign-out ran",
    outcome.get('cli_logout') is True and ran_file.is_file() and ran_file.read_text() == 'logout',
    outcome,
)

point_at_agy(
    make_fake_agy('Usage: agy [command]\n\nCommands:\n  models    List models\n  chat      Talk\n')
)
check('a binary with no sign-out command gets nothing run', antigravity_cli.logout_argv() is None)
outcome = antigravity_cli.logout()
check(
    'no sign-out: still ok, Naota switches the card off instead',
    outcome == {'ok': True, 'cli_logout': False},
    outcome,
)
point_at_agy(make_fake_agy('Commands:\n  models   List models once you are logged out\n'))
check('`logged out` inside a description is not a command', antigravity_cli.logout_argv() is None)

# Part 2: once switched off in Naota, every status reader agrees.
cfgmod.update_settings({'model': {'antigravity_off': True}})
check('naota_off reads the flag', antigravity_cli.naota_off() is True)
full_status = antigravity_cli.auth_status(True)
check(
    'auth_status: not connected, marked off, says how to undo',
    full_status.get('connected') is False
    and full_status.get('naota_off') is True
    and full_status.get('error'),
    full_status,
)
quick_status = antigravity_cli.auth_status_nen()
check(
    'the hot-path status says the same (no CLI run)',
    quick_status.get('naota_off') is True and quick_status.get('connected') is False,
)
card = next(
    entry
    for entry in main._providers_view(cfgmod.read_settings())
    if entry['id'] == 'antigravity-cli'
)
check(
    'the Models card is not connected and carries naota_off',
    card['configured'] is False and card['naota_off'] is True,
)
settings = model_settings()
chosen_route = main._chat_provider_for_session(
    settings, {'pinned_provider': 'antigravity-cli', 'pinned_model': ''}
)
check(
    'a chat pinned to the disconnected card runs on the main model',
    chosen_route[0] != 'antigravity-cli',
    chosen_route,
)
check(
    'the chat model bar calls that pin unusable',
    main._pin_health(settings, 'antigravity-cli')[0] is False,
)
cfgmod.update_settings({'model': {'antigravity_off': False}})
check('Connect again clears it', antigravity_cli.naota_off() is False)

# Part 3: an Antigravity quota refusal marks its card, and picking a card clears its mark.
main._PIN_LIMITED.clear()
an_hour = time.time() + 3600
main._note_pin_limit('antigravity-cli', an_hour)
check(
    'an agy quota refusal marks the card (it marked nothing before)',
    main._pin_limited_until('antigravity-cli') > 0,
)
check(
    'marked card: the route skips it',
    main._route_ready(model_settings(), 'antigravity-cli') is False,
)
main._note_pin_limit('codex', time.time() + 9 * 86400)
check(
    'a stale ChatGPT mark stands until someone lifts it',
    main._pin_limited_until('openai-oauth') > 0,
)
check(
    'choosing the card lifts its mark',
    main._clear_pin_limit('openai-oauth') is True and main._pin_limited_until('openai-oauth') == 0,
)
check('lifting a card with no mark says so', main._clear_pin_limit('openai-oauth') is False)

signed_in_cards = [
    {'id': card_id, 'configured': True, 'cli_found': True}
    for card_id in ('antigravity-cli', 'openai-oauth')
]
routing = main._routing_view(model_settings(), signed_in_cards)
resting = routing.get('limited', {})
check(
    'the Models page learns which card rests and until when',
    'antigravity-cli' in resting and 'openai-oauth' not in routing['limited'],
    routing.get('limited'),
)
main._PIN_LIMITED.clear()

# Part 4: the error offers signed-in plan cards as a way out, never the plan that ran dry.
real_connected = main._routing_connected_ids
main._routing_connected_ids = lambda cfg: ['openai-oauth', 'antigravity-cli']
try:
    way_out = main._fallback_brain_labels('antigravity-cli')
finally:
    main._routing_connected_ids = real_connected
check('ChatGPT is offered as the way out', any('ChatGPT' in label for label in way_out), way_out)
check(
    'Antigravity is not offered as its own way out',
    not any('Antigravity' in label for label in way_out),
    way_out,
)

# Part 5: wiring in main.py.
main_source = (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
ENDPOINTS = (
    '@app.post("/antigravity/logout")',
    '@app.post("/antigravity/reconnect")',
    '@app.post("/routing/retry")',
)
check(
    'the disconnect and retry endpoints exist',
    all(endpoint in main_source for endpoint in ENDPOINTS),
)
MARK_LIFTERS = (
    '_clear_pin_limit(provider)',
    '_clear_pin_limit(chosen, lift_lock=lift_lock)',
    '_clear_pin_limit(order[0])',
)
check(
    "pinning a chat, making a card MAIN and reordering lift the chosen card's mark",
    all(call in main_source for call in MARK_LIFTERS),
)

print()
if failures:
    print(f'ĐỎ {len(failures)} mục')
    raise SystemExit(1)
print('Tất cả xanh.')
