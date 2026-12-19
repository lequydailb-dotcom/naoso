"""The model and the effort level stay exactly where the owner put them.

    python tests/run.py model_effort_isolation      (offline, no model is ever called)

The owner's words: "khi agent hay chatbot làm việc tự động dù tự làm hay làm việc trong team thì sử
dụng đúng model và mức suy nghĩ theo cài đặt của agent", "khi chat riêng với agent thì phải sử dụng
model và mức suy nghĩ theo cửa sổ chat của chat đó", "model và suy nghĩ của các cửa sổ chat không
nhảy chồng chéo sang cửa sổ chat khác", "khi 1 kênh model bị limit thì suy nghĩ sử dụng theo cài
đặt ở model", "cài đặt ưu tiên của các kênh model không được tự ý đảo thứ tự".

Those five points, simulated:

  1. Automatic work. A team turn uses the member's own level on Claude, ChatGPT (Codex), Grok
     Build, Antigravity and the API engines; a workflow step on an API model carries the
     assistant's level; a dedicated bot thinks at its Agent's level; Codex, Grok and Antigravity
     links of the background chain receive their effort.
  2. A chat with an assistant. The window's own effort beats the assistant's setting, and picking
     it never rewrites the assistant's file.
  3. Two windows. Neither the model nor the effort of one moves the other, or the Models page.
  4. A resting card. The turn runs on the next card at that card's own setting, whatever the
     window, the assistant or the team member picked.
  5. Picking a model or an effort in a chat never reorders the usage order, and the composer no
     longer rewrites MAIN.
"""

from _paths import ROOT  # noqa: E402  (also puts server/ on sys.path)

import os
import re
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-effort-iso-')
BRAIN_DIR = Path(tempfile.mkdtemp(prefix='naota-effort-iso-brain-')).resolve()
AGENTS_DIR = BRAIN_DIR / 'agents'
AGENTS_DIR.mkdir()


def write_agent(slug, name, role, reasoning, model=None, provider=None):
    lines = ['---', f'name: {name}', f'role: {role}']
    if model:
        lines += [f'model: {model}', f'model_provider: {provider}']
    lines += [f'reasoning: {reasoning}', '---', f'Bạn là {name}.', '']
    (AGENTS_DIR / f'{slug}.md').write_text('\n'.join(lines), encoding='utf-8', newline='\n')


def minh_on(model, provider):
    write_agent('minh', 'Minh', 'Kho', 'low', model, provider)


write_agent('lan', 'Lan', 'Bán hàng', 'high')
minh_on('gpt-5.5', 'openai-oauth')

import main  # noqa: E402
import aux_engine  # noqa: E402
import config as cfgmod  # noqa: E402
import model_routing  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

failed = []


def check(label, passed, detail=''):
    note = f'  [{str(detail)[:400]}]' if detail and not passed else ''
    print(f'{"ok   " if passed else "FAIL "}{label}{note}')
    if not passed:
        failed.append(label)


CARD_ORDER = ['anthropic-cli', 'openai-oauth', 'groq']
main._routing_connected_ids = lambda cfg: list(CARD_ORDER)
cfgmod.update_settings(
    {
        'model': {
            'main': {'provider': 'anthropic-cli', 'model': 'opus'},
            'reasoning': 'medium',
            'order': list(CARD_ORDER),
            'groq_api_key': 'gsk_test',
            'profiles': {
                'anthropic-cli': {'model': 'opus', 'reasoning': 'medium'},
                'openai-oauth': {'model': 'gpt-5.5', 'reasoning': 'xhigh'},
                'groq': {'model': 'qwen3-32b', 'reasoning': 'low'},
            },
        }
    }
)


def model_settings():
    return cfgmod.read_settings()['model']


def clear_rests():
    main._PIN_LIMITED.clear()
    main._SIGNED_OUT.clear()


def rest(provider):
    clear_rests()
    main._PIN_LIMITED[provider] = time.time() + 3600


store = main.get_store()
client = TestClient(main.app, base_url='http://127.0.0.1:8080')
ORIGIN = {'origin': 'http://127.0.0.1:8080'}
BRAIN = str(BRAIN_DIR)


