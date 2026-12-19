"""Background work that costs less of a subscription plan.

    python tests/run.py auto_background

People saw their plan allowance shrink while they were not even typing. What the owner decided,
and what this file holds in place:

1. Unless someone picks a background model by hand, it is AUTOMATIC. Naota reads the provider's
   own model list once, asks the main brain, and keeps two picks: `light` for work Naota starts
   on its own and `mid` for jobs the owner hands over. There is no table of model names; an id the
   provider never listed is thrown away, and "not sure" falls back to the MAIN model.
2. A new pick happens only when that list changes, and a hand-picked model is never replaced.
3. By default self-learning writes memories and wiki notes only. It runs 15 minutes after the
   brain's LAST event (one pass per conversation, each new turn read once), with no daily cap;
   a day without events learns nothing.
4. Text-only side calls carry neither the claude_code preset nor any tool schema.
5. Once 80% of the plan's 5-hour window is used, work Naota starts by itself waits for the reset.

Offline and engine-free: the model list and the main brain are both stand-ins.
"""

from _paths import ROOT, SERVER  # noqa: E402
import asyncio
import contextlib
import json
import os
import tempfile
import time

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-auto-bg-'))
# Keep the real scheduler from running its own tick while the test drives it.
os.environ['NAOTA_AUTO_BACKGROUND_PAUSED'] = '1'

import main  # noqa: E402
import config  # noqa: E402
import auto_background  # noqa: E402
import aux_engine  # noqa: E402
import model_routing  # noqa: E402
import plan_limits  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app, base_url='http://127.0.0.1')
failed = []


def check(label, passed, detail=''):
    tail = '  ' + str(detail) if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failed.append(label)


@contextlib.contextmanager
def patched(target, **replacements):
    """Replace attributes for the length of the block, then assign the old values back."""
    saved = {name: getattr(target, name) for name in replacements}
    for name, value in replacements.items():
        setattr(target, name, value)
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(target, name, value)


@contextlib.contextmanager
def instance_override(obj, name, value):
    """Shadow a method with an instance attribute, then delete it so the class method shows again."""
    setattr(obj, name, value)
    try:
        yield
    finally:
        delattr(obj, name)


def set_codex_window(pct, resets_in_s):
    plan_limits.ghi(
        'codex', {'five_hour': {'pct': pct, 'resets_at': int(time.time()) + resets_in_s}}
    )


# ==== Part 1: pure helpers of auto_background ====
PROVIDER_MODELS = [
    {'id': 'gpt-9-terra', 'description': 'Our most capable model for hard work'},
    {'id': 'gpt-9-luna', 'description': 'Fast, low-cost model for everyday tasks'},
    {'id': 'gpt-9-vela', 'description': 'Balanced model'},
]
LUNA_VELA_ANSWER = '{"light": "gpt-9-luna", "mid": "gpt-9-vela"}'
signature = auto_background.signature

normalised_ids = [m['id'] for m in auto_background.normalize(['a', '', 'b', 'a', {'id': 'c'}])]
check(
    'normalize keeps first-seen order and drops blanks and repeats',
    normalised_ids == ['a', 'b', 'c'],
)
check(
    'the list signature does not depend on order',
    signature(PROVIDER_MODELS) == signature(list(reversed(PROVIDER_MODELS))),
)
check(
    'a newly listed model changes the signature',
    signature(PROVIDER_MODELS) != signature(PROVIDER_MODELS + ['gpt-10']),
)
reworded = [dict(PROVIDER_MODELS[0], description='x')] + PROVIDER_MODELS[1:]
check(
    'an edited description changes the signature',
    signature(PROVIDER_MODELS) != signature(reworded),
)

ranking_prompt = auto_background.build_prompt('ChatGPT', PROVIDER_MODELS, 'gpt-9-terra')
check(
    'the ranking prompt includes every id with the description the provider gave it',
    all(m['id'] in ranking_prompt for m in PROVIDER_MODELS) and 'low-cost model' in ranking_prompt,
)
check(
    "the prompt accepts 'not sure' and says not to guess from a name",
    'null' in ranking_prompt and 'do not guess' in ranking_prompt,
)
module_source = open(auto_background.__file__, encoding='utf-8').read().lower()
check(
    'the module itself hard-codes no model names',
    not any(name in module_source for name in ('haiku', 'sonnet', 'mini"', 'nano')),
)


def parse_answer(text):
    return auto_background.parse(text, PROVIDER_MODELS)


