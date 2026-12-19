"""Background jobs settle on their own model, judged by how their runs turn out.

    python tests/run.py job_scorecard

The owner's ask, kept here as the reason for the file: Naota has to work out for itself how to tune
the background models, toward getting the job done or toward spending fewer tokens as the owner
wants, instead of following a fixed scheme somebody wrote down. What is held in place:

1. The ladder rules in `job_scorecard.step`. A failure that is the model's fault moves the NEXT run
   one rung up; any other failure leaves the rung where it is. A streak of good runs tries one rung
   down; if that try fails the job goes back up and the rung tried becomes a floor. A job that can
   only report "it did not crash" is never lowered unless the owner asked to save.
2. What the owner says in chat through `naota_tune`: save, balanced or sure, for all jobs or one.
3. The engine layer asks the scorecard which model the running job gets, and reports which link of
   the fallback chain really answered: a pick the provider refused counts against its rung even
   when the job still got done.
4. Every runner reports a verdict: a learning batch, a loop's verify run, a Kanban acceptance check.
5. Each change is logged with its reason and can be undone. Choosing a background model by hand
   turns the whole thing off.

Nothing here reaches the network or a real engine; every engine is a fake.
"""

from _paths import ROOT  # noqa: E402
import asyncio
import json
import os
import tempfile
import time

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-scorecard-'))
os.environ['NAOTA_AUTO_BACKGROUND_PAUSED'] = '1'

import aux_engine  # noqa: E402
import job_scorecard as sc  # noqa: E402
import job_tune  # noqa: E402

failures = []


def check(label, passed, detail=''):
    suffix = '  ' + str(detail) if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


# --- Part 1: the ladder rules ---
check(
    'light work starts at the bottom, handed-over work in the middle',
    sc.start_index('light', 4, 'balanced') == 0 and sc.start_index('mid', 4, 'balanced') == 2,
)
check(
    "'save' starts handed-over work one rung lower, never below the bottom",
    sc.start_index('mid', 4, 'save') == 1
    and sc.start_index('light', 4, 'save') == 0
    and sc.start_index('mid', 2, 'save') == 0,
)
check(
    "'sure' starts one rung higher, never above MAIN",
    sc.start_index('light', 4, 'sure') == 1
    and sc.start_index('mid', 4, 'sure') == 3
    and sc.start_index('mid', 2, 'sure') == 1,
)
check(
    'the rung the main brain named as the starting point is used',
    sc.start_index('mid', 5, 'balanced', 1) == 1,
)
check('a ladder of one rung has nowhere to go', sc.start_index('mid', 1, 'sure') == 0)

RUNGS = 4
FRESH = {'idx': 1, 'floor': 0, 'floor_at': 0, 'streak': 0, 'probing': False}


def ladder_step(state, outcome, cause='', intent='balanced', signal='strong'):
    return sc.step(state, outcome, cause, RUNGS, intent, signal)


def after_good_runs(count, state=None, intent='balanced', signal='strong'):
    state = dict(FRESH if state is None else state)
    for _ in range(count):
        state = ladder_step(state, 'ok', intent=intent, signal=signal)
    return state


state = ladder_step(FRESH, 'fail', 'model')
check(
    'a failure of the model climbs one rung',
    state['idx'] == 2 and state['moved'] == 'failed' and state['streak'] == 0,
)
state = ladder_step(FRESH, 'fail', 'other')
check(
    'a quota, sign-in or connection failure does not move the rung',
    state['idx'] == 1 and state['moved'] == '',
)
state = ladder_step(dict(FRESH, idx=3), 'fail', 'model')
check("the top rung (MAIN's model) is the ceiling", state['idx'] == 3 and state['moved'] == '')