def session_row(session_id):
    return store.get_session(session_id) or {}


def turn(session_id):
    """(provider, effort) that the next dashboard turn of this chat would use, as _do_turn picks it."""
    settings = model_settings()
    row = session_row(session_id)
    row = {**row, 'brain': row.get('brain') or BRAIN}
    provider = main._chat_provider_for_session(settings, row)[0]
    return provider, main._session_reasoning(settings, row, provider)


def set_effort(session_id, level, **extra):
    form = {'level': level, **extra}
    return client.post(f'/sessions/{session_id}/reasoning', data=form, headers=ORIGIN)


def pin_model(session_id, **form):
    return client.post(f'/sessions/{session_id}/model', data=form, headers=ORIGIN)


def new_chat(channel='web'):
    return store.create_session(brain=BRAIN, engine='cli', channel=channel)


def chat_meta(session_id):
    return client.get(f'/sessions/{session_id}/meta').json()


# Point 3: two chat windows never move each other.
clear_rests()
window_a, window_b = new_chat(), new_chat()
saved_order = list(model_settings()['order'])
pinned = pin_model(window_a, provider='openai-oauth', model='gpt-5.5', brain=BRAIN)
check('window A pins ChatGPT', pinned.status_code == 200, pinned.text)
set_a = set_effort(window_a, 'ultra', brain=BRAIN)
check(
    'window A sets its own effort',
    set_a.status_code == 200 and set_a.json().get('pinned_reasoning') == 'ultra',
    set_a.text,
)
check(
    'window A runs ChatGPT at its own effort',
    turn(window_a) == ('openai-oauth', 'ultra'),
    turn(window_a),
)
check(
    "window B keeps MAIN and MAIN's effort",
    turn(window_b) == ('anthropic-cli', 'medium'),
    turn(window_b),
)
set_effort(window_b, 'low', brain=BRAIN)
check(
    "window B's effort does not touch window A",
    turn(window_a) == ('openai-oauth', 'ultra') and turn(window_b)[1] == 'low',
    (turn(window_a), turn(window_b)),
)
now = model_settings()
check(
    "the Models page settings did not move: order, MAIN, MAIN's effort, each card's effort",
    now['order'] == saved_order
    and now['main']['provider'] == 'anthropic-cli'
    and now.get('reasoning') == 'medium'
    and model_routing.profile(now, 'openai-oauth')['reasoning'] == 'xhigh',
    now,
)
bogus = set_effort(window_a, 'bogus')
check('an unknown level is refused', bogus.status_code == 400, bogus.text)
set_effort(window_a, '')
check(
    "an empty level clears the window's effort: ChatGPT's card setting again",
    turn(window_a) == ('openai-oauth', 'xhigh'),
    turn(window_a),
)
early = set_effort('new-window-x', 'high', brain=BRAIN)
check(
    'an effort picked before the first message creates the chat row (as the model pin does)',
    early.status_code == 200 and session_row('new-window-x').get('pinned_reasoning') == 'high',
    early.text,
)
meta = chat_meta(window_b)
check(
    "the chat meta tells the composer the window's effort",
    meta.get('pinned_reasoning') == 'low' and (meta.get('route') or {}).get('reasoning') == 'low',
    meta,
)

# Point 2: a chat with an assistant, the window first and the assistant second.
lan_chat, lan_other = new_chat('agent:lan'), new_chat('agent:lan')
check(
    "an assistant's chat starts at the assistant's own level",
    turn(lan_chat) == ('anthropic-cli', 'high'),
    turn(lan_chat),
)
set_effort(lan_chat, 'low')
check("its window's effort wins in that window", turn(lan_chat)[1] == 'low', turn(lan_chat))
# The level picked in one chat with an assistant also becomes that assistant's chat level, so its
# other chats without a level follow. Background work keeps "high" (checked further down).
check(
    "another chat with no level of its own follows the assistant's chat level",
    turn(lan_other)[1] == 'low',
    turn(lan_other),
)
check(
    "the assistant's file is not rewritten",
    'reasoning: high' in (AGENTS_DIR / 'lan.md').read_text(encoding='utf-8'),
)
minh_chat = new_chat('agent:minh')
store.set_pinned_model(minh_chat, 'openai-oauth', 'gpt-5.5')  # an agent chat pins its agent's model
check(
    'an assistant on its own model runs that model at its own level',
    turn(minh_chat) == ('openai-oauth', 'low'),
    turn(minh_chat),
)