check(
    'a plain JSON answer is understood',
    parse_answer(LUNA_VELA_ANSWER)
    == {'light': 'gpt-9-luna', 'mid': 'gpt-9-vela', 'ladder': ['gpt-9-luna', 'gpt-9-vela']},
)
check(
    'JSON wrapped in prose or a code fence is understood',
    parse_answer('Here:\n```json\n{"light": "gpt-9-luna", "mid": null}\n```')
    == {'light': 'gpt-9-luna', 'mid': '', 'ladder': ['gpt-9-luna']},
)
check(
    'an id missing from the provider list is discarded, not corrected',
    parse_answer('{"light": "gpt-9-mini", "mid": "gpt-9-vela"}')
    == {'light': '', 'mid': 'gpt-9-vela', 'ladder': ['gpt-9-vela']},
)
ladder_text = json.dumps(
    {
        'ladder': ['gpt-9-luna', 'gpt-9-zzz', 'gpt-9-vela', 'gpt-9-luna', 'gpt-9-terra'],
        'light': None,
        'mid': None,
    }
)
ladder_answer = parse_answer(ladder_text)
check(
    "the ladder keeps the brain's order minus unknown ids and repeats",
    ladder_answer['ladder'] == ['gpt-9-luna', 'gpt-9-vela', 'gpt-9-terra'],
)
check(
    'with only a ladder, light and mid are its bottom and middle rungs',
    (ladder_answer['light'], ladder_answer['mid']) == ('gpt-9-luna', 'gpt-9-vela'),
)
inverted = '{"ladder": ["gpt-9-luna", "gpt-9-vela"], "light": "gpt-9-vela", "mid": "gpt-9-luna"}'
check(
    "a 'light' above 'mid' contradicts the ladder, and the ladder wins",
    parse_answer(inverted)['light'] == 'gpt-9-luna',
)
check(
    'the prompt asks for a ladder, lightest first, capped at the main model',
    '"ladder"' in ranking_prompt
    and 'lightest to heaviest' in ranking_prompt
    and 'stopping at the main chat model' in ranking_prompt,
)
check('prose without JSON is not an answer', parse_answer('I think luna is the light one') is None)
check('JSON on another subject is not an answer', parse_answer('{"verdict": "ok"}') is None)

questions_asked = []


async def fake_ask(prompt):
    questions_asked.append(prompt)
    return LUNA_VELA_ANSWER


def choose(provider, models, main_model):
    return asyncio.run(auto_background.choose(provider, models, main_model, fake_ask))


NOTHING_PICKED = {'light': '', 'mid': '', 'ladder': []}
choice = choose('ChatGPT', PROVIDER_MODELS, 'gpt-9-terra')
check(
    'choose puts a single question to the main brain',
    (choice['light'], choice['mid']) == ('gpt-9-luna', 'gpt-9-vela') and len(questions_asked) == 1,
)
questions_asked.clear()
check(
    'a single listed model leaves nothing to choose and nothing is asked',
    choose('X', ['only'], 'only') == NOTHING_PICKED and not questions_asked,
)
marketplace = [f'm{n}' for n in range(auto_background.MAX_MODELS + 1)]
check(
    'a marketplace-size list is not ranked at all',
    choose('X', marketplace, 'm0') == NOTHING_PICKED and not questions_asked,
)
check('an empty list yields no answer', choose('X', [], '') is None and not questions_asked)

now = time.time()
is_due = auto_background.due
check('never picked before: due right away', is_due({}, now))
check('picked an hour ago: not due', not is_due({'sig': 'a', 'checked': now - 3600}, now))
check(
    'picked longer than a day ago: due',
    is_due({'sig': 'a', 'checked': now - auto_background.RECHECK_S - 1}, now),
)
check(
    'after a failed attempt it waits until retry_at',
    not is_due({'retry_at': now + 600}, now) and is_due({'retry_at': now - 1}, now),
)

# ==== Part 2: model_routing (Automatic, the two tiers, a manual choice) ====
TERRA_OFF = {'model': 'gpt-9-terra', 'reasoning': 'off'}
MAIN_ONLY = {
    'order': ['openai-oauth'],
    'profiles': {'openai-oauth': dict(TERRA_OFF)},
    'defaults': {'openai-oauth': dict(TERRA_OFF)},
}


def is_auto(auxiliary):
    return model_routing.background_auto(dict(MAIN_ONLY, auxiliary=auxiliary))


check('no background model set means Automatic', is_auto({'model': ''}))
check(
    "the 0.350.0 starter config (MAIN's own provider and model) counts as never chosen",
    is_auto({'provider': 'openai-oauth', 'model': 'gpt-9-terra'}),
)
check(
    'a different model of the same provider counts as a manual pick',
    not is_auto({'provider': 'openai-oauth', 'model': 'gpt-9-vela'}),
)
check(
    'a different provider counts as a manual pick', not is_auto({'provider': 'groq', 'model': ''})
)
check(
    'an explicit auto flag decides in both directions',
    is_auto({'provider': 'groq', 'model': 'x', 'auto': True})
    and not is_auto({'model': '', 'auto': False}),
)

