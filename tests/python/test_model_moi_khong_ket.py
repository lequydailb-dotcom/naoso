"""A NEW model from a provider has to reach the owner, even on a machine that has run for years.

    python tests/run.py model_moi

The real report: Naota had no claude 5.1 fable, although the model list used to follow the
provider on its own.

Three safety nets had holes, all of them SILENT ones: the model picker still showed a list that
looked normal, it simply lacked the new model.

1. **No live source left for the Claude Code plan.** An older release dropped the path that borrowed
   Claude Code's OAuth access token to ask `/v1/models` (Anthropic forbids using Pro/Max plan tokens
   outside Claude Code, see `server/claude_auth.py`). Since then a machine without
   `anthropic_api_key` was stuck on a few hard-coded aliases. The new source touches nobody's
   credentials: the `claude` binary embeds its own model catalog, so reading it tells which models
   the installed CLI understands, and updating Claude Code refreshes the list by itself.

2. **The remembered list REPLACED the default list.** `_remember_catalog` writes the live list into
   `settings.json`, and `config._deep_merge` replaces lists instead of joining them. So after the
   first write, a new default in `config.py` never reached the owner again, however many Naota
   upgrades followed, short of editing `settings.json` by hand. Now the two lists are unioned.

3. **Turning an alias into a real id took "the first one met".** An alias means "the newest of this
   line", so turning `fable` into an old release quietly pinned the owner to an old model.

Two more breaks came with the same new model family:
- `engine._ADAPTIVE_THINKING` missed `opus-5` and `sonnet-5`, so a thinking depth on either sent
  `budget_tokens`, a parameter the 5 line answers with a 400.
- The price table put the whole Opus line at 15$, while Opus has cost 5$ since 4.5 and Fable 10$.
  Wrong both ways, and wrong right on the money figure of the Usage page.
"""

from _paths import ROOT, SERVER  # noqa: E402

import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-model-moi-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR
# The model catalog cache of Claude Code on the machine running the test must not leak in.
os.environ['CLAUDE_CONFIG_DIR'] = os.path.join(STATE_DIR, 'claude-config')

import claude_cli  # noqa: E402
import config as cfg  # noqa: E402
import engine  # noqa: E402
import main  # noqa: E402
import usage_parsers as up  # noqa: E402

failed = []