state = after_good_runs(5)
check('five good runs: not yet', state['idx'] == 1 and not state['probing'])
state = ladder_step(state, 'ok')
check(
    'the sixth good run in a row tries one rung lower',
    state['idx'] == 0 and state['probing'] and state['moved'] == 'probe',
)
probe_held = ladder_step(state, 'ok')
check(
    'the try worked: the lower rung stays',
    probe_held['idx'] == 0 and not probe_held['probing'] and probe_held['moved'] == '',
)
probe_failed = ladder_step(state, 'fail', 'model')
check(
    'the try failed: back up, and that rung becomes the floor',
    probe_failed['idx'] == 1
    and probe_failed['floor'] == 1
    and probe_failed['moved'] == 'probe_failed',
)
above_floor = after_good_runs(20, state=probe_failed)
check('the floor is not tried again', above_floor['idx'] == 1 and not above_floor['probing'])
month_old_floor_at = time.time() - (sc.FLOOR_DAYS + 1) * 86400
stale_floor = dict(probe_failed, floor_at=month_old_floor_at, streak=10)
check(
    'a floor is forgotten after a month: models and jobs change',
    ladder_step(stale_floor, 'ok')['moved'] == 'probe',
)

state = after_good_runs(3, intent='save', signal='weak')
check(
    "'save': three good runs are enough, a weak signal too", state['idx'] == 0 and state['probing']
)
state = after_good_runs(30, signal='weak')
check("a job whose only signal is 'it did not crash' is not lowered on its own", state['idx'] == 1)
state = after_good_runs(30, intent='sure')
check("'sure' never tries lower", state['idx'] == 1)

# --- Part 2: one run, the engine layer, and the fallback chain ---
# MAIN's own model, "m-main", sits above these three rungs.
LADDER = ['m-light', 'm-mid', 'm-heavy']
SETTINGS = {
    'model': {
        'order': ['anthropic-cli'],
        'profiles': {'anthropic-cli': {'model': 'm-main', 'reasoning': 'off'}},
        'defaults': {'anthropic-cli': {'model': 'm-main', 'reasoning': 'off'}},
        'auxiliary': {'auto': True},
        'auto_background': {
            'anthropic-cli': {'light': 'm-light', 'mid': 'm-mid', 'ladder': LADDER}
        },
    }
}


def copy_settings():
    return json.loads(json.dumps(SETTINGS))


def model_for(tag, settings=SETTINGS):
    return aux_engine.read_spec(settings, tag=tag)['model']


def scored_jobs():
    return {row['job'] for row in sc.status(100)['jobs']}


sc.reset_for_tests()
check(
    "no job running: the tier's starting rung",
    model_for('learn') == 'm-light' and model_for('reminder') == 'm-mid',
)
sc.set_intent('sure')
check(
    "the owner said 'sure': every tier starts one rung higher",
    model_for('learn') == 'm-mid' and model_for('reminder') == 'm-heavy',
)
sc.set_intent('save')
check(
    "the owner said 'save': handed-over work starts one rung lower",
    model_for('reminder') == 'm-light' and model_for('learn') == 'm-light',
)
sc.set_intent('balanced')

with sc.run('reminder:r1', 'reminder', 'Báo cáo 7 giờ') as card:
    first_pick = model_for('reminder')
    second_pick = model_for('reminder')
    card.fail(sc.CAUSE_MODEL, 'báo cáo rỗng')
check(
    "a new job starts on its tier's rung, and one run keeps one model",
    first_pick == second_pick == 'm-mid',
)
with sc.run('reminder:r1', 'reminder') as card:
    after_model_failure = model_for('reminder')
    card.fail(sc.CAUSE_OTHER, 'hết hạn mức')
check('after a failure of the model the NEXT run is one rung up', after_model_failure == 'm-heavy')
with sc.run('reminder:r1', 'reminder') as card:
    after_other_failure = model_for('reminder')
    card.ok()
check(
    "a failure that was not the model's leaves the job where it was",
    after_other_failure == 'm-heavy',
)
with sc.run('reminder:r2', 'reminder', 'Việc khác') as card:
    second_job_pick = model_for('reminder')
check('each job has its own rung', second_job_pick == 'm-mid')
with sc.run('reminder:r3', 'reminder') as card:
    model_for('reminder')
check('no verdict leaves no trace', 'reminder:r3' not in scored_jobs())