AUTO_ROUTING = dict(
    MAIN_ONLY,
    auxiliary={'auto': True, 'reasoning': 'low'},
    auto_background={'openai-oauth': {'light': 'gpt-9-luna', 'mid': 'gpt-9-vela', 'sig': 's'}},
)
spec_of = model_routing.background_spec
check(
    "Automatic for handed-over work: MAIN's provider with the mid pick",
    spec_of(AUTO_ROUTING)
    == {'provider': 'openai-oauth', 'model': 'gpt-9-vela', 'reasoning': 'low', 'auto': True},
)
check(
    "Automatic for Naota's own work: the light pick",
    spec_of(AUTO_ROUTING, 'light')['model'] == 'gpt-9-luna',
)
check(
    "before any pick: MAIN's model, as it always was",
    spec_of(dict(AUTO_ROUTING, auto_background={}), 'light')['model'] == 'gpt-9-terra',
)
half_picked = {'openai-oauth': {'light': '', 'mid': 'gpt-9-vela'}}
check(
    "an empty slot uses MAIN's model while the other slot keeps its pick",
    spec_of(dict(AUTO_ROUTING, auto_background=half_picked), 'light')['model'] == 'gpt-9-terra',
)
check(
    'Automatic moves with MAIN when MAIN switches provider',
    spec_of(dict(AUTO_ROUTING, order=['anthropic-cli', 'openai-oauth']))['provider']
    == 'anthropic-cli',
)
MANUAL_ROUTING = dict(
    MAIN_ONLY,
    auxiliary={'provider': 'groq', 'model': 'llama', 'auto': False},
    auto_background={'groq': {'light': 'a', 'mid': 'b'}},
)
check(
    'a manual model serves every tier and the picks are ignored',
    spec_of(MANUAL_ROUTING, 'light')['model'] == 'llama'
    and spec_of(MANUAL_ROUTING)['provider'] == 'groq'
    and spec_of(MANUAL_ROUTING)['auto'] is False,
)

SELF_STARTED_TAGS = (
    'learn',
    'next-prompt',
    'reply-policy',
    'habit-coach',
    'incident-triage',
    'agent-judge',
    'auto-learning',
    'curator',
)
HANDED_OVER_TAGS = (
    'reminder',
    'loop',
    'workflow',
    'ingest',
    'dispatch:abc:run',
    '',
    None,
    'learned-mirror',
)
check(
    'work Naota starts itself runs on the light tier',
    all(aux_engine.tier_for_tag(tag) == 'light' for tag in SELF_STARTED_TAGS),
)
check(
    'work handed over runs on the mid tier',
    all(aux_engine.tier_for_tag(tag) == 'mid' for tag in HANDED_OVER_TAGS),
)
auto_settings = {'model': AUTO_ROUTING}
check(
    'read_spec picks the model by tag',
    aux_engine.read_spec(auto_settings, tag='learn')['model'] == 'gpt-9-luna'
    and aux_engine.read_spec(auto_settings, tag='reminder')['model'] == 'gpt-9-vela'
    and aux_engine.read_spec(auto_settings)['model'] == 'gpt-9-vela',
)


class StubCli:
    def __init__(self):
        self.model = None
        self.effort = None
        self.tag = 'x'
        self.system_prompt = 'p'

    def is_available(self):
        return True


def fallback_models(settings, tag):
    swapped = aux_engine.swap(StubCli(), mode='suggest', tag=tag, settings=settings)
    links = swapped._all() if isinstance(swapped, aux_engine._FallbackChain) else [swapped]
    return [link.model for link in links]


MAIN_OFF = {'model': 'main-model', 'reasoning': 'off'}
PLAN_SETTINGS = {
    'model': {
        'order': ['anthropic-cli'],
        'profiles': {'anthropic-cli': dict(MAIN_OFF)},
        'defaults': {'anthropic-cli': dict(MAIN_OFF)},
        'auxiliary': {'auto': True},
        'auto_background': {'anthropic-cli': {'light': 'light-model', 'mid': 'mid-model'}},
    }
}
check(
    "on a plan the chain still ends with MAIN's model in case the pick is refused",
    fallback_models(PLAN_SETTINGS, 'learn') == ['light-model', 'main-model']
    and fallback_models(PLAN_SETTINGS, 'reminder') == ['mid-model', 'main-model'],
    (fallback_models(PLAN_SETTINGS, 'learn'), fallback_models(PLAN_SETTINGS, 'reminder')),
)
PLAN_SETTINGS['model']['auto_background'] = {}
check(
    "without picks the chain is just MAIN's model, listed once",
    fallback_models(PLAN_SETTINGS, 'learn') == ['main-model'],
    fallback_models(PLAN_SETTINGS, 'learn'),
)


# ==== Part 3: the tick in main that keeps picks up to date ====
class TickWorld:
    """What the fake provider lists, what the main brain answers, and who got told."""

    models = list(PROVIDER_MODELS)
    questions = 0
    answer = LUNA_VELA_ANSWER
    notices = []


async def fake_models(_provider):
    return list(TickWorld.models)


async def fake_main_ask(_prompt):
    TickWorld.questions += 1
    return TickWorld.answer


async def fake_notify(_owner_chat, text, **_kw):
    TickWorld.notices.append(text)
    return (True, '')


main._auto_background_models = fake_models
main._auto_background_ask = fake_main_ask
main._notify_owner = fake_notify


def reset_model_settings(**overrides):
    settings = config.read_settings()
    model = settings['model']
    model.pop('auto_background', None)
    model['order'] = ['openai-oauth']
    model['profiles'] = {'openai-oauth': dict(TERRA_OFF)}
    model['defaults'] = {'openai-oauth': dict(TERRA_OFF)}
    model['auxiliary'] = {'model': ''}
    model.update(overrides)
    config.write_settings(settings)


