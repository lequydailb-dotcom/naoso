"""Default reasoning level is "high" everywhere, and old "off" defaults are raised once.

    python tests/run.py default_reasoning_high     (no network)

Every default reasoning level is "high": people who never opened the setting got "off" and poor answers. Also
raises the "off" that existing settings already hold (left there by the old default) and
gives background work the same default.
"""

from _paths import ROOT  # noqa: E402  - before any tempfile use (see _paths.py)
import copy
import sys

import config as cfgmod
import model_routing as mr

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

_fails = []


def check(name, cond, extra=None):
    print(('ok   ' if cond else 'FAIL ') + name + ('' if cond or extra is None else f'  {extra}'))
    if not cond:
        _fails.append(name)


# ---------------------------------------------------------------- 1. Defaults
check('the default level is high', mr.DEFAULT_LEVEL == 'high')
check(
    'a fresh install starts the main chat at high', cfgmod._DEFAULT['model']['reasoning'] == 'high'
)
check(
    'missing or unknown level reads as the default',
    mr.level_or_default(None) == 'high'
    and mr.level_or_default('') == 'high'
    and mr.level_or_default('x') == 'high',
)
check(
    'an explicit level is kept, off included',
    mr.level_or_default('off') == 'off' and mr.level_or_default('low') == 'low',
)

m = {'order': ['groq'], 'defaults': {}}
check(
    'a card with no starting config runs at high',
    mr.default_profile(m, 'groq')['reasoning'] == 'high',
)
check('a card never edited runs at high', mr.profile(m, 'openai')['reasoning'] == 'high')
check(
    'the background model with no level runs at high', mr.background_spec({})['reasoning'] == 'high'
)
mr.set_profile(m, 'groq', reasoning='off')
check('off picked on the Models page stays off', mr.profile(m, 'groq')['reasoning'] == 'off')

# ---------------------------------------------------------------- 2. One-time raise of old settings
old = {
    'reasoning': 'off',
    'core_reasoning': 'off',
    'profiles': {
        'anthropic-cli': {'model': '', 'reasoning': 'off'},
        'groq': {'model': 'x', 'reasoning': 'low'},
        'openai': {'model': 'y'},
    },
    'defaults': {'gemini': {'model': 'g', 'reasoning': 'off'}},
    'auxiliary': {'provider': 'anthropic-cli', 'model': '', 'reasoning': 'off'},
    'agent_chats': {'brain|lan': {'provider': '', 'model': '', 'reasoning': 'off'}},
}
m = copy.deepcopy(old)
changed = mr.raise_default_reasoning(m)
check('the raise reports a change', changed is True)
check('main chat off -> high', m['reasoning'] == 'high')
check('card off -> high', m['profiles']['anthropic-cli']['reasoning'] == 'high')
check('card with no level -> high', m['profiles']['openai']['reasoning'] == 'high')
check('a card set to low keeps low', m['profiles']['groq']['reasoning'] == 'low')
check('starting config off -> high', m['defaults']['gemini']['reasoning'] == 'high')
check('background off -> high', m['auxiliary']['reasoning'] == 'high')
check('Naota Core off -> high', m['core_reasoning'] == 'high')
check(
    'a pin chosen inside one assistant chat is left alone',
    m['agent_chats']['brain|lan']['reasoning'] == 'off',
)
check(
    'the raise records that it ran',
    m.get('reasoning_default_version') == mr.REASONING_DEFAULT_VERSION,
)

m['reasoning'] = 'off'
m['profiles']['anthropic-cli']['reasoning'] = 'off'
check('it runs only once', mr.raise_default_reasoning(m) is False)
check(
    'off chosen after the raise stays off',
    m['reasoning'] == 'off' and m['profiles']['anthropic-cli']['reasoning'] == 'off',
)

# ---------------------------------------------------------------- 3. Wired into the server and the dashboard
main_src = (ROOT / 'server/main.py').read_text(encoding='utf-8')
check('startup runs the one-time raise', 'model_routing.raise_default_reasoning(' in main_src)
check(
    'assistants default to the same level',
    'AGENT_REASONING_DEFAULT = model_routing.DEFAULT_LEVEL' in main_src,
)
check(
    "every provider's starting config uses the default level",
    '"reasoning": model_routing.DEFAULT_LEVEL}' in main_src,
)
for path, needle in (
    ('dashboard/model-picker.js', "settings.reasoning = model.reasoning || 'high'"),
    (
        'dashboard/console.js',
        "const prof = (key) => (R.profiles || {})[key] || { model: '', reasoning: 'high' };",
    ),
    ('dashboard/studio.js', "const current = (agent && agent.reasoning) || 'high';"),
):
    check(f'{path} falls back to high', needle in (ROOT / path).read_text(encoding='utf-8'))

print()
if _fails:
    print(f'FAIL {len(_fails)} test: ' + ', '.join(_fails))
    sys.exit(1)
print('ALL PASS')