picked_by_hand = copy_settings()
picked_by_hand['model']['auxiliary'] = {
    'provider': 'anthropic-cli',
    'model': 'm-main',
    'auto': False,
}
with sc.run('reminder:hand', 'reminder') as card:
    hand_pick = model_for('reminder', picked_by_hand)
    card.fail(sc.CAUSE_MODEL)
check(
    'a background model picked by hand: the scorecard is not asked and records nothing',
    hand_pick == 'm-main' and 'reminder:hand' not in scored_jobs(),
)

before_ladder = copy_settings()
before_ladder['model']['auto_background'] = {'anthropic-cli': {'light': 'm-light', 'mid': 'm-mid'}}
check(
    'picks from before the ladder existed still work',
    model_for('learn', before_ladder) == 'm-light',
)


class ScriptedLink:
    """One link of the fallback chain: a model name and the events it streams back."""

    provider = 'anthropic-cli'

    def __init__(self, model, events):
        self.model = model
        self.events = events

    def is_available(self):
        return True

    async def query(self, prompt):
        for event in self.events:
            yield event


def run_through_chain(job, links, verdict='ok'):
    """Run one scored loop job through a fallback chain; return (planned model, events, card)."""

    async def scenario():
        with sc.run(job, 'loop', job) as card:
            planned = model_for('loop')
            events = [event async for event in aux_engine._FallbackChain(links).query('x')]
            if verdict == 'ok':
                card.ok()
            else:
                card.fail()
            return planned, events, card

    return asyncio.run(scenario())


def next_loop_pick(job):
    with sc.run(job, 'loop'):
        return model_for('loop')


FINAL = {'type': 'final', 'content': 'xong', 'tokens_in': 900, 'tokens_out': 100}
planned, _, card = run_through_chain('loop:a', [ScriptedLink('m-mid', [FINAL])])
check(
    'the chain tells the scorecard who answered and what it cost',
    card.answered == 'm-mid' and card.tokens == 1000,
)
missing_model = {'type': 'error', 'content': 'The model `m-mid` does not exist'}
planned, _, card = run_through_chain(
    'loop:b', [ScriptedLink('m-mid', [missing_model]), ScriptedLink('m-main', [FINAL])]
)
asyncio.run(asyncio.sleep(0))
following = next_loop_pick('loop:b')
check(
    'a pick the provider refused counts against that rung, though MAIN got the job done',
    planned == 'm-mid' and card.answered == 'm-main' and following == 'm-heavy',
    (planned, card.answered, following),
)
aux_engine._COOLDOWN.clear()
out_of_quota = {'type': 'error', 'content': '429 usage limit reached'}
planned, _, card = run_through_chain(
    'loop:c', [ScriptedLink('m-mid', [out_of_quota]), ScriptedLink('m-main', [FINAL])]
)
following = next_loop_pick('loop:c')
check(
    'a pick that was only out of quota is not held against the model',
    following == 'm-mid',
    following,
)
aux_engine._COOLDOWN.clear()


# --- Part 3: the owner's side through naota_tune: intent, feedback, undo ---
def tune(**args):
    return json.loads(job_tune.run(args))


status = tune(op='status')
check(
    'status lists the jobs with their model and record',
    status['ok']
    and any(
        row['job'] == 'reminder:r1' and row['model'] == 'm-heavy' and row['fails'] == 1
        for row in status['jobs']
    ),
    status,
)
check(
    'status shows the change with its reason',
    any(
        change['job'] == 'reminder:r1'
        and change['why'] == 'failed'
        and change['from_model'] == 'm-mid'
        for change in status['changes']
    ),
)
check('an unknown op is refused', tune(op='delete')['ok'] is False)
check('an unknown level is refused', tune(op='intent', level='cheap')['ok'] is False)

reply = tune(op='intent', level='save')
check(
    "'tiết kiệm giúp anh' is recorded for every job",
    reply['ok'] and sc.intent() == 'save' and reply['applies_to'] == 'mọi việc nền',
)
reply = tune(op='intent', level='sure', job='báo cáo 7 giờ')
check(
    "'việc này phải thật chắc' is recorded for that job only, found by the owner's own words",
    reply['ok'] and sc.intent('reminder:r1') == 'sure' and sc.intent('reminder:r2') == 'save',
    reply,
)
with sc.run('reminder:r1', 'reminder') as card:
    sure_pick = model_for('reminder')