def current_picks():
    return model_routing.background_picks(config.read_settings()['model'], 'openai-oauth')


def auxiliary_auto():
    return config.read_settings()['model']['auxiliary'].get('auto')


def tick(force=False):
    if force:
        return asyncio.run(main._auto_background_tick(force=True))
    return asyncio.run(main._auto_background_tick())


reset_model_settings()
outcome = tick()
check(
    "the first tick picks from the provider's list",
    outcome.get('reason') == 'picked'
    and (current_picks().get('light'), current_picks().get('mid')) == ('gpt-9-luna', 'gpt-9-vela'),
    outcome,
)
check('the auto flag is saved once the tick has decided', auxiliary_auto() is True)
check(
    'the owner gets one notice naming both models',
    len(TickWorld.notices) == 1
    and 'gpt-9-luna' in TickWorld.notices[0]
    and 'gpt-9-vela' in TickWorld.notices[0],
)
check(
    'background work now uses the picks',
    aux_engine.read_spec(tag='learn') == {'provider': 'openai-oauth', 'model': 'gpt-9-luna'}
    and aux_engine.read_spec(tag='reminder')['model'] == 'gpt-9-vela',
)

outcome = tick()
check(
    'already picked today: the next tick is a no-op',
    outcome.get('reason') == 'not_due' and TickWorld.questions == 1,
    outcome,
)
outcome = tick(force=True)
check(
    'an unchanged list does not trouble the main brain again',
    outcome.get('reason') == 'unchanged' and TickWorld.questions == 1,
    outcome,
)

TickWorld.models.append({'id': 'gpt-9-nova', 'description': 'New: the cheapest small model'})
TickWorld.answer = '{"light": "gpt-9-nova", "mid": "gpt-9-vela"}'
outcome = tick(force=True)
check(
    'a model added by the provider triggers exactly one new pick',
    outcome.get('reason') == 'picked'
    and TickWorld.questions == 2
    and current_picks().get('light') == 'gpt-9-nova',
    outcome,
)
check('...and the owner hears about the change', len(TickWorld.notices) == 2)

TickWorld.models.append({'id': 'gpt-9-zeta', 'description': ''})
TickWorld.answer = 'sorry, I cannot tell'
outcome = tick(force=True)
check(
    'an unusable answer keeps the previous picks and schedules a retry',
    outcome.get('reason') == 'no_answer'
    and current_picks().get('light') == 'gpt-9-nova'
    and current_picks().get('retry_at', 0) > time.time(),
    outcome,
)
check('...and nothing is announced since nothing changed', len(TickWorld.notices) == 2)

TickWorld.answer = '{"light": null, "mid": null}'
outcome = tick(force=True)
check(
    "'not sure' is a valid answer: no picks, so MAIN's model runs",
    outcome.get('reason') == 'picked'
    and aux_engine.read_spec(tag='learn')['model'] == 'gpt-9-terra',
    outcome,
)


# A model chosen by hand is left alone.
def save_model_section(payload):
    return client.post('/settings', data={'section': 'model', 'data': json.dumps(payload)})


questions_before = TickWorld.questions
response = save_model_section({'auxiliary': {'provider': 'openai-oauth', 'model': 'gpt-9-terra'}})
check(
    'choosing a model on the Models page switches Automatic off',
    response.status_code == 200 and auxiliary_auto() is False,
)
TickWorld.models.append('gpt-9-omega')
outcome = tick(force=True)
check(
    'a hand-picked background model stays, whatever happens to the list',
    outcome.get('reason') == 'manual'
    and TickWorld.questions == questions_before
    and aux_engine.read_spec(tag='learn')['model'] == 'gpt-9-terra',
    outcome,
)
response = save_model_section({'auxiliary': {'auto': True}})
check(
    "the picker's Automatic row switches it back on",
    response.status_code == 200 and auxiliary_auto() is True,
)
check(
    'changing only the effort is not a model choice',
    save_model_section({'auxiliary': {'reasoning': 'low'}}).status_code == 200
    and auxiliary_auto() is True,
)

routing_view = main._routing_view(
    config.read_settings()['model'], [{'id': 'openai-oauth', 'configured': True}]
)
check(
    'the Models page learns it is on Automatic, with both models',
    routing_view['background'].get('auto') is True and 'light' in routing_view['background'],
)

# ==== Part 4: plan_limits.side_pause, and pausing the work Naota starts itself ====
set_codex_window(85, 3600)
check(
    "at 85% of the 5-hour window Naota's own work waits",
    plan_limits.side_pause('openai-oauth')['paused'] is True,
)
check('main gives the pause together with its reason', '85' in main._side_work_paused())
set_codex_window(79, 3600)
check(
    'at 79% it goes ahead',
    plan_limits.side_pause('openai-oauth')['paused'] is False and main._side_work_paused() == '',
)
set_codex_window(95, -5)
check(
    'a window whose reset time has passed counts as fresh',
    plan_limits.side_pause('openai-oauth')['paused'] is False,
)
check(
    'a provider without a usage meter is never paused',
    plan_limits.side_pause('groq')['paused'] is False
    and plan_limits.side_pause('')['paused'] is False,
)