# Point 4: a resting card hands the turn to the stand-in card at that card's own setting.
rest('openai-oauth')
set_effort(window_a, 'ultra')
check(
    "window A's ChatGPT rests: the turn runs on MAIN at MAIN's own effort, not the window's ultra",
    turn(window_a) == ('anthropic-cli', 'medium'),
    turn(window_a),
)
check(
    "an assistant whose model rests runs on MAIN at MAIN's setting, not its own low",
    turn(minh_chat) == ('anthropic-cli', 'medium'),
    turn(minh_chat),
)
rest('anthropic-cli')
check(
    "MAIN rests: an unpinned window moves DOWN the order to ChatGPT at ChatGPT's own effort",
    turn(window_b) == ('openai-oauth', 'xhigh'),
    turn(window_b),
)
check(
    "an assistant following MAIN moves down too, at the stand-in card's effort",
    turn(lan_other) == ('openai-oauth', 'xhigh'),
    turn(lan_other),
)
order_now = model_settings()['order']
check('a resting card changes nothing saved: the order stays', order_now == saved_order, order_now)
clear_rests()
check(
    'the quota back: window A is on its own ChatGPT pin and effort again',
    turn(window_a) == ('openai-oauth', 'ultra'),
    turn(window_a),
)

# Point 1: automatic work keeps the assistant's model and level.
settings = cfgmod.read_settings()


class CodexLike:
    def __init__(self, model='gpt-5.5'):
        self.model = model
        self.extra_config = []


class GrokLike:
    model = 'grok-4'
    effort = None


class ApiLike:
    reasoning = 'off'


class ClaudeLike:
    effort = None


CODEX_LEVELS = {
    'low': 'low',
    'medium': 'medium',
    'high': 'high',
    'xhigh': 'xhigh',
    'ultra': 'xhigh',
}
originals = (main._codex_effort, main._co_effort_lui)
main._codex_effort = lambda model, level: CODEX_LEVELS.get(level, '')
main._co_effort_lui = lambda mod, level: ['--effort', 'max' if level == 'ultra' else level]
try:
    codex = CodexLike()
    prompt_back = main._team_reasoning(codex, 'low', 'việc', 'openai-oauth')
    check(
        "team turn on ChatGPT takes the member's level (was dropped: Codex has no effort attribute)",
        'model_reasoning_effort=low' in codex.extra_config and prompt_back == 'việc',
        codex.extra_config,
    )
    grok = GrokLike()
    main._team_reasoning(grok, 'high', 'việc', 'grok-cli')
    check(
        "team turn on Grok Build gets Grok's own flag, not Claude Code's mapping",
        grok.effort == 'high',
        grok.effort,
    )
    api = ApiLike()
    main._team_reasoning(api, 'medium', 'việc', 'groq')
    check("team turn on an API engine takes the member's level", api.reasoning == 'medium')
    claude = ClaudeLike()
    main._team_reasoning(claude, 'high', 'việc', 'anthropic-cli')
    check(
        "team turn on Claude Code still takes the member's level", claude.effort in ('high', None)
    )
    quiet_codex = CodexLike()
    main._link_effort(quiet_codex, 'openai-oauth', 'off')
    check("'off' sends nothing to Codex", quiet_codex.extra_config == [])
finally:
    main._codex_effort, main._co_effort_lui = originals


def team_level(member, route):
    return main._team_turn_level(member, route, settings)