check('a job told to be sure starts over from the higher rung', sure_pick == 'm-heavy')
tune(op='intent', level='balanced')
check(
    'a name that fits no job is said so',
    tune(op='feedback', job='không có việc này', good=False)['ok'] is False,
)

with sc.run('reminder:r2', 'reminder', 'Việc khác') as card:
    model_for('reminder')
    card.ok()
reply = tune(op='feedback', job='việc khác', good=False, note='số liệu sai')
check(
    "'kết quả việc đó sai rồi' sends the job one rung up for its next run",
    reply['ok'] and reply['model_next_run'] == 'm-heavy',
    reply,
)
r2_change = next(c for c in tune(op='status')['changes'] if c['job'] == 'reminder:r2')
undo_reply = tune(op='undo', id=r2_change['id'])
with sc.run('reminder:r2', 'reminder') as card:
    pick_after_undo = model_for('reminder')
check(
    'a change can be undone, by its number',
    undo_reply['ok'] and undo_reply['model'] == 'm-mid' and pick_after_undo == 'm-mid',
    undo_reply,
)
check(
    'the same change cannot be undone twice',
    tune(op='undo', id=r2_change['id'])['ok'] is False,
)

# The notice the owner gets when a job changes rung.
announced = []
sc.on_change = announced.append
with sc.run('reminder:r9', 'reminder', 'Gửi tin sáng') as card:
    model_for('reminder')
    card.fail(sc.CAUSE_MODEL, 'không trả gì')
check(
    'a move is announced once, with the job, both models and the reason',
    len(announced) == 1
    and announced[0]['label'] == 'Gửi tin sáng'
    and (announced[0]['from_model'], announced[0]['to_model']) == ('m-mid', 'm-heavy')
    and announced[0]['why'] == 'failed',
    announced,
)
sc.on_change = None


# --- Part 4: everything survives a restart ---
def model_per_job():
    return {row['job']: row['model'] for row in sc.status(100)['jobs']}


before_restart = model_per_job()
sc.reset_for_tests()
after_restart = model_per_job()
check(
    'jobs keep their rung across a restart',
    before_restart and before_restart == after_restart,
    (before_restart, after_restart),
)
check(
    'and so does what the owner asked for',
    sc.intent() == 'balanced' and sc.intent('reminder:r1') == 'sure',
)

# --- Part 5: each runner hands in its verdict ---
import inspect  # noqa: E402
import learn  # noqa: E402
import reminders  # noqa: E402
import self_improve  # noqa: E402
import tasks  # noqa: E402

source = inspect.getsource(learn.LearnFeature)
check(
    "a learning batch is scored: unreadable JSON is the model's fault, an engine that will not start is not",
    'from job_scorecard import run as scored' in source
    and "with scored('learn', 'learn'" in source
    and 'card.fail(job_scorecard.CAUSE_MODEL' in source
    and 'card.fail(job_scorecard.CAUSE_OTHER' in source
    and 'card.ok()' in source,
)
source = inspect.getsource(self_improve)
check(
    'a loop is scored by its own verify run',
    "job_scorecard.run(f'loop:{slug}@{brain}', 'loop'" in source
    and 'if verify_failed:' in source
    and '_score.fail(job_scorecard.CAUSE_MODEL, verify_line' in source,
)
source = inspect.getsource(reminders)
check(
    "a reminder is scored: nothing returned is the model's fault, an engine error is not, a stopped run says nothing",
    'job_scorecard.run(f"reminder:' in source
    and 'if rid in self._stopped:' in source
    and "rid = rem.get('id')" in source
    and 'score.fail(job_scorecard.CAUSE_OTHER' in source,
)
source = inspect.getsource(tasks)
check(
    "a Kanban job is scored by route, after its acceptance check, which runs outside the job's own rung",
    "job_scorecard.run(f'kanban:" in source
    and 'settle=False' in source
    and "if how in ('ai', 'heuristic') or (how == 'empty' and not verdict):" in source
    and 'job_scorecard.settle(score)' in source,
)