set_codex_window(90, 3600)
try:
    asyncio.run(main._next_prompt_ask('x'))
    refused_for_pause = False
except RuntimeError as exc:
    refused_for_pause = 'paused' in str(exc)
check('the next-message suggestion is held back on the plan during a pause', refused_for_pause)
set_codex_window(10, 3600)

# ==== Part 5: self-learning (defaults, started only by an owner turn, no daily cap) ====
learner = main.learn_feature
learn_cfg = learner.read_config()
check(
    'a fresh install learns memories and wiki notes but not skills',
    learn_cfg['capabilities']['memory']
    and learn_cfg['capabilities']['wiki']
    and learn_cfg['capabilities']['skill'] is False,
)
check(
    'both one-time migrations are marked as done',
    learn_cfg['_migrations'].get('skill_learning_off') is True
    and learn_cfg['_migrations'].get('idle_15_minutes') is True,
)
check('15 idle minutes close a conversation', learn_cfg['debounce']['idle_min'] == 15)
check(
    'the defaults contain no daily cap',
    'fork_day' not in learner.DEFAULT['rate'] and 'token_day' not in learner.DEFAULT['rate'],
)


def set_skill_learning(enabled):
    cfg = learner.read_config()
    cfg['capabilities']['skill'] = enabled
    learner.write_config(cfg)


learn_cfg['capabilities']['skill'] = True
learner.write_config(learn_cfg)
check(
    'turning skill learning back on sticks (the migration ran only once)',
    learner.read_config()['capabilities']['skill'] is True,
)
set_skill_learning(False)


def pending(count, seconds_ago, urgent=False):
    """A queue entry for one brain: `count` turns, the latest `seconds_ago` seconds back."""
    return {
        'count': count,
        'dense': True,
        'urgent': urgent,
        'last_ts': time.time() - seconds_ago,
        'convs': {'s1'},
    }


learn_cfg = learner.read_config()


def fires(entry):
    return learner._should_fire(learn_cfg, entry)


check('another message within a minute continues the chat, so no batch', not fires(pending(30, 60)))
check(
    '14 minutes after the last turn is still the same conversation', not fires(pending(1, 14 * 60))
)
check(
    'returning after 15 minutes gets the previous conversation learned',
    fires(pending(1, 15 * 60 + 1)),
)
check('an empty queue has nothing to learn', not fires(pending(0, 24 * 3600)))
check("an explicit 'ghi nhớ giúp' is learned in that same turn", fires(pending(1, 0, urgent=True)))

long_chat = dict(pending(2, 60), first_ts=time.time() - 121 * 60)
check('nonstop chatting still learns every 2 hours', fires(long_chat))
check(
    '...but not sooner',
    not fires(dict(pending(2, 60), first_ts=time.time() - 60 * 60)),
)

# Only an owner chat turn starts a batch: no timer, no customer chat, no finished job.
main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    'the scheduler has no path that starts a learning batch', 'learn_feature.tick(' not in main_src
)
check(
    'a customer chatting with a bot never reaches self-learning',
    'learn_feature.touch(' not in main_src
    and not hasattr(learner, 'touch')
    and not hasattr(learner, 'tick'),
)


class ChannelSessions:
    """A session store that only knows which channel each session belongs to."""

    def __init__(self, channel_by_id):
        self.channel_by_id = channel_by_id

    def get_session(self, sid):
        if sid not in self.channel_by_id:
            return None
        return {'id': sid, 'channel': self.channel_by_id[sid]}

    def list_sessions(self, limit=50, brain=None, channel=None, **_kw):
        listed = [{'id': sid, 'channel': ch} for sid, ch in self.channel_by_id.items()]
        if channel == 'owner':
            listed = [row for row in listed if not row['channel'].startswith('bot:')]
        return listed[:limit]


batches_started = []


async def record_batch_start(brain):
    batches_started.append(brain)


def clear_learning_state():
    learner._pending.clear()
    learner._turns.clear()
    learner._owner_ts.clear()


LONG_TURN = (
    'Doanh thu tháng này tăng nhờ chiến dịch quảng cáo mới, chi phí mỗi đơn giảm còn 32 nghìn.'
)


async def settle():
    await asyncio.sleep(0)


