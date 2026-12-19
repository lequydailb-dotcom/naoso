"""Naota Core's self-tuning loop: one loop, many knobs.

    python tests/run.py core_loop

The brief: improve Naota together with Naota Core so it scales by itself, costs no performance and
keeps getting better with use. What is pinned here:

1. Any part of Naota can register a knob. The loop treats every knob alike: one step at a time,
   inside its bounds, never while the owner holds it, at most once a day, logged, announced, and
   undoable.
2. The first knob that is not a model: how many queued turns are needed before a learning batch.
   Plain code moves it according to how many recent batches learned nothing.
3. A memory Naota learned alone and the owner later deleted counts against the learner.
4. Lessons about HOW to learn belong to Naota Core: the owner teaches one in chat
   (`naota_tune op=teach`), each learning batch reads them first, and they are listed and revoked
   like any assistant's lessons.
5. The owner's view: one status and one undo, covering knobs and background-job models.

No network, no engine.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile
import time

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-core-loop-'))
os.environ['NAOTA_AUTO_BACKGROUND_PAUSED'] = '1'

import core_loop as cl  # noqa: E402
import job_scorecard as sc  # noqa: E402

failures = []


def check(label, passed, detail=''):
    verdict = 'ok   ' if passed else 'FAIL '
    note = f'  {detail}' if detail and not passed else ''
    print(verdict + label + note)
    if not passed:
        failures.append(label)


def make_knob(knob_id, title, english, rule, read, write, **extra):
    """Register a 0..3 (or custom) knob; `extra` carries lo/hi/default/frozen overrides."""
    bounds = {'lo': 0, 'hi': 3, 'default': 0}
    bounds.update(extra)
    return cl.register(
        cl.Knob(
            id=knob_id,
            title_vi=title,
            title_en=english,
            read=read,
            write=write,
            rule=rule,
            **bounds,
        )
    )


# ============================================================
# 1. The loop itself, driven through a knob made for the test
# ============================================================
sc.reset_for_tests()
cl.reset_for_tests()
state = {'value': 2, 'held': False, 'proposal': None}
announcements = []
cl.on_change = announcements.append
make_knob(
    't.knob',
    'Núm thử',
    'Test knob',
    read=lambda: state['value'],
    write=lambda new: state.__setitem__('value', new),
    rule=lambda current: state['proposal'],
    lo=1,
    hi=4,
    default=2,
    frozen=lambda: state['held'],
)
start = time.time()

check('a rule with nothing to say moves nothing', cl.tick(now=start) == [] and state['value'] == 2)
state['proposal'] = (4, 'bốn trong năm mẻ rỗng')
first_moves = cl.tick(now=start)
check(
    'a rule moves its knob ONE step, whatever it asked for',
    state['value'] == 3
    and len(first_moves) == 1
    and (first_moves[0]['old'], first_moves[0]['new'], first_moves[0]['actor']) == (2, 3, 'rule'),
    first_moves,
)
check(
    'the move is announced once, with the reason and a number to undo it',
    len(announcements) == 1
    and announcements[0]['why'] == 'bốn trong năm mẻ rỗng'
    and announcements[0]['id'].startswith('k'),
)
check(
    'the same rule cannot move it again the same day',
    cl.tick(now=start + 3600) == [] and state['value'] == 3,
)
check(
    'a day later it may',
    len(cl.tick(now=start + cl.COOLDOWN_S + 1)) == 1 and state['value'] == 4,
)
check(
    'the knob never leaves its bounds',
    cl.tick(now=start + 3 * cl.COOLDOWN_S) == [] and state['value'] == 4,
)

state['proposal'] = (1, 'xuống')
state['held'] = True
check(
    'a knob the owner holds is left alone by the rule',
    cl.tick(now=start + 5 * cl.COOLDOWN_S) == [] and state['value'] == 4,
)
state['held'] = False
owner_move = cl.change('t.knob', 1, 'owner', 'chủ dặn')
check(
    'the owner may jump more than one step, at any time',
    owner_move and state['value'] == 1 and owner_move['actor'] == 'owner',
)
check(
    'an unknown knob or actor is refused',
    cl.change('no.such', 2, 'rule') is None and cl.change('t.knob', 2, 'guest') is None,
)
check('setting the value it already has is not a change', cl.change('t.knob', 1, 'owner') is None)

state['proposal'] = (2, 'lên')
check(
    'what the owner set stands: no rule touches that knob for a month',
    cl.tick(now=start + 6 * cl.COOLDOWN_S) == [] and state['value'] == 1,
)
rule_moves = cl.tick(now=time.time() + cl.HOLD_AFTER_OWNER_S + 6 * cl.COOLDOWN_S)
undone = cl.undo(rule_moves[0]['id'])
check(
    'a move can be undone by its number',
    undone and state['value'] == 1 and undone['value'] == 1,
    undone,
)
check('the same move cannot be undone twice', cl.undo(rule_moves[0]['id']) is None)
check(
    'after an undo the rule leaves that knob alone for two weeks',
    cl.tick(now=start + 8 * cl.COOLDOWN_S) == [] and state['value'] == 1,
)
after_hold = time.time() + cl.HOLD_AFTER_OWNER_S + cl.HOLD_AFTER_UNDO_S + 9 * cl.COOLDOWN_S
check(
    'and may move it again once the hold is over',
    len(cl.tick(now=after_hold)) == 1 and state['value'] == 2,
)
state['value'], state['proposal'] = 1, None

snapshot = cl.status()
first_knob = snapshot['knobs'][0]
check(
    'status lists every knob with its value and bounds, and the recent moves',
    first_knob['knob'] == 't.knob'
    and first_knob['value'] == 1
    and (first_knob['min'], first_knob['max']) == (1, 4)
    and snapshot['knob_changes']
    and snapshot['knob_changes'][0]['id'].startswith('k'),
    snapshot,
)
check(
    'a knob under hold is shown as not tuning itself right now',
    first_knob['self_tuning'] is False,
)

# one rule that raises must not prevent the others from running
make_knob(
    't.broken',
    'Hỏng',
    'Broken',
    read=lambda: 0,
    write=lambda new: None,
    rule=lambda current: 1 / 0,
)
healthy = {'value': 0}
make_knob(
    't.ok',
    'Ổn',
    'Fine',
    read=lambda: healthy['value'],
    write=lambda new: healthy.__setitem__('value', new),
    rule=lambda current: (current + 1, 'thử'),
)
cl.tick(now=start)
check('one broken rule does not stop the others', healthy['value'] == 1)

# cool-downs and holds are stored, so they outlive a restart
healthy_before = healthy['value']
cl._loaded[0] = False
cl._last_move.clear()
cl._held.clear()
cl._ensure_table()
check(
    'after a restart a rule still cannot redo a move the owner undid, nor move twice in a day',
    cl._held.get('t.knob', 0) > time.time()
    and 't.ok' in cl._last_move
    and healthy['value'] == healthy_before,
)
cl.on_change = None

# ============================================================
# 2. The first real knob: turns required before a learning batch
# ============================================================
import main  # noqa: E402
import config as cfgmod  # noqa: E402
import job_tune  # noqa: E402
import memory_control  # noqa: E402

learner = main.learn_feature
check(
    "main registers the learning knob with Naota Core's loop",
    any(
        knob.id == 'learn.min_turns'
        and knob.rule is not None
        and (knob.lo, knob.hi, knob.default) == (1, 4, 1)
        for knob in cl.knobs()
    ),
)


def pending_entry(turns, idle_seconds, urgent=False, started_seconds_ago=None):
    """A queued-turns record as the learner keeps it per brain."""
    entry = {
        'count': turns,
        'dense': False,
        'urgent': urgent,
        'last_ts': time.time() - idle_seconds,
        'convs': {'s1'},
    }
    if started_seconds_ago is not None:
        entry['first_ts'] = time.time() - started_seconds_ago
    return entry


learner.set_min_turns(3)
learner_cfg = learner.read_config()
check(
    'below the bar a quiet brain does not start a batch, the turns stay queued',
    not learner._should_fire(learner_cfg, pending_entry(2, 20 * 60)),
)
check('at the bar it does', learner._should_fire(learner_cfg, pending_entry(3, 20 * 60)))
check(
    "'ghi nhớ giúp' ignores the bar",
    learner._should_fire(learner_cfg, pending_entry(1, 40, urgent=True)),
)
check(
    'so does the 2-hour bound',
    learner._should_fire(learner_cfg, pending_entry(1, 60, started_seconds_ago=121 * 60)),
)
learner.set_min_turns(99)
check('the value is kept inside its bounds', learner.min_turns() == 4)
learner.set_min_turns(1)


def set_batch_history(outcomes):
    """Overwrite the record of recent batches (1 = learned something, 0 = nothing)."""
    stored = learner.read_config()
    stored.setdefault('_state', {})['yield'] = list(outcomes)
    learner.write_config(stored)


set_batch_history([0, 0, 0, 1, 0])
check('fewer than six batches say nothing', learner.min_turns_rule(1) is None)
set_batch_history([0, 0, 0, 1, 0, 0, 0, 0])
proposal = learner.min_turns_rule(1)
check(
    'three in four batches learned nothing: wait for one more turn',
    proposal and proposal[0] == 2 and '7/8' in proposal[1],
    proposal,
)
check('at the top of the range it stops', learner.min_turns_rule(4) is None)
set_batch_history([1, 1, 1, 0, 1, 1, 1, 1])
proposal = learner.min_turns_rule(3)
check(
    'nearly every batch learned something and the bar was raised: lower it again',
    proposal and proposal[0] == 2,
    proposal,
)
check('at the default it does not go lower', learner.min_turns_rule(1) is None)
set_batch_history([1, 0, 1, 0, 1, 0])
check('a mixed record moves nothing', learner.min_turns_rule(2) is None)

# end to end through the loop
cl._last_move.pop('learn.min_turns', None)
cl._held.pop('learn.min_turns', None)
set_batch_history([0] * 8)
owner_notices = []


async def fake_notify_owner(owner_chat, text, **kw):
    owner_notices.append(text)
    return (True, '')


original_notify = main._notify_owner
main._notify_owner = fake_notify_owner


async def tick_inside_event_loop():
    main._MAIN_LOOP[0] = asyncio.get_running_loop()
    result = await asyncio.to_thread(cl.tick)
    await asyncio.sleep(0.05)
    return result


loop_moves = asyncio.run(tick_inside_event_loop())
check(
    "the loop moves the learning knob from the batches' record",
    learner.min_turns() == 2 and len(loop_moves) == 1,
    loop_moves,
)
check('the evidence starts over after a move', learner.read_config()['_state']['yield'] == [])
check(
    'the owner gets one quiet notice with the reason and the way back',
    len(owner_notices) == 1
    and '8/8' in owner_notices[0]
    and loop_moves[0]['id'] in owner_notices[0],
    owner_notices,
)

# a batch writes down whether it learned anything
model_reply = {'text': '{"facts": [], "wiki": [], "notes": "không có gì mới"}'}
sent_prompts = []


async def fake_spawn_readonly(brain, prompt, cfg_, tag='learn'):
    sent_prompts.append(prompt)
    return model_reply['text']


class FakeSessionStore:
    def get_messages(self, sid):
        return [
            {
                'role': 'user',
                'content': 'anh thích báo cáo ngắn gọn buổi sáng, có so sánh kỳ trước ' * 3,
            },
            {
                'role': 'assistant',
                'content': 'Em đã ghi nhận cách anh muốn nhận báo cáo buổi sáng.' * 3,
            },
        ]

    def list_sessions(self, **kw):
        return [{'id': 's1'}]


original_spawn = learner._spawn_readonly
original_store = learner.deps.sessions_store
learner._spawn_readonly = fake_spawn_readonly
learner.deps.sessions_store = FakeSessionStore()


def run_automatic_batch():
    learner._pending['brain'] = {
        'count': 3,
        'dense': False,
        'urgent': False,
        'last_ts': 0.0,
        'convs': {'s1'},
    }
    return asyncio.run(learner.run_once('brain', reason='auto'))


batch_result = run_automatic_batch()
check(
    'an automatic batch that learned nothing is counted as empty',
    batch_result.get('ok') and learner.read_config()['_state']['yield'] == [0],
    (batch_result, learner.read_config()['_state'].get('yield')),
)
asyncio.run(learner.run_once('brain', reason='manual'))
check(
    'a batch the owner started by hand is not evidence',
    learner.read_config()['_state']['yield'] == [0],
)

# ============================================================
# 3. Lessons about how to learn belong to Naota Core
# ============================================================
BRAIN_ROOT = main._brain_root('brain')


def call_tune(**args):
    return json.loads(job_tune.run(args, BRAIN_ROOT))


check(
    "with no lesson the learner's prompt is untouched",
    main._learning_lessons_block('brain') == '',
)
taught = call_tune(
    op='teach', text='đừng ghi doanh thu từng ngày thành ghi nhớ, đó là số liệu sống'
)
check(
    'the owner teaches one in chat',
    taught.get('ok') and taught['lesson'].startswith('L'),
    taught,
)
check('an empty lesson is refused', call_tune(op='teach', text='  ')['ok'] is False)
lessons_block = main._learning_lessons_block('brain')
check(
    'Naota Core holds it for this brain',
    'doanh thu từng ngày' in lessons_block and lessons_block.startswith('=== BÀI HỌC VỀ CÁCH HỌC'),
)

# a Core lesson on another subject must not be handed to the learner
main.agent_lessons.add(
    main._resonance_store(),
    agent_key=main._core_lesson_key('brain', register=True),
    scope='*',
    kind='speak',
    text='trả lời chủ thật ngắn',
    source='owner',
    by='owner',
)
check(
    'only lessons about learning reach the learner',
    'thật ngắn' not in main._learning_lessons_block('brain'),
)

sent_prompts.clear()
run_automatic_batch()
check(
    'every learning batch reads them first',
    sent_prompts
    and sent_prompts[-1].startswith('=== BÀI HỌC VỀ CÁCH HỌC')
    and 'doanh thu từng ngày' in sent_prompts[-1],
)

tune_status = call_tune(op='status')
check(
    'status shows the lessons, the knobs and their moves in one answer',
    tune_status['ok']
    and any('doanh thu' in lesson['text'] for lesson in tune_status['learning_lessons'])
    and any(knob['knob'] == 'learn.min_turns' for knob in tune_status['knobs'])
    and 'knob_changes' in tune_status,
    tune_status.keys(),
)

import memory_chat  # noqa: E402

lesson_listing = memory_chat.run({'op': 'lessons', 'agent': 'Naota Core'}, BRAIN_ROOT)
check(
    "they are listed like any assistant's lessons",
    'doanh thu từng ngày' in lesson_listing,
    lesson_listing[:200],
)
lesson_id = taught['lesson']
revoke_output = memory_chat.run(
    {'op': 'lesson_revoke', 'agent': 'naota-core', 'id': lesson_id}, BRAIN_ROOT
)
check(
    'and revoked the same way',
    not revoke_output.startswith('ERROR')
    and 'doanh thu' not in main._learning_lessons_block('brain'),
    revoke_output,
)

learner._spawn_readonly = original_spawn
learner.deps.sessions_store = original_store

# ============================================================
# 4. A learned memory the owner deletes counts against the learner
# ============================================================
feedback_calls = []
original_feedback = sc.feedback
sc.feedback = lambda job, good, note='': feedback_calls.append((job, good, note)) or True
memory_dir = main._brain_memory_dir('brain')
facts_dir = memory_dir / 'facts'
facts_dir.mkdir(parents=True, exist_ok=True)
(facts_dir / 'hoc-sai.md').write_text(
    '---\ntype: business\nprovenance: user\norigin: naota-learned\ncreated: 2026-11-01\n---\nDoanh thu 9/11 là 12 triệu.\n',
    encoding='utf-8',
)
(facts_dir / 'chu-tu-ghi.md').write_text(
    '---\ntype: preference\ncreated: 2026-11-01\n---\nAnh thích báo cáo ngắn.\n', encoding='utf-8'
)
forgotten = memory_control.forget_memory(memory_dir, 'hoc-sai')
check(
    'forgetting still returns what it always did',
    set(forgotten) == {'slug', 'title', 'index_line_removed'},
)
check(
    'a memory Naota had learned itself counts as a failure of the learner',
    feedback_calls == [('learn', False, 'chủ xoá ghi nhớ: hoc-sai')],
    feedback_calls,
)
memory_control.forget_memory(memory_dir, 'chu-tu-ghi')
check(
    'a memory the owner or a chat wrote says nothing about the learner',
    len(feedback_calls) == 1,
)
sc.feedback = original_feedback

# ============================================================
# 5. The owner's side
# ============================================================
owner_set = call_tune(op='set', knob='learn.min_turns', value=3)
check('the owner sets a knob by talking', owner_set['ok'] and learner.min_turns() == 3, owner_set)
check(
    'outside its bounds it is refused, with the range',
    call_tune(op='set', knob='learn.min_turns', value=9)['ok'] is False,
)
check(
    'an unknown knob is refused, with the list',
    'learn.min_turns' in call_tune(op='set', knob='nope', value=1).get('knobs', []),
)
owner_undo = call_tune(op='undo', id=owner_set['id'])
check('one undo for knobs', owner_undo['ok'] and learner.min_turns() == 2, owner_undo)
check(
    'and the same undo still takes a model change of the scorecard by its plain number',
    call_tune(op='undo', id=999999)['ok'] is False and call_tune(op='undo', id='')['ok'] is False,
)

core_role = (ROOT / 'system' / 'agents' / 'naota-core.md').read_text(encoding='utf-8')
check(
    "Naota Core's role says it keeps background work and learning, through naota_tune",
    'Background work and self-learning' in core_role and '`naota_tune`' in core_role,
)
tune_plugin = (ROOT / 'system' / 'plugins' / 'naota-tune' / 'plugin.py').read_text(encoding='utf-8')
check(
    'the tool describes teaching and knobs',
    'op=teach' in tune_plugin and 'op=set' in tune_plugin,
)
main._notify_owner = original_notify

if failures:
    print(f'\nFAIL - {len(failures)} check(s)')
    raise SystemExit(1)
print('\nOK - core_loop: all pass')