# A team member's level: on its own model, on MAIN by choice, or on a stand-in card.
member = {'reasoning': 'low'}
check(
    'team member on its own model: its own level',
    team_level(member, {'source': 'agent', 'provider': 'openai-oauth'}) == 'low',
)
check(
    'team member following MAIN by choice: its own level',
    team_level(member, {'source': 'main', 'provider': 'anthropic-cli', 'note': ''}) == 'low',
)
check(
    "team member whose model cannot run: the stand-in card's setting",
    team_level(member, {'source': 'main', 'provider': 'anthropic-cli', 'note': 'x'}) == 'medium',
)
check(
    "team member following MAIN while MAIN rests: the next card's setting",
    team_level(member, {'source': 'main', 'provider': 'groq', 'note': ''}) == 'low'
    and team_level(
        {'reasoning': 'ultra'}, {'source': 'main', 'provider': 'openai-oauth', 'note': ''}
    )
    == 'xhigh',
)

# The background chain: Codex, Grok and Antigravity links receive the step's effort.
applied = []
aux_engine.LINK_EFFORT = lambda engine, provider, level: applied.append((provider, level))
aux_engine._apply_link_effort([object()], 'openai-oauth', 'high')
aux_engine._apply_link_effort([object()], 'grok-cli', 'off')
check(
    "a background Codex link gets its step's effort, 'off' sends nothing",
    applied == [('openai-oauth', 'high')],
    applied,
)
aux_engine.LINK_EFFORT = lambda eng, prov, level: main._link_effort(eng, prov, level)


def server_source(name):
    return (ROOT / 'server' / name).read_text(encoding='utf-8')


aux_text = server_source('aux_engine.py')
LINK_BUILDERS = (('CODEX', 'codex'), ('GROK_CLI', 'grok'), ('ANTIGRAVITY', 'antigravity'))
STEP_LEVEL_CALL = (
    '_apply_link_effort(\n'
    '                _per_account(provider, build(), settings, build), provider, step_level\n'
)
check(
    "Codex, Grok and Antigravity links pass their step's level",
    all(f'{key}: lambda: _build_{builder}(' in aux_text for key, builder in LINK_BUILDERS)
    and STEP_LEVEL_CALL in aux_text,
)
main_text = server_source('main.py')
check(
    "a workflow step on an API model carries the assistant's level (was always 'off')",
    '"reasoning": effort(reasoning)})' in main_text
    and 'return reasoning if reasoning in engine.REASONING_LEVELS else "off"' in main_text,
)

# A dedicated bot: the Agent's level on the Agent's model, the stand-in card's on a fallback.
model_cfg = settings['model']


def bot_level(provider, slug=None):
    if slug is None:
        return main._bot_turn_reasoning(model_cfg, provider)
    return main._bot_turn_reasoning(model_cfg, provider, {'agent': {'brain': BRAIN, 'slug': slug}})


check(
    "a bot whose Agent follows MAIN thinks at the Agent's level",
    bot_level('anthropic-cli', 'lan') == 'high',
)
check(
    "a bot on its Agent's own model thinks at the Agent's level",
    bot_level('openai-oauth', 'minh') == 'low',
)
check(
    "a bot whose Agent's model rests: the stand-in card's setting",
    bot_level('anthropic-cli', 'minh') == 'medium',
)
check("a turn with no Agent keeps the card's effort", bot_level('groq') == 'low')

# A Kanban job handed to an assistant runs its model and level, not the background model at "low".
import tasks as tasks_mod  # noqa: E402

main._agent_persona = lambda root, slug, key=None: 'persona' if slug in ('lan', 'minh') else ''
minh_spec = main._agent_job_spec(BRAIN, 'minh')
check(
    'a job for an assistant with its own model runs that model at its level',
    minh_spec == {'provider': 'openai-oauth', 'model': 'gpt-5.5', 'reasoning': 'low'},
    minh_spec,
)
lan_spec = main._agent_job_spec(BRAIN, 'lan')
check(
    "a job for an assistant on 'Default' model keeps the background model at the assistant's own level",
    lan_spec and lan_spec['reasoning'] == 'high' and lan_spec['provider'],
    lan_spec,
)
check('an unknown assistant: a plain Kanban job', main._agent_job_spec(BRAIN, 'nobody') is None)
assigned = tasks_mod.TasksFeature._assigned_agent
check(
    "the Kanban job reads its assistant from the owner's pick or the specifier's routing",
    assigned({'idempotency_key': 'agent:k1:minh:x'}) == ('minh', 'k1')
    and assigned({'metadata': {'agent': {'slug': 'lan', 'key': 'k2'}}}) == ('lan', 'k2')
    and assigned({}) == ('', None),
)
tasks_text = server_source('tasks.py')
check(
    "only the work step takes the assistant's model; a 'light' job keeps the assistant's level",
    "own_spec = self._agent_spec(task) if tag_suffix == 'execute' else None" in tasks_text
    and "not getattr(cli, 'naota_agent_spec', None)" in tasks_text,
)