async def owner_flow_outcomes():
    seen = {}
    queue = learner._pending
    await learner.enqueue('brain', 'cust', LONG_TURN, LONG_TURN)
    seen['customer'] = 'brain' not in queue and ('brain', 'cust') not in learner._turns
    await learner.enqueue('brain', 'own', LONG_TURN, LONG_TURN)
    await settle()
    seen['first'] = queue.get('brain', {}).get('count') == 1 and batches_started == []
    await learner.enqueue('brain', 'own', LONG_TURN, LONG_TURN)
    await settle()
    seen['going_on'] = queue['brain']['count'] == 2 and batches_started == []
    owner_clock = learner._owner_ts['brain']
    await learner.enqueue_job('brain', 'Báo cáo quảng cáo tuần', '', LONG_TURN, status='done')
    await settle()
    seen['job'] = (
        batches_started == []
        and learner._owner_ts['brain'] == owner_clock
        and len(queue['brain']['jobs']) == 1
    )
    # Hours after the owner left, Naota opens a turn on its own (say the 02:00 rerun at the plan
    # reset): it is queued, but must not start a batch or count as the owner.
    learner._owner_ts['brain'] -= 4 * 3600
    token = main.learn_mod.SELF_STARTED_TURN.set(True)
    try:
        await learner.enqueue('brain', 'own', LONG_TURN, LONG_TURN)
        await learner.enqueue('brain', 'own', 'Ghi nhớ giúp: ' + LONG_TURN, LONG_TURN)
    finally:
        main.learn_mod.SELF_STARTED_TURN.reset(token)
    await settle()
    seen['self'] = (
        batches_started == []
        and queue['brain']['count'] == 5
        and not queue['brain'].get('urgent')
        and learner._owner_ts['brain'] == owner_clock - 4 * 3600
    )
    await learner.enqueue('brain', 'own', 'ok', 'Dạ.')
    await settle()
    seen['back'] = batches_started == ['brain'] and queue['brain'].get('asked') is True
    queue.clear()
    remember = 'Ghi nhớ giúp: shop nghỉ Tết từ 25 tháng Chạp tới mùng 6.'
    await learner.enqueue('brain', 'own', remember, LONG_TURN)
    await settle()
    seen['remember'] = batches_started == ['brain', 'brain']
    # With the queue just emptied by a batch, a finished job plus an owner turn a minute later
    # must not start another one.
    queue.clear()
    await learner.enqueue_job('brain', 'Báo cáo tồn kho', '', LONG_TURN, status='done')
    await learner.enqueue('brain', 'own', LONG_TURN, LONG_TURN)
    await settle()
    seen['job_then_turn'] = batches_started == ['brain', 'brain']
    # The queue outlives a restart (the Update button): a new LearnFeature loads it again.
    reloaded = type(learner)(learner.deps)
    seen['restart'] = (
        reloaded._pending.get('brain', {}).get('convs') == {'own'}
        and reloaded._turns.get(('brain', 'own'))
        and reloaded._owner_ts.get('brain') == learner._owner_ts['brain']
        and len(reloaded._pending['brain'].get('jobs') or []) == 1
    )
    # Six jobs finish while the owner is away: the five newest stay, the oldest is dropped.
    queue.clear()
    for job_no in range(6):
        title = f'Việc số {job_no}: báo cáo doanh thu theo kênh'
        await learner.enqueue_job('brain', title, '', LONG_TURN, status='done')
    jobs = queue['brain']['jobs']
    seen['jobs'] = (
        len(jobs) == 5 and 'Việc số 5' in jobs[-1] and not any('Việc số 0' in job for job in jobs)
    )
    return seen


with (
    patched(learner.deps, sessions_store=ChannelSessions({'cust': 'bot:shop', 'own': 'web'})),
    patched(learner, start_batch=record_batch_start),
):
    clear_learning_state()
    flow = asyncio.run(owner_flow_outcomes())
    FLOW_CHECKS = (
        ("a customer's chat with a chatbot is never queued for learning", 'customer'),
        ("the owner's first turn is queued and nothing runs yet", 'first'),
        ('the owner keeps talking and still nothing runs', 'going_on'),
        ('a finished background job is only queued: no batch, and it is not the owner', 'job'),
        (
            "a turn Naota opened itself (follow-up, rerun at the plan's reset) is queued, starts"
            ' nothing, and does not count as the owner chatting',
            'self',
        ),
        (
            "the owner returning after a pause, even with just 'ok', gets the earlier chat learned",
            'back',
        ),
        ("'ghi nhớ giúp' starts a batch in that turn", 'remember'),
        ("a finished job does not make the owner's next turn start a batch", 'job_then_turn'),
        ("the queue and the owner's clock come back after a restart", 'restart'),
        ('beyond five jobs the oldest is dropped and the newest kept', 'jobs'),
    )
    for label, key in FLOW_CHECKS:
        check(label, flow[key], flow)
    check(
        "a manual 'Học ngay' never takes a customer chat, not even the newest",
        learner.latest_owner_conversation('brain') == ['own']
        and learner.customer_conversation('cust')
        and not learner.customer_conversation('own'),
    )
clear_learning_state()

# The real session store filters a busy chatbot's customer chats out in the query itself.
store = main.get_store()
owner_sid = store.create_session(brain='brain-pick', channel='web')
for _ in range(25):
    store.create_session(brain='brain-pick', channel='bot:shop')
newest_owner = [
    row['id'] for row in store.list_sessions(limit=1, brain='brain-pick', channel='owner')
]
check(
    "channel='owner' leaves out chatbot customer chats in the query, however many exist",
    newest_owner == [owner_sid],
    newest_owner,
)

