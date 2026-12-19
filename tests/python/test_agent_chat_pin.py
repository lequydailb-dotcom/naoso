"""Every assistant remembers its own chat model pin

    python tests/run.py agent_chat_pin      (no network, no model call)

Choosing a model inside a chat with an assistant turns that choice into the assistant's chat pin.
Background work stays on the model written in the assistant's settings, and a chat that never
made a choice of its own opens on the pin.

Scenarios, in order:

  1. With no choice anywhere, an assistant's chat runs the model from its settings.
  2. A choice made on the chip of one chat becomes the chat pin: a new chat and an old chat that
     never chose both open on it. The window that chose keeps its choice; windows never move one
     another.
  3. Background work (a Kanban job, a dedicated bot, the bot's thinking level) stays on the
     settings, and the assistant's file is never rewritten.
  4. Editing the assistant's settings moves background work but not chats sitting on the pin.
  5. "Follow the model set on the assistant" clears both the window's choice and the chat pin.
  6. The pin belongs to one assistant in one brain. A normal chat, a Naota Core chat and Naota
     Gate leave it alone, and deleting the assistant removes it. 6b repeats this for the thinking
     level pin.
  7. The chat meta tells the chip where its model comes from, and the chip's code and wording
     follow that.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import re
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-agent-chat-pin-')
BRAIN_DIR = Path(tempfile.mkdtemp(prefix='naota-agent-chat-pin-brain-')).resolve()
OTHER_BRAIN_DIR = Path(tempfile.mkdtemp(prefix='naota-agent-chat-pin-brain2-')).resolve()
LAN_PROFILE = '\n'.join(
    [
        '---',
        'name: Lan',
        'role: Bán hàng',
        'model: gpt-5.5',
        'model_provider: openai-oauth',
        'reasoning: high',
        '---',
        'Bạn là Lan.',
        '',
    ]
)
MINH_PROFILE = '---\nname: Minh\nrole: Kho\nreasoning: low\n---\nBạn là Minh.\n'
LAN_FILE = BRAIN_DIR / 'agents' / 'lan.md'


def write_profile(path, text):
    path.write_text(text, encoding='utf-8', newline='\n')


for brain_dir in (BRAIN_DIR, OTHER_BRAIN_DIR):
    (brain_dir / 'agents').mkdir()
    write_profile(brain_dir / 'agents' / 'lan.md', LAN_PROFILE)
write_profile(BRAIN_DIR / 'agents' / 'minh.md', MINH_PROFILE)

import main  # noqa: E402
import config as cfgmod  # noqa: E402
import naota_core  # noqa: E402
import model_routing  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

failed = []


def check(label, passed, detail=''):
    if passed:
        print('ok   ' + label)
        return
    print('FAIL ' + label + (f'  [{str(detail)[:400]}]' if detail else ''))
    failed.append(label)


CONNECTED = ['anthropic-cli', 'openai-oauth', 'groq']
main._routing_connected_ids = lambda cfg: list(CONNECTED)
START_MODEL_SETTINGS = {
    'main': {'provider': 'anthropic-cli', 'model': 'opus'},
    'reasoning': 'medium',
    'order': list(CONNECTED),
    'groq_api_key': 'gsk_test',
    'profiles': {
        'anthropic-cli': {'model': 'opus', 'reasoning': 'medium'},
        'openai-oauth': {'model': 'gpt-5.5', 'reasoning': 'xhigh'},
        'groq': {'model': 'qwen3-32b', 'reasoning': 'low'},
    },
}
cfgmod.update_settings({'model': json.loads(json.dumps(START_MODEL_SETTINGS))})
main._PIN_LIMITED.clear()
main._SIGNED_OUT.clear()

store = main.get_store()
client = TestClient(main.app, base_url='http://127.0.0.1:8080')
SAME_ORIGIN = {'origin': 'http://127.0.0.1:8080'}
BRAIN = str(BRAIN_DIR)
OTHER_BRAIN = str(OTHER_BRAIN_DIR)
GROQ_QWEN = ('groq', 'qwen3-32b')
CLAUDE_SONNET = ('anthropic-cli', 'sonnet')
LAN_BOT = {'agent': {'brain': BRAIN, 'slug': 'lan'}}


def model_settings():
    return cfgmod.read_settings()['model']


def session_row(session_id, brain):
    row = store.get_session(session_id) or {}
    return {**row, 'brain': row.get('brain') or brain}


def runs_on(session_id, brain=BRAIN):
    """(provider, model) for the next dashboard turn of a chat, decided as the chat turn does."""
    choice = main._chat_provider_for_session(model_settings(), session_row(session_id, brain))
    return choice[0], choice[3]


def thinking_level(session_id, brain=BRAIN):
    """Thinking level for the next dashboard turn of a chat, decided as the chat turn does."""
    row = session_row(session_id, brain)
    settings = model_settings()
    provider = main._chat_provider_for_session(settings, row)[0]
    return main._session_reasoning(settings, row, provider)


def choose_model(session_id, provider, model=''):
    return client.post(
        f'/sessions/{session_id}/model',
        data={'provider': provider, 'model': model},
        headers=SAME_ORIGIN,
    )


def choose_level(session_id, level, **extra):
    return client.post(
        f'/sessions/{session_id}/reasoning', data={'level': level, **extra}, headers=SAME_ORIGIN
    )


def chat_meta(session_id):
    return client.get(f'/sessions/{session_id}/meta').json()


def open_chat(slug='lan', brain=BRAIN):
    reply = client.post(
        '/sessions/new', data={'brain': brain, 'channel': f'agent:{slug}'}, headers=SAME_ORIGIN
    )
    return reply.json()['id']


def delete_lan():
    return client.post('/agents/delete', data={'slug': 'lan', 'brain': BRAIN}, headers=SAME_ORIGIN)


def chat_pin(slug='lan', brain=BRAIN):
    return model_routing.agent_chat_pin(model_settings(), main._agent_chat_key(brain, slug))


def pinned_level(slug='lan', brain=BRAIN):
    return main.model_routing.agent_chat_reasoning(
        model_settings(), main._agent_chat_key(brain, slug)
    )


def as_pin(pair):
    return {'provider': pair[0], 'model': pair[1]}


def job_spec_with_persona(slugs):
    """Ask main for Lan's job spec while only `slugs` count as having a persona."""
    real = main._agent_persona
    main._agent_persona = lambda root, slug, key=None: 'persona' if slug in slugs else ''
    try:
        return main._agent_job_spec(BRAIN, 'lan')
    finally:
        main._agent_persona = real