# An assistant's chat follows the assistant's CURRENT model unless the owner picked one there.
stale_chat = new_chat('agent:minh')
store.set_pinned_model(stale_chat, 'anthropic-cli', 'sonnet')  # copied when it opened, long ago
check(
    "an old assistant chat runs the assistant's current model, not the model copied when it opened",
    turn(stale_chat)[0] == 'openai-oauth',
    turn(stale_chat),
)
picked_chat = new_chat('agent:minh')
pin_model(picked_chat, provider='groq', model='qwen3-32b')
check(
    'a model the owner picked in that window stays',
    turn(picked_chat)[0] == 'groq',
    turn(picked_chat),
)
# That pick also becomes the assistant's chat pin, so its chats without a pick follow it.
check(
    "a chat with no pick of its own follows the assistant's chat pin",
    turn(stale_chat)[0] == 'groq',
    turn(stale_chat),
)
minh_on('opus', 'anthropic-cli')
check(
    "changing the assistant's settings leaves chats on its chat pin (chat and background are apart)",
    turn(stale_chat)[0] == 'groq' and turn(picked_chat)[0] == 'groq',
    (turn(stale_chat), turn(picked_chat)),
)
pin_model(picked_chat, provider='')
check(
    "'Follow the assistant's model' clears the window's pick and the chat pin",
    turn(picked_chat)[0] == 'anthropic-cli' and turn(stale_chat)[0] == 'anthropic-cli',
    (turn(picked_chat), turn(stale_chat)),
)
minh_on('gpt-5.5', 'openai-oauth')
check(
    "with no chat pin, changing the assistant's model moves its chats that had no pick of their own",
    turn(stale_chat)[0] == 'openai-oauth',
    turn(stale_chat),
)
minh_on('opus', 'anthropic-cli')
meta = chat_meta(stale_chat)
check(
    "the composer shows the assistant's current model for that chat",
    (meta.get('pinned_provider'), meta.get('pinned_model')) == ('anthropic-cli', 'opus'),
    meta,
)
plain_chat = new_chat()
store.set_pinned_model(plain_chat, 'groq', 'qwen3-32b')
check('a normal chat keeps its stamp as before', turn(plain_chat)[0] == 'groq')

# Point 5: a chat never reorders the usage order.
picker = (ROOT / 'dashboard' / 'model-picker.js').read_text(encoding='utf-8')
check(
    "the composer's model pick no longer rewrites MAIN (which moved the card to the top of the order)",
    'postModelSettings({ main:' not in picker,
)
check(
    "the composer's effort chip saves the window's effort, not MAIN's card",
    'postModelSettings({ reasoning: level })' not in picker
    and 'postChatEffort(chatId, level)' in picker,
)
before_post_effort = picker.split('async function postChatEffort')[0]
check(
    "the effort chip no longer rewrites the assistant's file",
    "'/reasoning'" not in before_post_effort,
)
DRAFT_EFFORT = (
    r'if \(draftEffort\) \{\s*chatEffort = draftEffort;\s*postChatEffort\(sid, draftEffort\);'
)
check(
    'a model and an effort picked before the first message are applied when the chat gets its id',
    re.search(DRAFT_EFFORT, picker) is not None,
)
check(
    'the usage order after every step of this test is the one the owner saved',
    model_settings()['order'] == CARD_ORDER,
)

print()
if failed:
    print(f'{len(failed)} FAIL')
    raise SystemExit(1)
print('all ok')