rate_state = learn_cfg.setdefault('_state', {})
rate_state.update(
    {'day': main.learn_mod._today(), 'fork_count': 999, 'token_est': 10**9, 'last_fork_ts': 0}
)
check(
    'a heavy day is not throttled down, since the daily caps are gone',
    learner._rate_check(learn_cfg)['allow_promote'] is True,
)


# One conversation, one pass: each new turn is read exactly once, however long the chat was.
class MessageStore:
    def __init__(self, messages_by_sid):
        self.messages_by_sid = messages_by_sid

    def get_messages(self, sid):
        return list(self.messages_by_sid.get(sid, []))


def fake_conversation(turns, size=200, tag='c'):
    messages = []
    for turn in range(turns):
        messages.append({'role': 'user', 'content': f'{tag}-hoi-{turn} ' + 'x' * size})
        messages.append({'role': 'assistant', 'content': f'{tag}-dap-{turn} ' + 'y' * size})
    return messages


conversations = {'long': fake_conversation(20), 'big': fake_conversation(30, size=2900, tag='b')}
with patched(learner.deps, sessions_store=MessageStore(conversations)):
    digest = learner._build_digest('brain', ['long'], [], {'long': 20})
    check(
        'a 20-turn conversation is read in full, not just its last 12 messages',
        'c-hoi-0 ' in digest and 'c-dap-19 ' in digest and not learner._leftover,
    )
    digest = learner._build_digest('brain', ['long'], [], {'long': 3})
    check(
        'only turns newer than the last batch are read',
        'c-hoi-17 ' in digest and 'c-hoi-16 ' not in digest,
    )
    digest = learner._build_digest('brain', ['long'], [])
    check(
        'a manual run keeps the old window of the last 12 messages',
        'c-hoi-14 ' in digest and 'c-hoi-13 ' not in digest,
    )
    digest = learner._build_digest('brain', ['big', 'long'], [], {'big': 30, 'long': 20})
    leftover = dict(learner._leftover)
    check(
        'over budget, the remainder waits for the next batch and nothing is lost',
        len(digest) <= learner.DIGEST_MAX + 6000
        and 0 < leftover.get('big', 0) < 30
        and leftover.get('long') == 20,
        leftover,
    )
    resume_turn = 30 - leftover['big']
    next_digest = learner._build_digest('brain', ['big'], [], {'big': leftover['big']})
    check(
        'the next batch picks up where the previous one stopped',
        f'b-hoi-{resume_turn} ' in next_digest or f'b-dap-{resume_turn - 1} ' in next_digest,
    )
learner._leftover = {}

# The plan pause is the only thing that holds back an automatic batch.
runs = []


async def fake_run_once(brain, reason='manual', **_kw):
    runs.append((brain, reason))
    return {'ok': True}


real_run_once = learner.run_once
real_start_batch = learner.start_batch
learner.run_once = fake_run_once
learner._pending.clear()
learner._pending['brain'] = pending(2, 16 * 60)
set_codex_window(92, 3600)
asyncio.run(learner.start_batch('brain'))
check(
    'with the plan almost used up the batch waits and its turns stay queued',
    runs == [] and 'brain' in learner._pending,
    runs,
)
check('the reason is logged once', '5' in learner.read_config()['_state'].get('hold_logged', ''))
set_codex_window(5, 3600)
asyncio.run(learner.start_batch('brain'))
check('after the reset it runs', runs == [('brain', 'auto')], runs)


def urgent_asked():
    return dict(pending(1, 0, urgent=True), asked=True)


# A batch that could not start is kept: it sits out what is left of the minimum gap once, or
# runs when the batch in progress ends.
runs.clear()
gap_cfg = learner.read_config()
min_gap = float(gap_cfg['rate'].get('min_interval_s', 90))
gap_cfg.setdefault('_state', {})['last_fork_ts'] = time.time() - min_gap + 0.3
learner.write_config(gap_cfg)
learner._pending['brain'] = urgent_asked()
asyncio.run(learner.start_batch('brain'))
check(
    'inside the minimum gap the batch waits out the remainder, then runs',
    runs == [('brain', 'auto')],
    runs,
)


async def start_while_locked():
    async with learner.lock:
        await learner.start_batch('brain')
    return list(runs)


runs.clear()
check(
    'while another batch holds the lock, start_batch leaves the queue to it',
    asyncio.run(start_while_locked()) == [],
    runs,
)
chained_starts = []


async def record_chained_start(brain):
    chained_starts.append(brain)


learner.start_batch = record_chained_start
learner._pending.clear()
learner._pending['brain'] = urgent_asked()
learner._pending['quiet'] = pending(3, 60)


async def finish_batch():
    learner._after_batch()
    await settle()


asyncio.run(finish_batch())
check(
    'when a batch ends, the next one an owner turn asked for starts right away (no timer)',
    chained_starts == ['brain'],
    chained_starts,
)


def returning(result):
    async def inner(*_args, **_kwargs):
        return result

    return inner