def check(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(f'{"ok   " if passed else "FAIL "}{label}{note}')
    if not passed:
        failed.append(label)


def positions(ids):
    return {model: rank for rank, model in enumerate(ids)}


# Part 1: reading the model catalog out of the `claude` binary itself.
# Independent of whether this machine has Claude Code: a FAKE file with the real data shape (ids in
# double quotes, mixed into binary junk) stands in for the binary.
FAKE_BINARY = Path(STATE_DIR) / 'claude-gia.bin'
FAKE_BINARY.write_bytes(
    b'\x00rac"claude-opus-4-1-20250805"rac"claude-fable-5"\xff'
    b'"claude-opus-5"..."claude-fable-5-1"..."claude-sonnet-5"'
    b'"claude-haiku-4-5"..."claude-haiku-4-5-20251001""claude-opus-4-8"'
    # Two strings that FIT the pattern without being models: both must be dropped.
    b'"claude-code-20250219""claude-desktop-3p"\x00'
)
real_catalog_file = claude_cli._file_co_danh_muc


def forget_cached_models():
    claude_cli._MODELS_CACHE.update(sig=None, ids=None)


def list_with_binary(binary, fresh=True):
    """list_models() with the catalog file pointed at `binary` (None means no CLI installed)."""
    claude_cli._file_co_danh_muc = lambda: binary
    try:
        if fresh:
            forget_cached_models()
        return claude_cli.list_models()
    finally:
        claude_cli._file_co_danh_muc = real_catalog_file


from_binary = list_with_binary(FAKE_BINARY)
check('the model list is read from the catalog embedded in the CLI', bool(from_binary), from_binary)
check(
    'CANARY: Fable 5.1 is there, the very model that went missing',
    'claude-fable-5-1' in (from_binary or []),
)
check(
    'each line has its alias ahead of the full ids',
    from_binary[:1] == ['fable'] and set(from_binary[:4]) == {'fable', 'opus', 'sonnet', 'haiku'},
    from_binary[:6],
)
check(
    'CANARY: strings that fit the pattern but are no model are dropped',
    not {'claude-code-20250219', 'claude-desktop-3p'} & set(from_binary),
)
check(
    'CANARY: no alias is made up from those junk strings',
    not {'code', 'desktop'} & set(from_binary[:6]),
    from_binary[:6],
)

rank = positions(from_binary)
check(
    'CANARY: the newest release of a line sorts above the older one (5.1 before 5)',
    rank['claude-fable-5-1'] < rank['claude-fable-5'],
)
check(
    'CANARY: 4.8 sorts above 4.1, not compared as 4.1 > 4.8',
    rank['claude-opus-4-8'] < rank['claude-opus-4-1-20250805'],
)
check(
    'an undated release sorts above a dated one',
    rank['claude-haiku-4-5'] < rank['claude-haiku-4-5-20251001'],
)

# Cached by mtime: asking again does not rescan the disk, while updating Claude Code does.
check(
    'asking again gives the same answer (cached)',
    list_with_binary(FAKE_BINARY, fresh=False) == from_binary,
)

# Without Claude Code the answer is a quiet None, so the caller keeps its catalog.
check(
    'an unreadable catalog gives None instead of raising',
    list_with_binary(None, fresh=False) is None,
)
forget_cached_models()

# Part 1b: an old Claude Code binary must not hide a model this Naota release ships.
# Owner report 2026-11-10: Fable 5.2 was out and Naota did not list it, because the binary's
# catalog was the only list shown.
real_list_models = claude_cli.list_models
try:
    claude_cli.list_models = lambda: list(from_binary)  # an installed CLI that stops at Fable 5.1
    main._PROV_MODELS_CACHE.clear()
    merged = asyncio.run(main._fetch_provider_models('anthropic-cli', {'anthropic_api_key': ''}))
finally:
    claude_cli.list_models = real_list_models
    main._PROV_MODELS_CACHE.clear()
merged_list = merged or []
check(
    'CANARY: Fable 5.2 shows although the installed CLI only knows 5.1',
    'claude-fable-5-2' in merged_list,
    merged,
)
check(
    "the CLI's own models stay in the list",
    {'claude-fable-5-1', 'claude-opus-4-1-20250805'} <= set(merged_list),
)
check(
    'newest first after the merge',
    merged_list.index('claude-fable-5-2') < merged_list.index('claude-fable-5-1'),
)
check(
    'aliases still lead and nothing repeats',
    merged_list[:1] == ['fable'] and len(merged) == len(set(merged)),
    merged,
)
check(
    'merge_models drops strings that are not model ids',
    claude_cli.merge_models(['opus', 'claude-code-20250219'], ['claude-opus-5-5'])
    == ['opus', 'claude-opus-5-5'],
)
check(
    'Fable 5.2 has its own price row',
    up._khoa_gia('claude-fable-5-2', up.load_prices()) == 'claude-fable-5-2',
)

# Part 1c: models newer than the installed binary, from Claude Code's model catalog cache.
# Real bug (2026-11-10): Fable 5.2 was in Claude Code's own picker but not in Naota, because the
# 2.1.319 binary does not embed `claude-fable-5-2`; the CLI downloads it into
# `<config dir>/cache/model-catalog/*.json`.
catalog_cache = Path(os.environ['CLAUDE_CONFIG_DIR']) / 'cache' / 'model-catalog'
catalog_cache.mkdir(parents=True, exist_ok=True)
cached_models = [
    {'id': 'claude-opus-5-5'},
    {'id': 'claude-fable-5-2'},
    {'id': 'claude-fable-5-1'},
    {'id': 'not-a-model'},
    'rac',
]
cached_catalog = {'catalog': {'surface': 'cc', 'config': {'id': 'cc', 'models': cached_models}}}
(catalog_cache / 'abc-cc.json').write_text(json.dumps(cached_catalog), encoding='utf-8')
(catalog_cache / 'broken.json').write_text('{not json', encoding='utf-8')

with_cache = list_with_binary(FAKE_BINARY) or []
rank = positions(with_cache)
check(
    'CANARY: Fable 5.2 from the CLI catalog cache reaches the list',
    'claude-fable-5-2' in rank,
    with_cache,
)
check('models from the binary are still there', {'claude-opus-4-8', 'claude-fable-5'} <= set(rank))
check('5.2 sorts above 5.1', rank.get('claude-fable-5-2', 99) < rank.get('claude-fable-5-1', 0))
check('junk entries and a broken cache file are skipped', not {'not-a-model', 'rac'} & set(rank))
cache_only = list_with_binary(None) or []
check(
    'catalog cache alone still gives a list',
    'claude-fable-5-2' in cache_only and set(cache_only[:2]) == {'opus', 'fable'},
    cache_only,
)
claude_card = next(card for card in main.PROVIDER_DEFS if card['id'] == 'anthropic-cli')
check(
    'default Claude Code catalog lists Fable 5.2',
    'claude-fable-5-2' in cfg._DEFAULT['model']['catalog']['claude']
    and 'claude-fable-5-2' in claude_card['default_models'],
)
forget_cached_models()
shutil.rmtree(catalog_cache, ignore_errors=True)


def save_claude_catalog(models):
    settings = cfg.read_settings()
    settings.setdefault('model', {}).setdefault('catalog', {})['claude'] = models
    return settings


# Part 2: a remembered catalog must NOT hide the app's default list.
# The scene as it was: a long-running machine whose `settings.json` still holds that day's live
# list (no Fable yet). Before this fix, that list was ALL the owner ever saw.
old_machine = save_claude_catalog(['opus', 'sonnet', 'haiku', 'claude-opus-4-1-20250805'])
old_machine['model']['anthropic_api_key'] = ''
cfg.write_settings(old_machine)

real_fetch = main._fetch_provider_models


async def no_live_source(provider, model_cfg):
    return None  # no API key and no readable CLI: the very last net


try:
    main._fetch_provider_models = no_live_source
    main._PROV_MODELS_CACHE.clear()
    shown = asyncio.run(main.provider_models_index('anthropic-cli', refresh=True))['models']
finally:
    main._fetch_provider_models = real_fetch
    main._PROV_MODELS_CACHE.clear()

check(
    "CANARY: a list remembered long ago still does NOT hide the app's new models",
    {'fable', 'claude-fable-5-1'} <= set(shown),
    shown,
)
check(
    'and the old model of the remembered list stays, nothing of anyone is deleted',
    'claude-opus-4-1-20250805' in shown,
)
check('no entry repeats', len(shown) == len(set(shown)))
check('the Claude Code plan never ends up with 0 models', len(shown) > 0)

# Part 3: an alias turns into the NEWEST release of its line.
# The order is shuffled on purpose, old releases first, the way a long-running settings.json has it.
cfg.write_settings(
    save_claude_catalog(
        [
            'fable',
            'opus',
            'claude-fable-5',
            'claude-opus-4-1-20250805',
            'claude-fable-5-1',
            'claude-opus-5',
        ]
    )
)
api_model = main._claude_api_model
check(
    "CANARY: 'fable' becomes Fable 5.1, not the 5 that comes first in the list",
    api_model('fable') == 'claude-fable-5-1',
    api_model('fable'),
)
check("'opus' also takes the newest release", api_model('opus') == 'claude-opus-5')
check('a full id is kept as is', api_model('claude-opus-4-8') == 'claude-opus-4-8')
check(
    'a line missing from the catalog comes back unchanged, no other name is guessed',
    api_model('haiku') == 'haiku' and api_model('') == '',
)

# Part 4: thinking depth on the 5 line is adaptive, never budget_tokens.
# Sending `budget_tokens` to Opus 5 / Sonnet 5 earns a 400 and breaks the whole chat turn behind a
# vague error. Matching is by substring, so "claude-opus-5" does not catch "opus-4-8".
for model in ('claude-fable-5-1', 'claude-opus-5', 'claude-sonnet-5', 'claude-opus-4-8'):
    params = engine._anthropic_reasoning(model, 'high')
    check(
        f'{model}: adaptive thinking, không có budget_tokens',
        params.get('thinking', {}).get('type') == 'adaptive' and 'budget_tokens' not in str(params),
        params,
    )
legacy = engine._anthropic_reasoning('claude-haiku-4-5', 'high')
check(
    'CANARY: an older model still goes the budget_tokens way',
    legacy.get('thinking', {}).get('type') == 'enabled',
)

# Part 5: prices per RELEASE, not one figure for the whole line.
# One figure overstates an Opus 5 user's cost three times (15$ instead of 5$) and understates a
# Fable user's three times. The figure still shows up normally, it is just wrong.
prices = up.load_prices()
check(
    'Fable has its own price and costs MORE than Opus 5',
    prices['claude-fable']['in'] > prices['claude-opus-5']['in'],
)
check(
    'Opus 5 is cheaper than the old 15$ of the Opus line',
    prices['claude-opus-5']['in'] < prices['claude-opus']['in'],
)
check(
    'the LONGEST prefix wins, so Fable 5.1 lands on its own row',
    up._khoa_gia('claude-fable-5-1', prices) == 'claude-fable-5-1',
)
fable_in, opus_in, sonnet_in = (
    main._gia_input_1m(model, {})[0]
    for model in ('claude-fable-5-1', 'claude-opus-5', 'claude-sonnet-5')
)
check('the quick conversion table is split per release too', fable_in > opus_in > sonnet_in)

# Part 6: the Settings model box is filled live, no longer three hard-coded choices.
# Setting `select.value` to a value with no option silently falls back to "", so opening Settings
# and pressing Save quietly reset the running model to Default.
app_js = (ROOT / 'dashboard' / 'app.js').read_text(encoding='utf-8')
index_html = (ROOT / 'dashboard' / 'index.html').read_text(encoding='utf-8')
check(
    'the Claude model box in Settings asks the server for the list',
    'loadClaudeModels' in app_js and 'provider=anthropic-cli' in app_js,
)
check(
    'CANARY: the three hard-coded models are gone from the HTML',
    not any(
        option in index_html for option in ('<option value="sonnet">', '<option value="opus">')
    ),
)
check(
    'the running model is always in the box, even when the server does not return it',
    'idList.indexOf(current) < 0' in app_js,
)

# Part 7: the SAME kind of bug at other providers, filtering models by an allow list of names.
# Fable 5.1 vanished because Naota kept a list of "allowed" models and let it age. OpenAI and Gemini
# had the same shape in their live list filters: only names starting with `gpt/o1/o3/o4/chatgpt`,
# and only names starting with `gemini`. A provider opening a line with another name meant that line
# never showed, with no error and no sign. Now the filter works the other way round: it drops by
# PURPOSE (embeddings, voice, images), kinds whose names have not changed in years.
OPENAI_CHAT = {'gpt-5.2', 'o3', 'o4-mini', 'chatgpt-4o-latest'}
OPENAI_OTHER = {
    'text-embedding-3-large',
    'whisper-1',
    'gpt-4o-mini-tts',
    'dall-e-3',
    'omni-moderation-latest',
    'gpt-image-1',
    'gpt-4o-audio-preview',
    'gpt-4o-realtime-preview',
    'gpt-4o-transcribe',
    'sora-2',
    'davinci-002',
}
openai_listing = [
    'gpt-5.2',
    'o3',
    'o4-mini',
    'o5-preview',
    'chatgpt-4o-latest',
    *sorted(OPENAI_OTHER),
]
openai_kept = main._loc_model_chat(openai_listing, main._OPENAI_KHONG_CHAT)
check(
    'CANARY: an OpenAI line with an unfamiliar name still reaches the owner',
    'o5-preview' in openai_kept,
    openai_kept,
)
check('the familiar chat models are all still there', OPENAI_CHAT <= set(openai_kept), openai_kept)
check('models that cannot chat are all dropped', not OPENAI_OTHER & set(openai_kept), openai_kept)

GOOGLE_OTHER = {
    'text-embedding-004',
    'aqa',
    'imagen-4.0',
    'veo-3.0',
    'gemini-2.5-flash-preview-tts',
}
google_listing = [
    'gemini-3-pro',
    'gemini-2.5-flash',
    'gemma-3-27b-it',
    'learnlm-2.0-flash',
    *sorted(GOOGLE_OTHER),
]
google_kept = set(main._loc_model_chat(google_listing, main._GEMINI_KHONG_CHAT))
check(
    "CANARY: a Google line not named 'gemini' still reaches the owner",
    {'gemma-3-27b-it', 'learnlm-2.0-flash'} <= google_kept,
    sorted(google_kept),
)
check(
    'the Gemini line is still there',
    {'gemini-3-pro', 'gemini-2.5-flash'} <= google_kept,
    sorted(google_kept),
)
check('things that cannot chat are dropped', not GOOGLE_OTHER & google_kept, sorted(google_kept))

main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    "CANARY: the OpenAI 'allowed' prefix list is gone",
    '("gpt", "o1", "o3", "o4", "chatgpt")' not in main_source,
)
check(
    "CANARY: no rule left that a name must start with 'gemini'",
    'i.startswith("gemini")' not in main_source,
)

print()
if failed:
    print(f'{len(failed)} test HỎNG: ' + ', '.join(failed))
    sys.exit(1)
print('Tất cả test model_moi đã qua.')