chats = {}


def no_pick_uses_settings():
    chats['untouched'] = open_chat()
    current = runs_on(chats['untouched'])
    check(
        "an assistant's chat with no pick runs the model in its settings",
        current == ('openai-oauth', 'gpt-5.5'),
        current,
    )
    info = chat_meta(chats['untouched'])
    check(
        "the chip is told it is the assistant's settings", info.get('pin_source') == 'agent', info
    )
    chats['minh'] = open_chat('minh')
    current = runs_on(chats['minh'])
    check(
        "an assistant on 'Default' follows the main model", current[0] == 'anthropic-cli', current
    )
    info = chat_meta(chats['minh'])
    check(
        '...and the chip says so',
        info.get('pin_source') == '' and not info.get('pinned_provider'),
        info,
    )


def pick_becomes_chat_pin():
    first = chats['first_pick'] = open_chat()
    reply = choose_model(first, *GROQ_QWEN)
    check(
        "picking a model in an assistant's chat is accepted with the assistant's scope",
        reply.status_code == 200 and reply.json().get('scope') == 'agent',
        reply.text,
    )
    current = runs_on(first)
    check('that window runs the pick', current == GROQ_QWEN, current)
    pin = chat_pin()
    check("the pick is kept as the assistant's chat pin", pin == as_pin(GROQ_QWEN), pin)
    info = chat_meta(first)
    check('the chip of that window shows its own pick', info.get('pin_source') == 'window', info)

    fresh = chats['fresh'] = open_chat()
    current = runs_on(fresh)
    check('a NEW chat with the assistant opens on its chat pin', current == GROQ_QWEN, current)
    info = chat_meta(fresh)
    check(
        '...and the chip names the chat pin',
        info.get('pin_source') == 'agent_chat' and info.get('pinned_provider') == 'groq',
        info,
    )
    current = runs_on(chats['untouched'])
    check('an OLD chat never picked in follows the chat pin too', current == GROQ_QWEN, current)

    chats['second_pick'] = open_chat()
    choose_model(chats['second_pick'], *CLAUDE_SONNET)
    pin = chat_pin()
    check('a later pick in another window moves the chat pin', pin == as_pin(CLAUDE_SONNET), pin)
    current = runs_on(first)
    check(
        'the first window keeps its own pick (windows never move each other)',
        current == GROQ_QWEN,
        current,
    )
    followers = (runs_on(fresh), runs_on(chats['untouched']))
    check(
        'chats with no pick of their own follow the latest chat pin',
        followers == (CLAUDE_SONNET, CLAUDE_SONNET),
        followers,
    )
    minh_turn, minh_pin = runs_on(chats['minh']), chat_pin('minh')
    check(
        "another assistant's chats are not touched",
        minh_turn[0] == 'anthropic-cli' and not minh_pin,
        (minh_turn, minh_pin),
    )
    elsewhere = open_chat('lan', OTHER_BRAIN)
    current = runs_on(elsewhere, OTHER_BRAIN)
    check(
        'the same assistant name in another brain keeps its own setting',
        current == ('openai-oauth', 'gpt-5.5') and not chat_pin('lan', OTHER_BRAIN),
        current,
    )