# A failed or stopped batch does not chain (Stop has to stop, and a broken engine must not chew
# through the queue); a successful one does, and the next still respects the minimum gap.
async def chained_after(result):
    chained_starts.clear()
    with instance_override(learner, '_run_once_inner', returning(result)):
        await real_run_once('brain')
    await settle()
    return list(chained_starts)


learner._pending['brain'] = urgent_asked()
check(
    'a failed or stopped batch does not start the next one',
    asyncio.run(chained_after({'ok': False, 'error': 'x'})) == [],
    chained_starts,
)
check(
    'a batch that ran starts the next one that was asked for',
    asyncio.run(chained_after({'ok': True})) == ['brain'],
    chained_starts,
)
check(
    'the chained batch still waits out the minimum gap after the previous one',
    learner._rate_wait(learner.read_config()) > 60,
)
learner._last_batch_end = 0.0


async def chained_after_curator():
    chained_starts.clear()
    with instance_override(learner, '_run_curator_inner', returning({'ok': True})):
        await learner.run_curator('brain')
    await settle()
    return list(chained_starts)


check(
    'a batch requested while the curator held the lock starts when the curator finishes',
    asyncio.run(chained_after_curator()) == ['brain'],
    chained_starts,
)

# Conversations that only had greetings since the last batch lose their counters after it.
learner._pending.clear()
learner._pending['brain'] = dict(pending(1, 0), convs={'own'})
learner._turns.clear()
learner._turns.update({('brain', 'own'): 2, ('brain', 'hi-only'): 3, ('other', 'x'): 1})
with instance_override(learner, '_build_digest', lambda *_a, **_kw: ''):
    asyncio.run(learner._run_once_inner('brain', reason='auto'))
check(
    'a batch clears the greeting-only counters of its own brain',
    learner._turns == {('other', 'x'): 1},
    learner._turns,
)
learner._turns.clear()

# A queue file in an odd shape costs the queue, never the server.
MALFORMED_QUEUES = (
    'null',
    '[]',
    '"x"',
    '{"turns": 5}',
    '{"pending": {"b": {"convs": [["x"]]}}}',
    '{"pending": []}',
    '{"owner_ts": [1]}',
    '{',
)
load_errors = []
for queue_text in MALFORMED_QUEUES:
    learner.queue_path.write_text(queue_text, encoding='utf-8')
    try:
        type(learner)(learner.deps)
    except Exception as exc:  # noqa: BLE001
        load_errors.append((queue_text, repr(exc)))
check('a damaged or odd queue file does not take the server down', load_errors == [], load_errors)
learner.queue_path.unlink()
learner.start_batch = real_start_batch
learner.run_once = real_run_once
learner._pending.clear()

# ==== Part 6: text-only side calls carry no preset and no tool schema ====
engine_kwargs = {}


class RecordingCli:
    def __init__(self, **kwargs):
        engine_kwargs.update(kwargs)
        self.disallowed_tools = None
        self.mcp_config = None
        self.mcp_strict = False
        self.system_prompt_raw = False


with patched(main, claude_engine=lambda **kwargs: RecordingCli(**kwargs)):
    text_only = main._reply_policy_sandbox_engine(
        'Answer with JSON.', 'next-prompt', cwd_name='t_bare'
    )
    agent_turn = main._reply_policy_sandbox_engine(
        'Agent turn.', 'team', cwd_name='t_full', bare=False
    )
check(
    'a text-only call strips every tool schema from the request',
    text_only.disallowed_tools[0] == '*',
)
check(
    '...and sends its own prompt in place of the claude_code preset',
    text_only.system_prompt_raw is True,
)
check(
    'the named deny list remains as a second barrier',
    all(tool in text_only.disallowed_tools for tool in ('Bash', 'Read', 'Skill')),
)
check('the permission gate still refuses every call', bool(engine_kwargs.get('allowed_tools')))
check(
    'an agent-style turn keeps the preset',
    '*' not in agent_turn.disallowed_tools and agent_turn.system_prompt_raw is False,
)

# ==== Part 7: the Models page shows Automatic and the way back to it ====
console_js = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')
check(
    'the background block shows Automatic with both models',
    'models.bg_auto_sub' in console_js and 'bgCfg.light' in console_js,
)
check(
    'the picker offers an Automatic row that saves {auto: true}',
    'data-bgauto' in console_js and 'save({ auxiliary: { auto: true } })' in console_js,
)
AUTO_LABEL_KEYS = ('models.bg_auto', 'models.bg_auto_sub', 'models.bg_auto_pick')
for locale in ('vi', 'en'):
    strings = json.loads(
        (ROOT / 'dashboard' / 'i18n' / f'{locale}.json').read_text(encoding='utf-8')
    )
    check(
        f'Automatic labels exist ({locale}) and the short one fits on a single line',
        all(strings.get(key) for key in AUTO_LABEL_KEYS)
        and len(strings['models.bg_auto_sub']) < 100,
    )

if failed:
    print(f'\nFAIL - {len(failed)} check(s)')
    raise SystemExit(1)
print('\nOK - auto_background: all pass')
