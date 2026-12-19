"""Each agent can pick its own ChatGPT Live voice. Runs on isolated state and never reaches a
provider or the network.

    python tests/run.py agent_call_voice

The public fixture is Milo from the made-up ABC Company.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import os
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-agent-voice-state-')
os.environ['BRAINS_DIR'] = tempfile.mkdtemp(prefix='naota-agent-voice-brains-')

import main  # noqa: E402
import voice_live  # noqa: E402,F401

PROMPT = 'Respond within your specialist role.'


def check(label, value):
    assert value, label
    print(f'ok  {label}')


main._brain_root('brain')
agents_dir = main._agents_dir('brain')
agents_dir.mkdir(parents=True, exist_ok=True)
MILO_FILE = agents_dir / 'milo-adviser.md'


def write_agent(path, name, role, voice):
    header = f'---\nname: {name}\nrole: {role}\nchatgpt_voice: {voice}\n---\n'
    path.write_text(header + PROMPT + '\n', encoding='utf-8')


write_agent(MILO_FILE, 'Milo', 'AI adviser at ABC Company', 'maple')
write_agent(agents_dir / 'nora-support.md', 'Nora', 'AI assistant at ABC Company', 'breeze')
store = main.get_store()
BRAIN_KEY = main._brain_key('brain')


def agent_session(agent_slug):
    return store.create_session(brain=BRAIN_KEY, engine='cli', channel=f'agent:{agent_slug}')


milo_session = agent_session('milo-adviser')
nora_session = agent_session('nora-support')
plain_session = store.get_or_create(None, brain=BRAIN_KEY, engine='test', model='test')
settings = {'voice': {'live_provider': 'chatgpt', 'chatgpt_voice': 'juniper'}, 'model': {}}


def settings_for(session_id, base=settings):
    return main._voice_partner_settings(base, session_id, 'brain')


def voice_of(session_id):
    return settings_for(session_id)['voice']['chatgpt_voice']


milo_settings = settings_for(milo_session)
nora_settings = settings_for(nora_session)
check('Milo receives Maple', milo_settings['voice']['chatgpt_voice'] == 'maple')
check('Nora receives Breeze', nora_settings['voice']['chatgpt_voice'] == 'breeze')
check('Global setting unchanged', settings['voice']['chatgpt_voice'] == 'juniper')
check('Normal Naota chat uses global voice', settings_for(plain_session) is settings)
check('Unknown session does not override voice', settings_for('') is settings)
api_settings = {
    'voice': {'live_provider': 'openai', 'live_voice': 'cedar', 'chatgpt_voice': 'juniper'}
}
check('API Live provider does not change', settings_for(milo_session, api_settings) is api_settings)

tampered = MILO_FILE.read_text(encoding='utf-8')
MILO_FILE.write_text(
    tampered.replace('chatgpt_voice: maple', 'chatgpt_voice: unsafe-voice'), encoding='utf-8'
)
check('Unknown stored voice falls back safely', settings_for(milo_session) is settings)

# Every agent field except the voice, as the form would post them for Milo.
MILO_FORM = {
    'name': 'Milo',
    'role': 'AI adviser at ABC Company',
    'skills': '',
    'model': '',
    'prompt': PROMPT,
    'brain': 'brain',
    'model_provider': '',
}
UNSET_FIELDS = (
    'group',
    'avatar_shape',
    'avatar_palette',
    'avatar_color',
    'avatar_eye',
    'avatar_eye_color',
    'avatar_eye_size',
    'avatar_image',
    'tags',
    'reasoning',
)


def save_voice(choice, agent_slug='milo-adviser'):
    """Go through the real agent API handler; the caller then reads the YAML frontmatter."""
    unset = dict.fromkeys(UNSET_FIELDS)
    call = main.save_agent(**MILO_FORM, slug=agent_slug, **unset, chatgpt_voice=choice)
    return asyncio.run(call)


def stored_voice():
    return main._read_md(MILO_FILE)[0].get('chatgpt_voice')


accepted = save_voice('maple')
check(
    'Save endpoint accepts an allowed voice',
    isinstance(accepted, dict) and accepted.get('ok') is True,
)
check('Voice persisted in agent frontmatter', stored_voice() == 'maple')
check('Saved voice used on next call', voice_of(milo_session) == 'maple')
refused = save_voice('not-a-real-voice')
check('Unsupported voice rejected', getattr(refused, 'status_code', None) == 400)
check('Rejected value did not overwrite saved voice', stored_voice() == 'maple')
cleared = save_voice('')
check('Explicit default clears override', cleared.get('ok') is True and stored_voice() == '')
check('Cleared voice returns to global default', settings_for(milo_session) is settings)
print('all ok')