def background_keeps_settings():
    check(
        "the assistant's file is not rewritten by a pick in its chat",
        LAN_FILE.read_text(encoding='utf-8') == LAN_PROFILE,
    )
    spec = job_spec_with_persona(('lan', 'minh'))
    check(
        'a Kanban job, reminder or loop of the assistant runs the model in its settings',
        spec == {'provider': 'openai-oauth', 'model': 'gpt-5.5', 'reasoning': 'high'},
        spec,
    )
    bot_choice = main._chat_provider_bot(model_settings(), LAN_BOT)
    check(
        'a dedicated bot of the assistant runs the model in its settings',
        bot_choice[:1] == ('openai-oauth',) and bot_choice[3] == 'gpt-5.5',
        bot_choice,
    )
    check(
        "the bot thinks at the assistant's own level on that model",
        main._bot_turn_reasoning(model_settings(), 'openai-oauth', LAN_BOT) == 'high',
    )
    settings = model_settings()
    check(
        'the Models page is not touched: main model and usage order',
        settings['main']['provider'] == 'anthropic-cli' and settings['order'] == CONNECTED,
        settings,
    )


def settings_edit_moves_background_only():
    edited = LAN_PROFILE.replace(
        'model: gpt-5.5\nmodel_provider: openai-oauth', 'model: qwen3-32b\nmodel_provider: groq'
    )
    write_profile(LAN_FILE, edited)
    bot_choice = main._chat_provider_bot(model_settings(), LAN_BOT)
    check('background work follows the new setting', bot_choice[0] == 'groq', bot_choice)
    current = runs_on(chats['fresh'])
    check('chats on the chat pin stay on it', current == CLAUDE_SONNET, current)


def follow_settings_clears_pin():
    fresh = chats['fresh']
    reply = choose_model(fresh, '')
    check(
        "following the assistant's settings is accepted",
        reply.status_code == 200 and reply.json().get('scope') == 'agent',
        reply.text,
    )
    pin = chat_pin()
    check("...clears the assistant's chat pin", not pin, pin)
    current, info = runs_on(fresh), chat_meta(fresh)
    check(
        "...and that chat runs the model in the assistant's settings again",
        current == GROQ_QWEN and info.get('pin_source') == 'agent',
        (current, info),
    )
    current = runs_on(chats['untouched'])
    check(
        'chats with no pick of their own go back to the settings too', current[0] == 'groq', current
    )
    current = runs_on(chats['second_pick'])
    check('a window with its own pick keeps it', current == CLAUDE_SONNET, current)
    write_profile(LAN_FILE, LAN_PROFILE)


