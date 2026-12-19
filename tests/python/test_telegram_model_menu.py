"""The /model menu on Telegram has to offer EVERY provider the app knows, not a hand-kept table.

    python tests/run.py telegram_model_menu      (NO network)

The request: Antigravity models should be switchable from Telegram too.

Cause: `_TG_PROVIDERS` was a hand-written list of 5 rows from when the app had 5 providers. The
app grew to 10 and Telegram stayed at 5, so an Antigravity brain (the Google route still open to
personal accounts) could not change model from a phone, and nothing said why. The usual fate of a
hand-copied table: correct the day it was written, wrong a little more every release.

Two things are guarded:
1. Telegram's provider list comes from `PROVIDER_DEFS` (one source of truth), so a provider
   added to the app shows up on Telegram for free. `antigravity-cli` gets a canary of its own.
2. `/model <name>` settles the provider from the REAL model lists instead of guessing from the
   shape of the name. The old guess ("a slash means OpenRouter, anything else is Claude") quietly
   turned an Antigravity model into a Claude model, and only the next chat turn failed.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-tgmodel-'))

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import main  # noqa: E402

failures = []


def check(name, cond, detail=''):
    shown = f'  [{detail}]' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        failures.append(name)


def run_async(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def settings_with_main(provider, model=''):
    """A read_settings stand-in reporting which provider the main brain uses."""
    return lambda: {'model': {'main': {'provider': provider, 'model': model}}}


real_read_settings = main.cfgmod.read_settings

# ------------------------------------------------------------------
# Part 1: the provider list has one source of truth
# ------------------------------------------------------------------
telegram_ids = [pid for pid, _ in main._tg_providers()]
app_ids = [p['id'] for p in main.PROVIDER_DEFS]
labels = {pid: main._tg_prov_label(pid) for pid in telegram_ids}
check(
    'CANARY: Telegram sees EVERY provider the app has (no hand-kept table)',
    telegram_ids == app_ids,
    f'tg={telegram_ids} app={app_ids}',
)
check('CANARY: Antigravity CLI is in the Telegram menu', 'antigravity-cli' in telegram_ids)
check(
    'every provider has a SHORT label, no raw id on a button',
    all(label != pid and len(label) <= 20 for pid, label in labels.items()),
    labels,
)
check(
    "the dashboard's long label is trimmed to fit a button",
    main._tg_prov_label('antigravity-cli') == 'Antigravity'
    and '(' not in main._tg_prov_label('gemini-cli'),
    main._tg_prov_label('gemini-cli'),
)

# ------------------------------------------------------------------
# Part 2: the provider keyboard
# ------------------------------------------------------------------
FAKE_MODEL_LISTS = {
    'anthropic-cli': ['opus', 'sonnet'],
    'antigravity-cli': ['gemini-3-flash-high', 'claude-sonnet-4-6'],
    # Installed but not signed in, so not a single model can be listed.
    'gemini-cli': [],
}


async def fake_models_for(pid):
    models = FAKE_MODEL_LISTS.get(pid, [])
    main._TG_MODEL_LISTS[pid] = models
    return models


real_models_for = main._tg_models_for
main._tg_models_for = fake_models_for
main.cfgmod.read_settings = settings_with_main('antigravity-cli', 'gemini-3-flash-high')
try:
    keyboard = run_async(main._model_provider_kb())
finally:
    main._tg_models_for = real_models_for
    main.cfgmod.read_settings = real_read_settings

buttons = [button for row in keyboard['inline_keyboard'] for button in row]
callbacks = [b['callback_data'] for b in buttons]
check(
    'CANARY: Antigravity gets its own button on the /model keyboard',
    'mp:antigravity-cli' in callbacks,
    callbacks,
)
check(
    'the provider in use is marked ✓',
    any('✓' in b['text'] and b['callback_data'] == 'mp:antigravity-cli' for b in buttons),
    [b['text'] for b in buttons],
)
check(
    'CANARY: a provider with no listable model is hidden (its page would be empty)',
    'mp:gemini-cli' not in callbacks,
    callbacks,
)
check('the Close button is still there', 'mx' in callbacks)

# ------------------------------------------------------------------
# Part 3: `/model <name>` decides from the REAL lists, not the shape of the name
# ------------------------------------------------------------------
main._TG_MODEL_LISTS.clear()
main._TG_MODEL_LISTS.update(
    {
        'anthropic-cli': ['opus', 'sonnet', 'claude-sonnet-4-6'],
        'antigravity-cli': ['gemini-3-flash-high', 'claude-sonnet-4-6'],
    }
)
# No API key configured, so only the two CLI providers above are usable.
no_api_keys = {}


def resolve(model_name):
    return run_async(main._tg_provider_cho_model(model_name, no_api_keys))


try:
    main.cfgmod.read_settings = settings_with_main('anthropic-cli', 'opus')
    provider, candidates = resolve('gemini-3-flash-high')
    check(
        'CANARY: an Antigravity model name is NO longer filed under Claude',
        provider == 'antigravity-cli',
        (provider, candidates),
    )

    # The provider in use is not one of the candidates.
    main.cfgmod.read_settings = settings_with_main('openrouter', 'x/y')
    provider, candidates = resolve('claude-sonnet-4-6')
    check(
        'CANARY: a name offered by several providers, none in use -> NO guess, ask back',
        provider is None and set(candidates) == {'anthropic-cli', 'antigravity-cli'},
        (provider, candidates),
    )

    main.cfgmod.read_settings = settings_with_main('antigravity-cli', 'gemini-3-flash-high')
    provider, candidates = resolve('claude-sonnet-4-6')
    check(
        'the provider IN USE wins when it offers that name too (switching within one provider)',
        provider == 'antigravity-cli',
        (provider, candidates),
    )

    provider, candidates = resolve('ten-la-hoac-moi-tinh')
    check(
        'a name no provider lists gives None, leaving the old guessing branch its chance',
        provider is None and candidates == [],
        (provider, candidates),
    )
finally:
    main.cfgmod.read_settings = real_read_settings

main_source = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
check(
    'CANARY: the /model branch consults the real lists BEFORE the guessing rules',
    main_source.index('await _tg_provider_cho_model(wanted, model_cfg)') < main_source.index('if "/" in wanted:'),
    '',
)

print()
if failures:
    print(f'{len(failures)} test HỎNG: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả test telegram_model_menu đã qua.')
