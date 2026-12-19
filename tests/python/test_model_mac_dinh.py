"""A "default" model must always say WHICH model it is, never a bare "default".

    python tests/run.py model_mac_dinh

When the server knows what a card runs with no model picked, the Models page and the chat model
chip show "mặc định (model name)". That name has to come from the very place the engine falls back
to when the model is empty, so this test keeps the two in step: the `engine.DEFAULT_MODELS` table
and the fallback values written inside the engine functions.
"""

from _paths import ROOT, SERVER  # noqa: E402

import json
import os
import re
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-macdinh-'))

import engine  # noqa: E402
import main  # noqa: E402

failed = []


def check(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(f'{"ok   " if passed else "FAIL "}{label}{note}')
    if not passed:
        failed.append(label)


ENGINE_TEXT = (SERVER / 'engine.py').read_text(encoding='utf-8')
# These providers fall back to a named constant rather than a quoted literal.
CONSTANT_FALLBACK = {'groq': 'GROQ_DEFAULT_MODEL', 'deepseek': 'DEEPSEEK_DEFAULT_MODEL'}
# Codex HTTP paths fall back to these, though no Models card shows them.
CODEX_ONLY = {'gpt-5.5', 'gpt-5-codex'}


def fallback_spellings(provider, model):
    constant = CONSTANT_FALLBACK.get(provider)
    if constant:
        return [f'model or {constant}']
    # engine.py may quote the literal either way.
    return [f'model or {quote}{model}{quote}' for quote in ('"', "'")]


# Part 1: the defaults table agrees with the engine's own fallbacks.
for provider, model in engine.DEFAULT_MODELS.items():
    spellings = fallback_spellings(provider, model)
    check(
        f"{provider}: engine chạy đúng '{model}' khi model để trống",
        any(spelling in ENGINE_TEXT for spelling in spellings),
        spellings[0],
    )
written = {value for _quote, value in re.findall(r'model or (["\'])([^"\']+)\1', ENGINE_TEXT)}
allowed = set(engine.DEFAULT_MODELS.values()) | CODEX_ONLY
check(
    'the engine has no fallback value outside the table',
    written <= allowed,
    str(sorted(written - allowed)),
)

# Part 2: the default name of each card.
fake_home = Path(tempfile.mkdtemp(prefix='naota-macdinh-home-'))
os.environ['HOME'] = str(fake_home)
for variable in ('CODEX_HOME', 'GROK_HOME', 'CLAUDE_CONFIG_DIR'):
    os.environ.pop(variable, None)


def default_name(settings, provider):
    return main._default_model_name(settings, provider)


real_read_settings = main.cfgmod.read_settings
main.cfgmod.read_settings = lambda: {
    'model': {'catalog': {'openai-oauth': ['gpt-5.6-luna', 'gpt-5.6']}}
}
try:
    check('Groq: the default model name', default_name({}, 'groq') == engine.GROQ_DEFAULT_MODEL)
    check(
        'OpenRouter follows the model set in the old settings',
        default_name({'openrouter_model': 'x/y'}, 'openrouter') == 'x/y',
    )
    check(
        'ChatGPT: the model Naota hands Codex when none is set',
        default_name({}, 'openai-oauth') == 'gpt-5.6-luna',
    )
    check(
        'Claude Code: the Claude model that was set',
        default_name({'claude_model': 'opus'}, 'anthropic-cli') == 'opus',
    )
    claude_dir = fake_home / '.claude'
    claude_dir.mkdir()
    (claude_dir / 'settings.json').write_text(json.dumps({'model': 'sonnet'}), encoding='utf-8')
    check(
        'Claude Code: chưa đặt thì đọc settings.json của Claude',
        default_name({}, 'anthropic-cli') == 'sonnet',
    )
    grok_dir = fake_home / '.grok'
    grok_dir.mkdir()
    (grok_dir / 'config.toml').write_text('[models]\ndefault = "grok-5"\n', encoding='utf-8')
    check('Grok: đọc models.default trong config.toml', default_name({}, 'grok-cli') == 'grok-5')
    check(
        "a provider whose default cannot be known stays empty (the page shows a bare 'mặc định')",
        default_name({}, 'antigravity-cli') == '',
    )
    cards = [{'id': 'groq', 'configured': True}, {'id': 'antigravity-cli', 'configured': True}]
    defaults = main._routing_view({}, cards).get('defaults', {})
    check(
        'the Models page receives the table of default names',
        defaults.get('groq') == engine.GROQ_DEFAULT_MODEL and 'antigravity-cli' not in defaults,
    )
finally:
    main.cfgmod.read_settings = real_read_settings


# Part 3: the dashboard.
def dashboard(name):
    return (ROOT / 'dashboard' / name).read_text(encoding='utf-8')


CONSOLE = dashboard('console.js')
PICKER = dashboard('model-picker.js')
VI = json.loads(dashboard('i18n/vi.json'))
EN = json.loads(dashboard('i18n/en.json'))

plain_default_calls = re.findall(r't\([\'"]models\.mp_default[\'"]\)', CONSOLE)
check(
    'the Models page names the default model on the chip, the list and the background job card',
    'MODEL_DEFAULTS = R.defaults || {};' in CONSOLE
    and CONSOLE.count('defName(') >= 7
    # the bare "default" text is only reached through defName, never as a loose fallback
    and len(plain_default_calls) == 1
    and re.search(r't\([\'"]models\.mp_default[\'"]\)\)', CONSOLE) is None,
)
check(
    'the chat chip names the default model when it is known',
    all(
        part in PICKER
        for part in ('settings.defaults[choice.provider]', 'defaultModelText(choice.provider)')
    ),
)
PLAN_CLI_DEFAULT = r'PLAN_CLI\.indexOf\(\w+\) >= 0\s*\?\s*t\([\'"]models\.mp_default_cli[\'"]\)'
check(
    'a plan card with no model says the CLI picks one by plan',
    re.search(PLAN_CLI_DEFAULT, CONSOLE) is not None
    and all(bool(table.get('models.mp_default_cli')) for table in (VI, EN)),
)
check(
    "the text 'mặc định ({m})' exists in both languages",
    (VI.get('models.mp_default_is'), EN.get('models.mp_default_is'))
    == ('mặc định ({m})', 'default ({m})'),
)
account_hint = VI.get('models.pacct_label_ph', '')
check(
    "the account name hint is a plan name, not 'Gói của vợ'",
    'Gói Pro 2' in account_hint and 'vợ' not in account_hint,
)

print()
if failed:
    print('FAILED: ' + ', '.join(failed))
    sys.exit(1)
print('All passed')