def other_chats_leave_pin_alone():
    normal = store.create_session(brain=BRAIN, engine='cli', channel='web')
    choose_model(normal, *GROQ_QWEN)
    agent_chats = model_settings().get('agent_chats')
    check(
        'a pick in a normal chat pins that chat only',
        runs_on(normal)[0] == 'groq' and not agent_chats,
        agent_chats,
    )
    core = store.create_session(brain=BRAIN, engine='cli', channel=naota_core.CHANNEL)
    reply = choose_model(core, 'openai-oauth', 'gpt-5.5')
    settings = model_settings()
    check(
        'a pick in a Naota Core chat still pins Naota Core',
        reply.json().get('scope') == 'core'
        and main._core_pin(settings) == {'provider': 'openai-oauth', 'model': 'gpt-5.5'}
        and not settings.get('agent_chats'),
        (reply.text, settings.get('agent_chats')),
    )
    choose_model(core, '')
    gate = open_chat()
    result = asyncio.run(main._pin_chat_model(gate, *GROQ_QWEN))
    check(
        'Naota Gate picking a model pins that conversation only, not the assistant',
        result.get('ok') and runs_on(gate)[0] == 'groq' and not chat_pin(),
        (result, chat_pin()),
    )

    first = chats['first_pick']
    choose_model(first, 'openai-oauth', 'gpt-old')
    healed = open_chat()
    main._heal_agent_chat_pin(store.get_session(healed), model_settings(), BRAIN, 'gpt-5.5')
    pin = chat_pin()
    check(
        "Codex self-heal fixes a ChatGPT model that left the catalog in the assistant's chat pin",
        pin == {'provider': 'openai-oauth', 'model': 'gpt-5.5'},
        pin,
    )
    choose_model(first, *GROQ_QWEN)
    main._heal_agent_chat_pin(store.get_session(first), model_settings(), BRAIN, 'gpt-5.5')
    pin = chat_pin()
    check('...but not from a window running its own pick', pin == as_pin(GROQ_QWEN), pin)
    check('the chat pin is back after a pick', bool(chat_pin()))
    reply = delete_lan()
    pin = chat_pin()
    check(
        'deleting the assistant drops its chat pin',
        reply.status_code == 200 and not pin,
        (reply.text, pin),
    )
    write_profile(LAN_FILE, LAN_PROFILE)
    check(
        'an assistant made again with the same name starts on its own settings',
        runs_on(open_chat())[0] == 'openai-oauth',
    )


