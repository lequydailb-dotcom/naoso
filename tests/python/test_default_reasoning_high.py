"""Reasoning defaults to "high" everywhere, and settings still holding the old "off" are raised once.

    python tests/run.py default_reasoning_high     (no network)

Anyone who never opened the setting used to get "off" and weak answers. So every default level
is now "high", the "off" that the old default left in existing settings is lifted a single time,
and background work shares the same default.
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

failures = []


def check(label, passed, detail=None):
    suffix = '' if passed or detail is None else f'  {detail}'
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


# Part 1: the defaults.
check('the default level is high', mr.DEFAULT_LEVEL == 'high')
check(
    'a fresh install starts the main chat at high',
    cfgmod._DEFAULT['model']['reasoning'] == 'high',
)
check(
    'missing or unknown level reads as the default',
    all(mr.level_or_default(value) == 'high' for value in (None, '', 'x')),
)
check(
    'an explicit level is kept, off included',
    mr.level_or_default('off') == 'off' and mr.level_or_default('low') == 'low',
)

routing = {'order': ['groq'], 'defaults': {}}
check(
    'a card with no starting config runs at high',
    mr.default_profile(routing, 'groq')['reasoning'] == 'high',
)
check('a card never edited runs at high', mr.profile(routing, 'openai')['reasoning'] == 'high')
check(
    'the background model with no level runs at high',
    mr.background_spec({})['reasoning'] == 'high',
)
mr.set_profile(routing, 'groq', reasoning='off')
check('off picked on the Models page stays off', mr.profile(routing, 'groq')['reasoning'] == 'off')

# Part 2: the one-time raise of settings written under the old default.
LEGACY_SETTINGS = {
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
raised = copy.deepcopy(LEGACY_SETTINGS)
check('the raise reports a change', mr.raise_default_reasoning(raised) is True)
profiles = raised['profiles']
check('main chat off -> high', raised['reasoning'] == 'high')
check('card off -> high', profiles['anthropic-cli']['reasoning'] == 'high')
check('card with no level -> high', profiles['openai']['reasoning'] == 'high')
check('a card set to low keeps low', profiles['groq']['reasoning'] == 'low')
check('starting config off -> high', raised['defaults']['gemini']['reasoning'] == 'high')
check('background off -> high', raised['auxiliary']['reasoning'] == 'high')
check('Naota Core off -> high', raised['core_reasoning'] == 'high')
check(
    'a pin chosen inside one assistant chat is left alone',
    raised['agent_chats']['brain|lan']['reasoning'] == 'off',
)
check(
    'the raise records that it ran',
    raised.get('reasoning_default_version') == mr.REASONING_DEFAULT_VERSION,
)

# The owner turns things off again after the raise; a second run must respect that.
raised['reasoning'] = 'off'
profiles['anthropic-cli']['reasoning'] = 'off'
check('it runs only once', mr.raise_default_reasoning(raised) is False)
check(
    'off chosen after the raise stays off',
    raised['reasoning'] == 'off' and profiles['anthropic-cli']['reasoning'] == 'off',
)

# Part 3: hooked into the server and the dashboard.
main_source = (ROOT / 'server/main.py').read_text(encoding='utf-8')
check('startup runs the one-time raise', 'model_routing.raise_default_reasoning(' in main_source)
check(
    'assistants default to the same level',
    'AGENT_REASONING_DEFAULT = model_routing.DEFAULT_LEVEL' in main_source,
)
check(
    "every provider's starting config uses the default level",
    '"reasoning": model_routing.DEFAULT_LEVEL}' in main_source,
)
DASHBOARD_FALLBACKS = {
    'dashboard/model-picker.js': "settings.reasoning = model.reasoning || 'high'",
    'dashboard/console.js': (
        "const prof = (key) => (R.profiles || {})[key] || { model: '', reasoning: 'high' };"
    ),
    'dashboard/studio.js': "const current = (agent && agent.reasoning) || 'high';",
}
for rel_path, snippet in DASHBOARD_FALLBACKS.items():
    source = (ROOT / rel_path).read_text(encoding='utf-8')
    check(f'{rel_path} falls back to high', snippet in source)

print()
if failures:
    print(f'FAIL {len(failures)} test: ' + ', '.join(failures))
    sys.exit(1)
print('ALL PASS')