# A whole learning batch, with a fake engine standing in.
os.environ['NAOTA_AUTO_BACKGROUND_PAUSED'] = '1'
import main  # noqa: E402
import config as cfgmod  # noqa: E402

stored_settings = cfgmod.read_settings()
stored_settings['model'].update(copy_settings()['model'])
cfgmod.write_settings(stored_settings)
sc.reset_for_tests()
learner = main.learn_feature
ENGINE_REPLY = {'out': 'this is not json at all'}
BATCH_MODELS = []


async def fake_spawn(brain, prompt, cfg_, tag='learn'):
    BATCH_MODELS.append(aux_engine.read_spec(tag=tag)['model'])
    return ENGINE_REPLY['out']


class OneSessionStore:
    """A session store holding one short chat about how the owner likes the morning report."""

    def get_messages(self, sid):
        owner_text = 'anh thích báo cáo ngắn gọn buổi sáng, có so sánh kỳ trước ' * 3
        answer_text = 'Em đã ghi nhận cách anh muốn nhận báo cáo buổi sáng.' * 3
        return [
            {'role': 'user', 'content': owner_text},
            {'role': 'assistant', 'content': answer_text},
        ]

    def list_sessions(self, **kw):
        return [{'id': 's1'}]


real_spawn = learner._spawn_readonly
real_store = learner.deps.sessions_store
learner._spawn_readonly = fake_spawn
learner.deps.sessions_store = OneSessionStore()
try:
    first_batch = asyncio.run(learner.run_once('brain', reason='manual'))
    ENGINE_REPLY['out'] = '{"facts": [], "wiki": [], "notes": "không có gì mới"}'
    second_batch = asyncio.run(learner.run_once('brain', reason='manual'))
finally:
    learner._spawn_readonly = real_spawn
    learner.deps.sessions_store = real_store
check(
    'a batch whose answer is not the JSON asked for fails and counts against the model',
    first_batch.get('ok') is False and BATCH_MODELS[0] == 'm-light',
    (first_batch, BATCH_MODELS),
)
NOTICES = []


async def fake_notify(owner_chat, text, **kw):
    NOTICES.append(text)
    return (True, '')


async def announce_one_change():
    main._scorecard_changed(
        {
            'id': 7,
            'job': 'reminder:x',
            'label': 'Báo cáo 7 giờ',
            'from_model': 'm-light',
            'to_model': 'm-mid',
            'why': 'failed',
        }
    )
    await asyncio.sleep(0.01)


real_notify = main._notify_owner
main._notify_owner = fake_notify
asyncio.run(announce_one_change())
main._notify_owner = real_notify
check(
    'the bell notice names the job, both models, the reason and the way back',
    len(NOTICES) == 1
    and all(word in NOTICES[0] for word in ('Báo cáo 7 giờ', 'm-light', 'm-mid', '7'))
    and 'không đạt' in NOTICES[0],
    NOTICES,
)
check(
    'so the next batch runs one rung up, and its good result is recorded',
    BATCH_MODELS[1] == 'm-mid'
    and second_batch.get('ok') is True
    and next(row for row in sc.status()['jobs'] if row['job'] == 'learn')['runs'] == 2,
    (BATCH_MODELS, second_batch),
)

# --- Part 6: the tool belongs to the owner, and the bundled plugin offers it ---
import mcp_hub  # noqa: E402

check('a customer-facing bot never sees naota_tune', 'naota_tune' in mcp_hub.OWNER_ONLY_TOOLS)
plugin_source = (ROOT / 'system' / 'plugins' / 'naota-tune' / 'plugin.py').read_text(
    encoding='utf-8'
)
check(
    'the plugin registers the tool with the four operations',
    'ctx.register_tool(\n        "naota_tune"' in plugin_source
    and all(op in job_tune.OPS for op in ('status', 'intent', 'feedback', 'undo')),
)

if failures:
    print(f'\nFAIL - {len(failures)} check(s)')
    raise SystemExit(1)
print('\nOK - job_scorecard: all pass')
