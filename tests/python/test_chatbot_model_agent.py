"""A chatbot runs on EXACTLY the model its Agent has picked.

    python tests/run.py chatbot_model_agent      (offline)

The request: when a model is picked for a chatbot, the bot should use it by
default when talking to the outside world. It did not: a dedicated bot borrowed
the Agent's PROMPT (build_bot_prompt) but always took the MAIN model, so after
choosing a model for the assistant and switching the bot on, it quietly ran an
entirely different model with nothing to show for it.

The agreed behaviour, with the same fallback rules as pinning a web session or a
Telegram channel:
  - the Agent has a model -> the bot runs that model;
  - the Agent is on "Mặc định" -> the bot follows the main model (no change for
    existing users);
  - an older Agent that stored only the model name (no model_provider) -> the
    provider is inferred from the name;
  - the provider was removed or its key deleted -> fall back to the main model
    rather than leave the bot silent in front of a customer.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-botmodel-'))
# A brain just for this test: BRAINS_DIR defaults to the repo's real `brains/`,
# and without this the test would scatter agent files into the user's brain.
os.environ.setdefault('BRAINS_DIR', tempfile.mkdtemp(prefix='naota-botbrain-'))
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import config as cfgmod  # noqa: E402
import main  # noqa: E402

_failed_names = []


def check(name, cond, detail='') -> None:
    note = ('  [' + str(detail) + ']') if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        _failed_names.append(name)


def save_model_settings(main_provider='anthropic-cli', main_model='sonnet', **extra):
    """Store the main model (plus any extra model keys) and return the model settings."""
    settings = cfgmod.read_settings()
    settings['model']['main'] = {'provider': main_provider, 'model': main_model}
    settings['model'].update(extra)
    cfgmod.write_settings(settings)
    return cfgmod.read_settings()['model']


BRAIN = 'brain'
AGENTS_DIR = main._agents_dir(BRAIN)
AGENTS_DIR.mkdir(parents=True, exist_ok=True)


def write_agent(slug, model=None, provider=None) -> None:
    lines = ['---', 'name: ' + slug, 'role: bán hàng']
    if model is not None:
        lines.append('model: ' + model)
    if provider is not None:
        lines.append('model_provider: ' + provider)
    lines += ['---', '', 'Thân prompt.']
    (AGENTS_DIR / f'{slug}.md').write_text('\n'.join(lines), encoding='utf-8')


def bot_using(agent_slug, brain=BRAIN):
    return {
        'id': 'b1',
        'slug': 'shop',
        'brain': brain,
        'agent': {'brain': brain, 'slug': agent_slug},
    }


def bot_route(model_settings, bot):
    """(provider, key, model) the bot's turn will run on."""
    provider, _kind, key, model = main._chat_provider_bot(model_settings, bot)
    return provider, key, model


# Case 1: the Agent picked a model, so the bot uses it.
write_agent('ag-codex', model='gpt-5.6-codex', provider='openai-oauth')
model_settings = save_model_settings('anthropic-cli', 'sonnet')
provider, _key, model = bot_route(model_settings, bot_using('ag-codex'))
check(
    'agent picked Codex -> the bot runs Codex, not the main model',
    provider == 'openai-oauth' and model == 'gpt-5.6-codex',
    (provider, model),
)
check('the main model is NOT touched', main._chat_provider(model_settings)[0] == 'anthropic-cli')

# Case 2: the Agent is on the default, so the bot follows the main model.
write_agent('ag-mac-dinh')
provider, _key, model = bot_route(model_settings, bot_using('ag-mac-dinh'))
check(
    'agent on Mặc định -> the bot follows the main model',
    (provider, model) == main._chat_provider(model_settings)[0::3],
    (provider, model),
)

# Case 3: an OLD Agent that stored only the model name.
write_agent('ag-cu', model='gpt-5.6-codex')
provider, _key, model = bot_route(model_settings, bot_using('ag-cu'))
check(
    'an old agent (no model_provider) still resolves the right provider',
    provider == 'openai-oauth' and model == 'gpt-5.6-codex',
    (provider, model),
)

# Case 4: an API provider without a key falls back instead of failing the turn.
write_agent('ag-or', model='meta-llama/llama-3-70b', provider='openrouter')
model_settings = save_model_settings('anthropic-cli', 'sonnet', openrouter_key='')
provider, _key, model = bot_route(model_settings, bot_using('ag-or'))
check(
    'agent points at an API provider with no key -> back to the main model',
    provider == 'anthropic-cli' and model == 'sonnet',
    (provider, model),
)
model_settings = save_model_settings('anthropic-cli', 'sonnet', openrouter_key='sk-test')
provider, key, model = bot_route(model_settings, bot_using('ag-or'))
check(
    'once the key is in, the bot runs on that provider',
    provider == 'openrouter' and model == 'meta-llama/llama-3-70b' and key == 'sk-test',
    (provider, model, key),
)

# Case 5: the Agent was deleted, or the bot has no Agent: main model.
for label, bot in (
    ('a deleted agent -> the bot still answers on the main model', bot_using('khong-ton-tai')),
    ('a bot with no agent -> main model', {'id': 'b2', 'brain': BRAIN}),
):
    provider, _key, model = bot_route(model_settings, bot)
    check(label, provider == 'anthropic-cli' and model == 'sonnet', (provider, model))

# Case 6, CANARY: a bot's turn must go through _chat_provider_bot.
main_src = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
check(
    'CANARY: _tg_answer uses _chat_provider_bot for a dedicated bot',
    'if bot:\n        prov, kind, api_key, api_model = _chat_provider_bot(mcfg, bot)' in main_src,
)
check(
    'CANARY: the old branch that took the main model for a bot is gone',
    '(_chat_provider(mcfg) if bot' not in main_src,
)

# Case 7: the Chatbot page card must show which model the bot is on. A change in
# behaviour that nobody can see would leave the owner unable to tell whether the
# bot followed the Agent's model, the kind of silent failure this repo guards.
check(
    'CANARY: /chatbots also returns agent_model for the card',
    'card["agent_model"] = _model_cua_agent(' in main_src,
)

print()
if _failed_names:
    print('THAT BAI ' + str(len(_failed_names)) + ': ' + ', '.join(_failed_names))
    sys.exit(1)
print('OK - test_chatbot_model_agent: tat ca pass')