def thinking_level_pin():
    choose_model(open_chat(), '')  # begin with neither a model pin nor a level pin for Lan
    first, second = open_chat(), open_chat()
    levels = (thinking_level(first), thinking_level(second))
    check(
        "an assistant's chat starts at the level in its settings",
        levels == ('high', 'high'),
        levels,
    )
    reply = choose_level(first, 'low')
    check(
        "picking a level in a chat with an assistant is accepted with the assistant's scope",
        reply.status_code == 200 and reply.json().get('scope') == 'agent',
        reply.text,
    )
    level = thinking_level(first)
    check('that window runs the level picked', level == 'low', level)
    level = pinned_level()
    check("the level is kept as the assistant's chat level", level == 'low', level)
    level = thinking_level(second)
    check('another chat with no level of its own follows it', level == 'low', level)
    third = open_chat()
    level = thinking_level(third)
    check('a NEW chat with the assistant opens on it', level == 'low', level)
    info = chat_meta(third)
    check(
        "...and the chip is told the assistant's level is its chat pin",
        info.get('agent_reasoning') == 'low' and info.get('agent_reasoning_pinned') is True,
        info,
    )
    pin = chat_pin()
    check('the level pin does not pin a model', not pin, pin)

    choose_level(second, 'ultra')
    choose_level(first, 'medium')
    own, follower = thinking_level(second), thinking_level(third)
    check(
        "a window with its own level keeps it when another window changes the assistant's level",
        own == 'ultra' and follower == 'medium' and pinned_level() == 'medium',
        (own, follower),
    )
    check(
        "the assistant's file keeps its own level",
        'reasoning: high' in LAN_FILE.read_text(encoding='utf-8'),
    )
    check(
        'its dedicated bot still thinks at the level in its settings',
        main._bot_turn_reasoning(model_settings(), 'openai-oauth', LAN_BOT) == 'high',
    )
    spec = job_spec_with_persona(('lan',))
    check(
        'its Kanban jobs, reminders and loops keep the level in its settings',
        (spec or {}).get('reasoning') == 'high',
        spec,
    )
    choose_model(third, *GROQ_QWEN)
    both = (pinned_level(), chat_pin())
    check(
        'a model pick keeps the level pin, and the level pick keeps the model pin',
        both == ('medium', as_pin(GROQ_QWEN)),
        both,
    )
    reply = choose_model(second, '')
    after = (pinned_level(), chat_pin(), thinking_level(second), chat_meta(second))
    check(
        "'Follow the model and thinking level set on the assistant' clears both pins and the window's own level",
        reply.status_code == 200
        and not after[0]
        and not after[1]
        and after[2] == 'high'
        and after[3].get('pinned_reasoning') is None
        and not after[3].get('agent_reasoning_pinned'),
        after,
    )
    level = thinking_level(third)
    check(
        "chats with no level of their own go back to the assistant's settings",
        level == 'high',
        level,
    )
    normal = store.create_session(brain=BRAIN, engine='cli', channel='web')
    choose_level(normal, 'low', brain=BRAIN)
    agent_chats = model_settings().get('agent_chats')
    check('a level picked in a normal chat pins no assistant', not (agent_chats or {}), agent_chats)
    choose_level(first, 'low')
    reply = delete_lan()
    level = pinned_level()
    check(
        'deleting the assistant drops its level pin too',
        reply.status_code == 200 and not level,
        level,
    )
    write_profile(LAN_FILE, LAN_PROFILE)


FOLLOW_DEFAULT_SHAPE = (
    r'async function followDefault\(\) \{[^}]*?await fetchSettings\(\);\s*await fetchChatPin\(\);'
    r'\s*drawChips\(\);\s*closeModelList\(\);'
)
CHIP_LINE_KEYS = ('mpick.agent_chat_pin_title', 'mpick.agent_model_title')


def chip_source():
    picker = (ROOT / 'dashboard' / 'model-picker.js').read_text(encoding='utf-8')
    check(
        "the chip reads where the model of an assistant's chat comes from",
        "pinOrigin = meta.pin_source || '';" in picker,
    )
    check(
        "the chip explains the assistant's chat pin and the assistant's settings apart",
        "'mpick.agent_chat_pin_title'" in picker and "'mpick.agent_model_title'" in picker,
    )
    check(
        "'Follow the assistant's settings' shows only when the chat runs on something else, its level included",
        "const ownPick = chatPin && (pinOrigin === 'window' || pinOrigin === 'agent_chat');"
        in picker
        and 'return !!(ownPick || chatEffort || agentChat.pinned);' in picker,
    )
    check(
        "the chip reads whether the assistant's level is its chat pin",
        'pinned: !!meta.agent_reasoning_pinned' in picker,
    )
    check(
        "after following, the chip reads the chat again (it shows the assistant's model, not the main one)",
        re.search(FOLLOW_DEFAULT_SHAPE, picker) is not None,
    )
    for lang in ('vi', 'en'):
        strings = json.loads(
            (ROOT / 'dashboard' / 'i18n' / f'{lang}.json').read_text(encoding='utf-8')
        )
        check(
            f'{lang}: both new chip lines exist and use no long dash',
            all(
                strings.get(key) and '\u2014' not in strings[key] and '\u2013' not in strings[key]
                for key in CHIP_LINE_KEYS
            ),
        )


no_pick_uses_settings()
pick_becomes_chat_pin()
background_keeps_settings()
settings_edit_moves_background_only()
follow_settings_clears_pin()
other_chats_leave_pin_alone()
thinking_level_pin()
chip_source()

print()
if failed:
    print(f'{len(failed)} FAIL')
    raise SystemExit(1)
print('all ok')
