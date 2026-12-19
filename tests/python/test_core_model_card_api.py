"""Model row of the Naota Core card and the pin it shares with the Core chat model bar.

    python tests/run.py core_model_card_api

Offline, no model is called. What is covered:
- GET /naota-core/model with nothing pinned reports the main model it follows; the `run_*`
  fields name what the next Core turn will actually use.
- POST /naota-core/model pins Naota Core as a whole, through the same `core_provider/core_model`
  pair the Core chat model bar writes. An empty provider clears the pin, an unknown one gets 400.
- A pin set on either side (card or chat bar) shows up on the other.
- A pin that cannot run (missing key) is flagged and the main model is reported as running.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-core-card-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

failures = []


def check(label, passed, detail=''):
    note = f'  [{str(detail)[:300]}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


import config as cfgmod  # noqa: E402
import naota_core  # noqa: E402
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

if os.environ['NAOTA_STATE_DIR'] not in str(cfgmod.STATE_DIR):
    print(f'FAIL state dir is not the temp dir: {cfgmod.STATE_DIR}. STOP.')
    sys.exit(1)

cfgmod.update_settings(
    {
        'model': {
            'main': {'provider': 'anthropic-cli', 'model': 'opus'},
            'groq_api_key': 'gsk_test',
            'core_provider': '',
            'core_model': '',
        }
    }
)


def model_settings():
    return cfgmod.read_settings().get('model', {})


def card_view():
    return client.get('/naota-core/model').json()


def pin_from_card(provider, model):
    return client.post('/naota-core/model', data={'provider': provider, 'model': model})


def chat_bar_meta():
    return client.get(f'/sessions/{core_session}/meta').json()


def save_core_agent(**fields):
    form = {'slug': 'naota-core', 'name': 'Naota Core', 'role': 'r', 'prompt': 'p'}
    form.update(fields)
    form['brain'] = str(agent_brain)
    return client.post('/agents', data=form)


client = TestClient(main.app, base_url='http://127.0.0.1:8080')
store = main.get_store()
core_session = store.create_session(brain='brain', channel=naota_core.CHANNEL)

# 1. Nothing pinned yet: the card mirrors the main model.
view = card_view()
check(
    'no pin: the card follows the main model and names it',
    view.get('pinned') is False
    and view.get('main_provider') == 'anthropic-cli'
    and view.get('main_model') == 'opus',
    view,
)
check(
    'no pin: what runs is the main model',
    (view.get('run_provider'), view.get('run_model')) == ('anthropic-cli', 'opus'),
    view,
)

# 2. Pin from the card, then look at every place that should see it.
resp = pin_from_card('groq', 'qwen3-32b')
body = resp.json()
check(
    'pinning from the card answers with the new view',
    resp.status_code == 200
    and body.get('ok')
    and body.get('pinned') is True
    and body.get('pinned_provider') == 'groq'
    and body.get('pinned_model') == 'qwen3-32b'
    and body.get('pin_ok') is True,
    body,
)
settings = model_settings()
check(
    '...writes the one Core pin',
    settings.get('core_provider') == 'groq' and settings.get('core_model') == 'qwen3-32b',
    settings,
)
provider, _, _, model = main._chat_provider_for_session(
    model_settings(), store.get_session(core_session)
)
check(
    '...and a Core chat runs on it',
    (provider, model) == ('groq', 'qwen3-32b'),
    (provider, model),
)
meta = chat_bar_meta()
check(
    '...and the Core chat model bar shows it',
    meta.get('pinned_provider') == 'groq' and meta.get('pin_ok') is True,
    meta,
)
main_entry = model_settings().get('main')
check(
    'the main model is left alone',
    (main_entry or {}).get('provider') == 'anthropic-cli',
    main_entry,
)

# 3. The other direction: pin from the Core chat bar, read it on the card.
client.post(
    f'/sessions/{core_session}/model', data={'provider': 'anthropic-cli', 'model': 'sonnet'}
)
view = card_view()
check(
    'a pin set from the Core chat shows on the card',
    view.get('pinned_provider') == 'anthropic-cli'
    and view.get('pinned_model') == 'sonnet'
    and view.get('run_model') == 'sonnet',
    view,
)

# 4. Clearing and refusing.
body = pin_from_card('', 'whatever').json()
settings = model_settings()
check(
    'empty provider: follow the main model again',
    body.get('ok')
    and body.get('pinned') is False
    and not settings.get('core_provider')
    and not settings.get('core_model'),
    (body, settings),
)
check('...and the Core chat model bar follows too', not chat_bar_meta().get('pinned_provider'))

resp = pin_from_card('no-such-brain', 'x')
check(
    'an unknown provider is refused and nothing changes',
    resp.status_code == 400 and not model_settings().get('core_provider'),
    resp.text,
)

# 5. A pin whose provider has no key cannot run, so the main model stands in.
cfgmod.update_settings({'model': {'core_provider': 'openrouter', 'core_model': 'x/y'}})
view = card_view()
check(
    'a pin with no key says it cannot run and shows the main model running',
    view.get('pinned') is True
    and view.get('pin_ok') is False
    and view.get('run_provider') == 'anthropic-cli',
    view,
)
cfgmod.update_settings({'model': {'core_provider': '', 'core_model': ''}})

main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
single_writer = '{"model": {"core_provider": chosen_provider, "core_model": chosen_model}}'
check(
    'one writer of the Core pin',
    main_source.count(single_writer) == 1 and main_source.count('await _set_core_pin(') == 3,
)

# 6. The Core card opens the regular agent editor; its Model field saves the same pin.
agent_brain = Path(tempfile.mkdtemp(prefix='core-card-brain-'))
(agent_brain / 'agents').mkdir()
resp = save_core_agent(model='qwen3-32b', model_provider='groq', reasoning='high')
settings = model_settings()
check(
    'saving the agent form pins Naota Core',
    resp.status_code == 200
    and settings.get('core_provider') == 'groq'
    and settings.get('core_model') == 'qwen3-32b'
    and settings.get('core_reasoning') == 'high',
    (resp.text, settings),
)
form = client.get('/agents/get', params={'slug': 'naota-core', 'brain': str(agent_brain)}).json()
check(
    '...and the form reads it back',
    form.get('model') == 'qwen3-32b'
    and form.get('model_provider') == 'groq'
    and form.get('reasoning') == 'high',
    form,
)
save_core_agent(model='', model_provider='')
settings = model_settings()
check('Default in the form = follow the main model', not settings.get('core_provider'), settings)

banned_dashes = [chr(0x2014), chr(0x2013)]
this_file = Path(__file__)
text = this_file.read_text(encoding='utf-8')
check(f'no em or en dash in {this_file.name}', not any(ch in text for ch in banned_dashes))

print()
if failures:
    raise SystemExit(f'FAIL {len(failures)}: ' + '; '.join(failures[:6]))
print('ALL PASS')
