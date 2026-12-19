"""Resonance M3: running a goal, keeping evidence, and the small scheduler.

    python tests/run.py resonance_mvp_run -v

Uses the real SQLite store with a FAKE engine (the aux_engine event contract) and a fake evidence
gate that honours the same contract as the EvidenceStore gate main.py builds. No real model is
called. Section names follow Task M3 of resonance-00-mvp.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import hashlib
import os
import sys
import tempfile
import time
from pathlib import Path

state_dir = tempfile.mkdtemp(prefix='naota-resonance-m3-')
os.environ['NAOTA_STATE_DIR'] = state_dir

import resonance as R  # noqa: E402
import resonance_store as RS  # noqa: E402

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


brain = str(Path(tempfile.mkdtemp(prefix='brain-m3-')).resolve())
(Path(brain) / 'Naota').mkdir(parents=True)
AGENT = RS.Principal('agent', 'naota', brain)
OWNER = RS.Principal('owner', 'owner', brain)
store = RS.GoalStore()
# A1: Resonance is switched on per agent, not per brain.
import _resonance_agent as RA  # noqa: E402

# A4 / D1: the owner approves the scope right after the goal is formed; see RA.preapprove.
RA.preapprove()


def switch(on: bool):
    """Resonance switch of the agent that owns every goal here (before A1 it was the brain's)."""
    if on:
        RA.enable(store, brain)
    else:
        RA.disable(store, brain)


switch(True)

EM_DASH = '\u2014'
USER = (
    'Từ danh sách việc sau, viết giúp anh một ghi chú tổng hợp trong Inbox: gọi thợ sửa máy lạnh, '
    'nộp báo cáo quý, mua quà sinh nhật mẹ. Việc nào gấp thì đưa lên đầu.'
)
# The model answer deliberately holds an em dash: the host must keep it out of brain files.
GOOD = (
    '# Việc đang dở\n\n1. Nộp báo cáo quý (gấp)\n2. Gọi thợ sửa máy lạnh\n3. Mua quà sinh nhật mẹ\n'
    f'\nGhi chú tổng hợp từ danh sách anh đưa {EM_DASH} xếp việc gấp lên đầu.\n'
)
GOOD_PLAIN = GOOD.replace(EM_DASH, '-')
summary_note = Path(brain) / 'Inbox' / 'viec-dang-do.md'


class Clock:
    """A clock that stays where the test puts it."""

    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeEngine:
    def __init__(self, text=GOOD, events=None, on_query=None):
        self.text = text
        self.events = events
        self.on_query = on_query
        self.queries = 0
        self.max_wall_s = None

    def is_available(self):
        return True

    async def query(self, prompt):
        self.queries += 1
        self.last_prompt = prompt
        if self.on_query:
            self.on_query()
        answer = {'type': 'final', 'content': self.text, 'tokens_in': 10, 'tokens_out': 20}
        for event in self.events or [answer]:
            yield event


class FakeEvidence:
    """Same contract as main.py's EvidenceStore gate: put returns an id, valid returns the item or None."""

    def __init__(self):
        self.items = {}
        self.broken = set()
        self.fail_put = False

    def put(self, goal, action_id, text, metadata):
        if self.fail_put:
            raise RuntimeError('evidence_encryption_unavailable')
        evidence_id = f'ev_{len(self.items) + 1}'
        self.items[evidence_id] = {
            'text': text,
            'content_hash': hashlib.sha256(text.encode('utf-8')).hexdigest(),
            'goal': goal.id,
            'action': action_id,
            'meta': dict(metadata or {}),
        }
        return evidence_id

    def valid(self, evidence_id):
        if evidence_id in self.broken:
            return None
        return self.items.get(evidence_id)


class Notes:
    """Records every owner notice instead of sending it."""

    def __init__(self):
        self.sent = []

    async def __call__(self, goal, kind, text, card=''):
        self.sent.append((goal.id, kind, text))
        self.cards = getattr(self, 'cards', []) + [card]
        return True

    def kinds_for(self, goal_id):
        return [kind for gid, kind, _ in self.sent if gid == goal_id]

    def texts_for(self, goal_id):
        return [(kind, text) for gid, kind, text in self.sent if gid == goal_id]


def artifact(description, **params):
    return {'description': description, 'evaluator': 'artifact_contract', 'params': params}


def summary_criteria():
    return [
        artifact(
            'Ghi chú tổng hợp có trong Inbox và có đủ ba việc',
            path='Inbox/viec-dang-do.md',
            min_chars=40,
            must_contain=['báo cáo quý', 'máy lạnh', 'sinh nhật'],
        )
    ]


def proposal(**overrides):
    base = {
        'understanding': 'Ghi chú tổng hợp việc đang dở trong Inbox, việc gấp lên đầu',
        'criteria': summary_criteria(),
        'relevant_quote': 'viết giúp anh một ghi chú tổng hợp trong Inbox',
        'horizon': {'kind': 'review', 'at_iso': '2027-01-20T09:00:00+07:00'},
        'stage': 'delivery',
        'mode': 'achieve',
    }
    return {**base, **overrides}


message_counter = {'mid': 0}


def no_model(s, t):
    return None, {'blocked': 'không gọi'}


def make_goal(budget=4, **overrides):
    message_counter['mid'] += 1
    mid = message_counter['mid']
    request = {
        'principal': AGENT,
        'brain_root': brain,
        'session_id': 's3',
        'message_id': mid,
        'user_text': USER,
        'constraints': [],
        'budget_calls': budget,
        'proposal': proposal(**overrides),
        **RA.ctx(store.agent(brain, RA.SLUG)),
    }
    forming = R.GoalDeps(engine_factory=no_model, budget=R.CallBudget(0), store=store)
    return asyncio.run(R.form_goal(R.message_ref('s3', mid), request, forming))


def fresh_goal(**overrides):
    """A goal whose summary note does not exist yet."""
    goal = make_goal(**overrides)
    summary_note.unlink(missing_ok=True)
    return goal


def make_deps(engine=None, clock=None, factory=None, evidence=None, notes=None):
    builds = {'n': 0}
    chosen = engine or FakeEngine()

    def build_engine(system_prompt, tag):
        builds['n'] += 1
        return chosen, {'provider': 'fake', 'model': 'fake-1', 'text_only': True}

    deps = R.GoalDeps(
        engine_factory=factory or build_engine,
        budget=R.CallBudget(0),
        clock=clock or Clock(),
        store=store,
        principal=AGENT,
        brain_root=brain,
        evidence=evidence or FakeEvidence(),
        notify=notes or Notes(),
    )
    return deps, builds, chosen


def advance(goal_id, event, deps):
    return asyncio.run(R.advance(goal_id, event, deps))


def start(goal, deps):
    return advance(goal.id, {'kind': 'start'}, deps)


def wake(goal, deps):
    return advance(goal.id, {'kind': 'wake'}, deps)


def status(goal):
    return store.get(AGENT, goal.id).status


def run_state(goal):
    return store.run_state(AGENT, goal.id)


def block_reason(goal):
    return run_state(goal)['block_reason']


def has_wake(goal, kind='work'):
    return any(w['kind'] == kind for w in store.wakes(AGENT, goal.id))


def has_event(goal, kind):
    return any(e['kind'] == kind for e in store.events(AGENT, goal.id))


def rejected(build):
    try:
        build()
    except R.GoalRejected:
        return True
    return False


def revision_message(mid, text):
    return {
        'message_ref': R.message_ref('s3', mid),
        'session_id': 's3',
        'message_id': mid,
        'user_text': text,
    }


def drain(notes):
    return asyncio.run(R.drain_outbox(store, notes))


def tick(at, deps, **kw):
    return asyncio.run(R.tick(store, at, lambda b: deps, **kw))


def pending_output(goal, clock, intent):
    """An unfinished work action as a crash would leave it: lease expired, started long ago."""
    return store.begin_action(
        AGENT,
        goal.id,
        goal.revision,
        'work',
        lease_until=clock() - 5,
        now=clock() - 600,
        intent=intent,
    )


def leave_output_on_disk(goal, action):
    Path(goal.output_root).mkdir(parents=True, exist_ok=True)
    out_file = Path(goal.output_root) / f'{action["id"]}.md'
    out_file.write_text(GOOD_PLAIN, encoding='utf-8', newline='\n')


# Section: done_is_not_success
needs_owner = make_goal(
    criteria=summary_criteria()
    + [{'description': 'Anh xác nhận ghi chú dùng được', 'evaluator': 'human_confirmation'}]
)
check('a new goal gets an immediate work wake', has_wake(needs_owner))
deps, builds, engine = make_deps()
verdict = start(needs_owner, deps)
check(
    'done_is_not_success: one engine pass, receipt succeeded',
    engine.queries == 1
    and any(a['status'] == 'succeeded' for a in store.actions(AGENT, needs_owner.id)),
)
check('done_is_not_success: the file lands where the criterion says', summary_note.is_file())
check(
    'done_is_not_success: artifact met, owner criterion unknown, overall unknown',
    [c['verdict'] for c in verdict.criterion_results] == ['met', 'unknown']
    and verdict.verdict == 'unknown',
)
check(
    'done_is_not_success: a finished pass does NOT make the goal succeed',
    status(needs_owner) == 'active',
)
check(
    'done_is_not_success: waits for the owner and schedules no further model call',
    run_state(needs_owner)['run_state'] == 'waiting' and not has_wake(needs_owner),
)
check(
    'evidence: the output goes into the evidence store, tied to the revision',
    len(store.evidence_for(AGENT, needs_owner.id, needs_owner.revision)) >= 1
    and all(e in deps.evidence.items for e in verdict.evidence_ids),
)
check(
    'no em dash reaches files in the brain',
    EM_DASH not in summary_note.read_text(encoding='utf-8')
    and all(
        EM_DASH not in p.read_text(encoding='utf-8')
        for p in Path(needs_owner.output_root).glob('*.md')
    ),
)
again = wake(needs_owner, deps)
check(
    'waiting for the owner: waking again still calls no model',
    engine.queries == 1 and again.verdict == 'unknown',
)

# Only artifact_contract and the output passes: success, reported once.
artifact_only = fresh_goal()
deps_artifact, _, _ = make_deps(notes=Notes())
verdict = start(artifact_only, deps_artifact)
check(
    'evidence for every criterion: an achieve goal succeeds',
    verdict.verdict == 'met' and status(artifact_only) == 'succeeded',
)
first_drain = drain(deps_artifact.notify)
second_drain = drain(deps_artifact.notify)
check(
    'the success notice leaves the outbox exactly once',
    any(kind == 'goal.succeeded' for _, kind, _ in deps_artifact.notify.sent)
    and second_drain == 0
    and first_drain >= 1,
)
# Output missing an item: not_met, still active, a bounded retry later.
short_goal = make_goal(
    criteria=[
        artifact(
            'Ghi chú có ba việc', path='Inbox/ngan.md', must_contain=['máy lạnh', 'báo cáo quý']
        )
    ]
)
deps_short, _, _ = make_deps(engine=FakeEngine(text='# Việc\n\nGọi thợ sửa máy lạnh.\n'))
verdict = start(short_goal, deps_short)
check(
    'output missing an item: not_met, goal still active, a retry wake in the future',
    verdict.verdict == 'not_met'
    and status(short_goal) == 'active'
    and any(
        w['kind'] == 'work' and w['due_at'] > deps_short.clock()
        for w in store.wakes(AGENT, short_goal.id)
    ),
)

# Section: missing_evidence_unknown
length_goal = make_goal(criteria=[artifact('Có bản tổng hợp', min_chars=10)])
deps_eval, _, _ = make_deps()
check(
    'missing_evidence_unknown: no evidence at all is unknown, not not_met',
    R.evaluate_artifact(store.get(AGENT, length_goal.id), (), deps_eval).verdict == 'unknown',
)
broken_id = deps_eval.evidence.put(length_goal, 'act_x0001', 'Bản tổng hợp đủ dài', {})
deps_eval.evidence.broken.add(broken_id)
check(
    'missing_evidence_unknown: evidence that cannot be read back (expired, bad hash) is unknown',
    R.evaluate_artifact(store.get(AGENT, length_goal.id), (broken_id,), deps_eval).verdict
    == 'unknown',
)
missing_file_goal = make_goal(criteria=[artifact('File có mặt', path='Inbox/khong-co.md')])
check(
    'a declared path that does not exist: not_met (objective)',
    R.evaluate_artifact(store.get(AGENT, missing_file_goal.id), (), deps_eval).verdict == 'not_met',
)
try:
    make_goal(criteria=[artifact('File ngoài brain', path='../ngoai-brain.md')])
    escape_refused = False
except R.GoalRejected as err:
    escape_refused = 'path' in str(err)
check(
    'a path leaving the brain is refused when the goal is formed, with the reason', escape_refused
)
escaping_goal = R.GoalRecord(
    id='g_out',
    brain_id=brain,
    owner='naota',
    revision=1,
    output_root=brain,
    criteria=({'id': 'c1', **artifact('File ngoài brain', path='../ngoai-brain.md')},),
)
check(
    'the evaluator still defends itself: a bad frame that slips through is unknown, nothing read',
    R.evaluate_artifact(escaping_goal, (), deps_eval).verdict == 'unknown',
)
# Params are validated per evaluator (left by the M2 review for M3).
BAD_PARAMS = (
    ({'path': 'a.md', 'regex': '.*'}, 'tham số lạ'),
    ({'min_chars': '50'}, 'min_chars chữ'),
    ({'must_contain': ['']}, 'must_contain rỗng'),
    ({'path': 'C:/x.md'}, 'đường dẫn ổ đĩa'),
    ({'must_contain': [str(i) for i in range(11)]}, 'quá 10 mục'),
)
for bad_params, label in BAD_PARAMS:
    shaped = proposal(
        criteria=[{'description': 'x', 'evaluator': 'artifact_contract', 'params': bad_params}]
    )
    check(
        f'malformed params are refused: {label}',
        rejected(lambda: R.validate_proposal(shaped, USER)),
    )
human_only = R.validate_proposal(
    proposal(
        criteria=[{'description': 'x', 'evaluator': 'human_confirmation', 'params': {'bat_ky': 1}}]
    ),
    USER,
)
check('human_confirmation carries no params', human_only['criteria'][0]['params'] == {})
pathless_guard = proposal(
    guards=[{'description': 'g', 'evaluator': 'artifact_contract', 'params': {}}]
)
check(
    'an artifact_contract guard without a path is refused',
    rejected(lambda: R.validate_proposal(pathless_guard, USER)),
)
deps_no_store, _, _ = make_deps()
deps_no_store.evidence.fail_put = True
unsaved_goal = make_goal(criteria=[artifact('Có bản tổng hợp', min_chars=10)])
verdict = start(unsaved_goal, deps_no_store)
check(
    'evidence that cannot be saved: success is not confirmed',
    verdict.verdict == 'unknown' and status(unsaved_goal) == 'active',
)

# Section: restart_does_not_repeat_effect
crashed = fresh_goal()
restart_clock = Clock()
# A real work pass records the agent key and version in its intent (A1); output of a pass without
# them is never reused.
crashed_action = pending_output(
    crashed,
    restart_clock,
    {
        'agent_key': crashed.agent_key,
        'agent_config_version': store.agent(brain, RA.SLUG)['config_version'],
    },
)
leave_output_on_disk(crashed, crashed_action)
deps_restart, _, engine_restart = make_deps(clock=restart_clock)
verdict = wake(crashed, deps_restart)
row = store.get_action(AGENT, crashed_action['id'])
check(
    'restart: an unfinished pass with output on disk is reconciled to succeeded, NO new model call',
    engine_restart.queries == 0
    and row['status'] == 'succeeded'
    and row['receipt'].get('reconciled') is True,
)
check(
    'restart: the unfinished pass is not charged twice',
    store.get(AGENT, crashed.id).calls_used == 1,
)
check('restart: the verdict uses the reconciled output', verdict.verdict == 'met')
died_in_call = fresh_goal()
dead_action = pending_output(died_in_call, restart_clock, RA.pin(store, brain))
# A5 R1: the host stamps the engine mark right before the engine call; a pass that died DURING the
# call is already past that mark.
store.mark_engine(AGENT, dead_action['id'], restart_clock() - 600)
deps_dead, _, engine_dead = make_deps(clock=restart_clock)
wake(died_in_call, deps_dead)
row = store.get_action(AGENT, dead_action['id'])
dead_actions = store.actions(AGENT, died_in_call.id)
check(
    'restart: no output means interrupted (never guessed done), and the new pass gets a NEW id',
    row['status'] == 'failed'
    and row['receipt'].get('error_code') == 'interrupted'
    and engine_dead.queries == 1
    and len(dead_actions) >= 2,
)
check(
    'restart: one action_id is never written twice',
    len({a['id'] for a in dead_actions}) == len(dead_actions),
)
# Publishing again never overwrites a file the owner has edited.
first_publisher = fresh_goal()
deps_first, _, _ = make_deps()
start(first_publisher, deps_first)
summary_note.write_text('# Bản anh tự sửa\n', encoding='utf-8')
second_publisher = make_goal()
deps_second, _, _ = make_deps()
start(second_publisher, deps_second)
check(
    'an owner-edited file is not overwritten (on conflict it is kept and an event recorded)',
    summary_note.read_text(encoding='utf-8') == '# Bản anh tự sửa\n'
    and has_event(second_publisher, 'publish_conflict'),
)
# The notice names the real cause (third pilot review): second_publisher never wrote this file, so
# it must not claim the file changed after Naota's last write.
conflicts = [
    row
    for row in store.outbox_pending(200)
    if row['goal_id'] == second_publisher.id and row['kind'] == 'goal.publish_conflict'
]
fresh_conflict = (
    R.notice_text(second_publisher, 'goal.publish_conflict', conflicts[0]['payload'])
    if conflicts
    else ''
)
check(
    'conflict with a pre-existing file (never written): says it existed, not adopted, not published',
    bool(conflicts)
    and conflicts[0]['payload'].get('had_baseline') is False
    and ('đã có sẵn' in fresh_conflict or 'already existed' in fresh_conflict)
    and 'lần Naota ghi trước' not in fresh_conflict,
)
later_conflict = R.notice_text(
    second_publisher,
    'goal.publish_conflict',
    {'path': 'Inbox/viec-dang-do.md', 'had_baseline': True},
)
check(
    'conflict after an earlier write: only then says the file changed since Naota last wrote it',
    'lần Naota ghi trước' in later_conflict or 'last wrote' in later_conflict,
)
summary_note.unlink(missing_ok=True)

# Outputs may not create files where Naota runs or loads things on its own (loops, agents, skills,
# plugins, memory, CLAUDE.md and the like).
FORBIDDEN_TARGETS = (
    'Naota/loops/tu-chay.md',
    'agents/moi.md',
    'Skills/x/SKILL.md',
    'memory/facts/gia.md',
    '.claude/commands/x.md',
    'Notes/CLAUDE.md',
    'plugins/p/README.md',
    'workflows/w.md',
    'Inbox/x.py',
)
for forbidden in FORBIDDEN_TARGETS:
    risky = make_goal(criteria=[artifact('Có file', path=forbidden)])
    deps_risky, _, _ = make_deps()
    start(risky, deps_risky)
    check(
        f'no output published to {forbidden}: the file is not created, a refusal is recorded',
        not (Path(brain) / forbidden).exists() and has_event(risky, 'publish_rejected'),
    )

# Section: old_revision_cannot_finish
outdated = fresh_goal()


def revise_during_query():
    R.revise_goal(
        store,
        AGENT,
        outdated.id,
        1,
        {
            'relevant_quote': 'Việc nào gấp thì đưa lên đầu',
            'understanding': 'Ghi chú tổng hợp, việc gấp lên đầu, có ngày hẹn',
        },
        revision_message(900, USER),
    )


deps_outdated, _, _ = make_deps(engine=FakeEngine(on_query=revise_during_query))
verdict = start(outdated, deps_outdated)
check(
    'old_revision: a revision change mid-pass means the old result does NOT finish the goal',
    status(outdated) == 'active'
    and store.get(AGENT, outdated.id).revision == 2
    and verdict.revision == 1,
)
check('old_revision: the new revision has a work wake', has_wake(outdated))
check(
    'old_revision: finish with the stale expected_revision is refused',
    store.finish(AGENT, outdated.id, 1, 'succeeded') is False and status(outdated) == 'active',
)

# Section: pause_and_revoke
paused = make_goal()
store.set_paused(OWNER, paused.id, True)
deps_paused, builds_paused, _ = make_deps()
start(paused, deps_paused)
check(
    'pause: an owner-paused goal builds no engine and calls no model',
    builds_paused['n'] == 0 and run_state(paused)['run_state'] == 'paused',
)
store.set_paused(OWNER, paused.id, False)
switch(False)
wake(paused, deps_paused)
check(
    'revoke (assistant Resonance off): no model call, the reason is recorded',
    builds_paused['n'] == 0 and block_reason(paused) == 'agent_off',
)
switch(True)
revoked_mid_pass = fresh_goal()
deps_revoked, _, _ = make_deps(engine=FakeEngine(on_query=lambda: switch(False)))
start(revoked_mid_pass, deps_revoked)
check(
    'revoked mid-pass: re-checked RIGHT BEFORE the effect, nothing published to the brain',
    not summary_note.exists() and block_reason(revoked_mid_pass) == 'agent_off',
)
switch(True)

# Section: audit_failure_before_effect
unaudited = make_goal()
deps_audit, builds_audit, _ = make_deps()


def broken_ledger(*args, **kwargs):
    raise RuntimeError('sổ hành động hỏng')


real_begin = store.begin_action
store.begin_action = broken_ledger
try:
    verdict = start(unaudited, deps_audit)
finally:
    store.begin_action = real_begin
check(
    'audit_failure_before_effect: no intent recorded means no engine built and no model call',
    builds_audit['n'] == 0
    and verdict.verdict == 'unknown'
    and store.get(AGENT, unaudited.id).calls_used == 0,
)

# Section: budget_reserved_before_call
one_call = fresh_goal(budget=1)
used_at_query = {}
deps_budget, _, engine_budget = make_deps(
    engine=FakeEngine(
        text='# Việc\n\nGọi thợ máy lạnh.\n',
        on_query=lambda: used_at_query.setdefault('n', store.get(AGENT, one_call.id).calls_used),
    )
)
start(one_call, deps_budget)
check(
    'budget_reserved_before_call: the call is charged in the store BEFORE the engine runs',
    used_at_query.get('n') == 1,
)
wake(one_call, deps_budget)
check(
    'out of budget: no further call, the goal is blocked on budget',
    engine_budget.queries == 1 and block_reason(one_call) == 'budget',
)
succeeded_row = [a for a in store.actions(AGENT, one_call.id) if a['status'] == 'succeeded'][0]
check(
    'real usage is recorded; unmeasured fields are absent rather than 0',
    succeeded_row['receipt']['usage'] == {'tokens_in': 10, 'tokens_out': 20},
)

# Section: limit_keeps_checkpoint
limited = fresh_goal(budget=4)
limit_clock = Clock()
plan_limit_event = {
    'type': 'final',
    'content': "You've hit your limit · resets 9pm",
    'is_error': True,
    'subtype': 'error',
}
deps_limit, _, engine_limit = make_deps(
    clock=limit_clock, engine=FakeEngine(events=[plan_limit_event])
)
start(limited, deps_limit)
limit_state = run_state(limited)
# A2: a transient error inside the ceiling WAITS (no gate) until the retry mark; it gates only on a
# permanent error or an exhausted ceiling.
check(
    'limit: a used-up plan waits with a reason code and does not retry at once',
    limit_state['run_state'] == 'waiting'
    and limit_state['block_reason'] == 'engine_result_error'
    and not any(w['goal_id'] == limited.id for w in store.due_wakeups(limit_clock()))
    and engine_limit.queries == 1,
)
check(
    'limit: a pass that reached the model still counts against the budget (never free)',
    store.get(AGENT, limited.id).calls_used == 1,
)
check(
    'limit: a bounded retry wake in the future',
    any(
        w['kind'] == 'work' and limit_clock() + 600 <= w['due_at'] <= limit_clock() + 2 * 86400
        for w in store.wakes(AGENT, limited.id)
    ),
)
check(
    'limit: the checkpoint survives (intent and failed receipt stay in the ledger)',
    any(
        a['status'] == 'failed' and a['receipt'].get('error_code') == 'engine_result_error'
        for a in store.actions(AGENT, limited.id)
    ),
)

# Section: no_paid_provider_fallback
blocked_engine_goal = make_goal()
used_before = store.get(AGENT, blocked_engine_goal.id).calls_used
factory_calls = {'n': 0}


def blocked_factory(system_prompt, tag):
    factory_calls['n'] += 1
    return None, {
        'blocked': 'engine đã chọn không chạy được chỉ chữ; không tự đổi provider',
        'text_only': False,
    }


deps_blocked, _, _ = make_deps(factory=blocked_factory)
start(blocked_engine_goal, deps_blocked)
check(
    'no_paid_provider_fallback: a blocked chosen engine makes no call and the budget comes back',
    factory_calls['n'] == 1 and store.get(AGENT, blocked_engine_goal.id).calls_used == used_before,
)
check(
    'no_paid_provider_fallback: blocked as engine_blocked, the owner is told why',
    block_reason(blocked_engine_goal) == 'engine_blocked',
)

# Section: idle_does_not_call_model
idle_clock = Clock(4_000_000_000.0)
for due_wake in store.due_wakeups(idle_clock()):
    wake_owner = RS.Principal('agent', 'naota', due_wake['brain_id'])
    store.clear_wake(wake_owner, due_wake['goal_id'], due_wake['kind'])
deps_idle, builds_idle, _ = make_deps(clock=idle_clock)
handled = tick(idle_clock(), deps_idle)
check(
    'idle_does_not_call_model: with nothing due the tick builds no engine',
    handled == 0 and builds_idle['n'] == 0,
)

# Section: guard_wakes_without_worker
kept_note = Path(brain) / 'Notes' / 'ghi-chu-cu.md'
kept_note.parent.mkdir(parents=True, exist_ok=True)
kept_note.write_text('ghi chú cũ\n', encoding='utf-8')
guarded = make_goal(
    guards=[
        artifact('Ghi chú cũ vẫn còn', path='Notes/ghi-chu-cu.md'),
        {'description': 'Doanh số không giảm', 'evaluator': 'metric_series', 'params': {}},
    ]
)
guard_clock = Clock()
deps_guard, builds_guard, _ = make_deps(clock=guard_clock)
store.set_wake(AGENT, guarded.id, 'work', guard_clock() + 30 * 86400, 'xa')
check('guards get their own observe wake', has_wake(guarded, 'observe'))
store.set_wake(AGENT, guarded.id, 'observe', guard_clock() - 1, 'tới hạn')
kept_note.unlink()
tick(guard_clock(), deps_guard)
check(
    'guard_wakes_without_worker: a due guard is read WITHOUT calling the model',
    builds_guard['n'] == 0,
)
check(
    'tripped guard: the scope stops (blocked on guard) and the work wake is dropped',
    block_reason(guarded) == 'guard' and not has_wake(guarded),
)
guard_results = store.assessments(AGENT, guarded.id)[-1]['guards']
check(
    'a guard on an unsupported source: unknown, and it says so',
    any(g['verdict'] == 'unknown' and 'chưa hỗ trợ' in g['reason'] for g in guard_results)
    and any(g['verdict'] == 'triggered' for g in guard_results),
)
wake(guarded, deps_guard)
check(
    'a tripped guard does not reopen when woken',
    builds_guard['n'] == 0 and block_reason(guarded) == 'guard',
)

# Follow-up event: the owner adds an item and the maintain goal carries on.
maintained = make_goal(
    mode='maintain',
    horizon={'kind': 'maintain'},
    criteria=[
        artifact(
            'Ghi chú có đủ việc',
            path='Inbox/duy-tri.md',
            must_contain=['báo cáo quý', 'máy lạnh'],
        )
    ],
)
deps_maintain, _, engine_maintain = make_deps()
verdict = start(maintained, deps_maintain)
check(
    'maintain: meeting it keeps the goal open, active, with a review wake',
    verdict.verdict == 'met' and status(maintained) == 'active' and has_wake(maintained),
)
maintain_notes = Notes()
drain(maintain_notes)
wake(maintained, deps_maintain)
drain(maintain_notes)
check(
    'maintain: the first met revision notifies ONCE with a link; later reviews stay quiet',
    maintain_notes.kinds_for(maintained.id) == ['goal.maintained']
    and any('Inbox/duy-tri.md' in text for _, text in maintain_notes.texts_for(maintained.id))
    and engine_maintain.queries == 1,
)
ADDED_ITEM = 'Thêm việc: gia hạn tên miền trước cuối tháng.'
R.revise_goal(
    store,
    AGENT,
    maintained.id,
    1,
    {
        'relevant_quote': 'gia hạn tên miền',
        'criteria': [
            artifact(
                'Ghi chú có đủ việc',
                path='Inbox/duy-tri.md',
                must_contain=['báo cáo quý', 'máy lạnh', 'tên miền'],
            )
        ],
    },
    revision_message(950, ADDED_ITEM),
)
extended_engine = FakeEngine(text=GOOD + '4. Gia hạn tên miền\n')
deps_extended, _, _ = make_deps(engine=extended_engine)
verdict = wake(maintained, deps_extended)
check(
    'continuing after the addition: the prompt holds BOTH the first request and the addition',
    'gọi thợ sửa máy lạnh' in extended_engine.last_prompt
    and 'gia hạn tên miền trước cuối tháng' in extended_engine.last_prompt,
)
check(
    'continuing after the addition: the prompt carries the current file to edit further',
    'Bản hiện có' in extended_engine.last_prompt
    and 'Nộp báo cáo quý' in extended_engine.last_prompt,
)
check(
    'continuing after the addition: new revision met, brain file updated (same goal may overwrite)',
    verdict.verdict == 'met'
    and verdict.revision == 2
    and 'tên miền' in (Path(brain) / 'Inbox' / 'duy-tri.md').read_text(encoding='utf-8'),
)

# M3 review: six reproductions, now expected behaviour.
# P1-1: a pause DURING a pass blocks publishing and the verdict; resuming reuses the saved output
# without a second model call.
paused_mid = fresh_goal()
deps_pm, _, engine_pm = make_deps(
    engine=FakeEngine(on_query=lambda: store.set_paused(OWNER, paused_mid.id, True))
)
start(paused_mid, deps_pm)
check(
    'P1-1 pause mid-pass: nothing published, no success, receipt and used call are kept',
    not summary_note.exists()
    and status(paused_mid) == 'active'
    and run_state(paused_mid)['run_state'] == 'paused'
    and store.get(AGENT, paused_mid.id).calls_used == 1
    and any(a['status'] == 'succeeded' for a in store.actions(AGENT, paused_mid.id)),
)
store.set_paused(OWNER, paused_mid.id, False)
check('P1-1 resume: a work wake right away', has_wake(paused_mid))
engine_pm.on_query = None
wake(paused_mid, deps_pm)
check(
    'P1-1 resume: reuses the saved output, NO second model call, publishes before succeeding',
    engine_pm.queries == 1 and summary_note.is_file() and status(paused_mid) == 'succeeded',
)
summary_note.unlink(missing_ok=True)

# P1-2a: the guard changes while the worker runs.
held_note = Path(brain) / 'Notes' / 'giu.md'
held_note.parent.mkdir(parents=True, exist_ok=True)
HOLD_GUARD = [artifact('Ghi chú giữ lại vẫn còn', path='Notes/giu.md')]
held_note.write_text('giữ\n', encoding='utf-8')
guard_lost = fresh_goal(guards=HOLD_GUARD)
deps_lost, _, _ = make_deps(engine=FakeEngine(on_query=lambda: held_note.unlink()))
verdict = start(guard_lost, deps_lost)
check(
    'P1-2a guard lost while the worker runs: no publish, no success, blocked guard, result recorded',
    not summary_note.exists()
    and status(guard_lost) == 'active'
    and block_reason(guard_lost) == 'guard'
    and any(g['verdict'] == 'triggered' for g in verdict.guards),
)
# P1-2b: recovering after an interruption with the guard already tripped: settle the receipt but
# do NOT publish.
held_note.write_text('giữ\n', encoding='utf-8')
recovering = fresh_goal(guards=HOLD_GUARD)
recovering_action = pending_output(recovering, Clock(), RA.pin(store, brain))
leave_output_on_disk(recovering, recovering_action)
held_note.unlink()
deps_recover, _, engine_recover = make_deps()
wake(recovering, deps_recover)
check(
    'P1-2b recovery with a tripped guard: receipt settled, NOT published, no model call',
    store.get_action(AGENT, recovering_action['id'])['status'] == 'succeeded'
    and not summary_note.exists()
    and engine_recover.queries == 0
    and block_reason(recovering) == 'guard',
)
# P1-2c: a guard on an unsupported source (unknown) forbids a success verdict.
unknown_guard = fresh_goal(
    guards=[{'description': 'Doanh số không giảm', 'evaluator': 'metric_series', 'params': {}}]
)
deps_unknown, _, engine_unknown = make_deps(notes=Notes())
start(unknown_guard, deps_unknown)
drain(deps_unknown.notify)
check(
    'P1-2c unknown guard: no publish, no success, blocked guard_unknown, reason told, no model call',
    status(unknown_guard) == 'active'
    and not summary_note.exists()
    and engine_unknown.queries == 0
    and block_reason(unknown_guard) == 'guard_unknown'
    and any(
        kind == 'goal.blocked' and 'chưa hỗ trợ' in text
        for kind, text in deps_unknown.notify.texts_for(unknown_guard.id)
    ),
)
check(
    'P1-2c unknown guard: still a bounded code re-check wake',
    any(
        w['kind'] == 'work' and w['due_at'] >= Clock()() + R.REVIEW_MIN_S - 1
        for w in store.wakes(AGENT, unknown_guard.id)
    ),
)

# P1-3: an update may not drop or loosen an existing guard.
held_note.write_text('giữ\n', encoding='utf-8')
title_goal = make_goal(guards=HOLD_GUARD)
TITLE_REQUEST = 'Thêm tiêu đề cho ghi chú nhé.'
LOOSENINGS = (
    ('guards=[]', {'guards': []}),
    ('đổi path guard', {'guards': [artifact('Ghi chú giữ lại vẫn còn', path='Notes/khac.md')]}),
    (
        'đổi evaluator guard',
        {
            'guards': [
                {
                    'description': 'Ghi chú giữ lại vẫn còn',
                    'evaluator': 'metric_series',
                    'params': {},
                }
            ]
        },
    ),
)
for label, update in LOOSENINGS:
    skipped_notes = []
    validated = R.validate_proposal(
        {'relevant_quote': 'Thêm tiêu đề', **update},
        TITLE_REQUEST,
        prior=store.get(AGENT, title_goal.id),
        notes=skipped_notes,
    )
    check(
        f'P1-3 {label}: the old guard stays as it was and the skipped part is reported',
        validated['guards'][0] == dict(store.get(AGENT, title_goal.id).guards[0])
        and any('guard' in note for note in skipped_notes),
    )
with_new_guard = R.validate_proposal(
    {
        'relevant_quote': 'Thêm tiêu đề',
        'guards': list(store.get(AGENT, title_goal.id).guards)
        + [artifact('Bản nháp vẫn còn', path='Notes/nhap.md')],
    },
    TITLE_REQUEST,
    prior=store.get(AGENT, title_goal.id),
)
check(
    'P1-3 adding a new guard is fine and the old one keeps its id',
    [g['id'] for g in with_new_guard['guards']] == ['gd1', 'gd2'],
)
revised, _released, kept_guards = R.revise_goal(
    store,
    AGENT,
    title_goal.id,
    1,
    {'relevant_quote': 'Thêm tiêu đề', 'guards': [], 'understanding': 'Ghi chú có tiêu đề'},
    revision_message(960, TITLE_REQUEST),
)
check(
    'P1-3 through revise_goal: the new revision keeps the guard',
    len(revised.guards) == 1 and kept_guards,
)

# P1-4: a wake claimed and then lost before advance writes anything comes due again by itself.
claimed = fresh_goal()
claim_time = 4_100_000_000.0
claimed_wake = [w for w in store.wakes(AGENT, claimed.id) if w['kind'] == 'work'][0]
check(
    'P1-4 the wake is claimed with CAS',
    store.claim_wake(AGENT, claimed.id, 'work', claimed_wake['due_at'], claim_time + 900),
)
check(
    'P1-4 claiming the same wake twice fails',
    not store.claim_wake(AGENT, claimed.id, 'work', claimed_wake['due_at'], claim_time + 900),
)
# Leave only the wakes of the goal under test.
for due_wake in store.due_wakeups(claim_time + 5000, limit=500):
    if due_wake['goal_id'] != claimed.id:
        wake_owner = RS.Principal('agent', 'naota', due_wake['brain_id'])
        store.clear_wake(wake_owner, due_wake['goal_id'], due_wake['kind'])
# "Restart": a new store over the same SQLite file.
reopened = RS.GoalStore()
check(
    'P1-4 after restart: before the reclaim time nothing runs',
    not any(w['goal_id'] == claimed.id for w in reopened.due_wakeups(claim_time + 10)),
)
deps_reopened, _, engine_reopened = make_deps(clock=Clock(claim_time + 901))
deps_reopened.store = reopened
asyncio.run(R.tick(reopened, claim_time + 901, lambda b: deps_reopened, limit=50))
check(
    'P1-4 after restart: the wake comes due again, the goal is worked, nothing is lost',
    engine_reopened.queries == 1 and reopened.get(AGENT, claimed.id).status == 'succeeded',
)
busy = fresh_goal()
store.claim_lease(AGENT, busy.id, 'lượt-khác', claim_time + 2000, claim_time)
deps_busy, _, engine_busy = make_deps(clock=Clock(claim_time + 1000))
tick(claim_time + 1000, deps_busy, limit=50)
check(
    'P1-4 a busy goal (another pass holds the lease): not run, the wake stays for later',
    engine_busy.queries == 0 and has_wake(busy),
)
store.release_lease(AGENT, busy.id, 'lượt-khác')

# P1-5: meeting a discovery step does not close the original need.
discovery = fresh_goal(stage='discovery')
deps_discovery, _, _ = make_deps(notes=Notes())
verdict = start(discovery, deps_discovery)
drain(deps_discovery.notify)
check(
    'P1-5 discovery met: root goal stays active, awaits review of the understanding, no goal.succeeded',
    verdict.verdict == 'met'
    and status(discovery) == 'active'
    and block_reason(discovery) == 'discovery_done'
    and deps_discovery.notify.kinds_for(discovery.id) == ['goal.discovery_done'],
)
without_stage = {key: value for key, value in proposal().items() if key != 'stage'}
check(
    'P1-5 no stage declared but a concrete understanding means delivery',
    R.validate_proposal(without_stage, USER)['stage'] == 'delivery',
)

# P2-1: with only an owner-confirmation criterion a draft must be MADE before waiting.
approval = make_goal(
    criteria=[{'description': 'Anh duyệt bản mẫu', 'evaluator': 'human_confirmation'}]
)
deps_approval, _, engine_approval = make_deps(notes=Notes())
start(approval, deps_approval)
drain(deps_approval.notify)
check(
    'P2-1 human_confirmation only: one pass makes the draft, then it waits for the owner',
    engine_approval.queries == 1 and block_reason(approval) == 'human_confirmation',
)
check(
    'P2-1 the waiting notice links to the draft inside the brain',
    any(
        kind == 'goal.waiting_human' and 'Naota/resonance/outputs/' in text
        for kind, text in deps_approval.notify.texts_for(approval.id)
    ),
)

# M3 review round 2: the publish itself breaks the guard (the guard reads the very output file).
# The goal must not close as a success.
SAMPLE = 'Inbox/sample.md'
sample_file = Path(brain) / SAMPLE


def sample_goal():
    """A maintain goal already at revision 2, whose guard asks the file to keep its Sample title."""
    first = make_goal(
        mode='maintain',
        horizon={'kind': 'maintain'},
        criteria=[artifact('Ghi chú mẫu có tiêu đề', path=SAMPLE, must_contain=['Sample'])],
    )
    sample_file.unlink(missing_ok=True)
    deps_first, _, _ = make_deps(engine=FakeEngine(text='# Sample\n\nBản một.\n'))
    start(first, deps_first)
    mid = 970 + message_counter['mid']
    second, _, _ = R.revise_goal(
        store,
        AGENT,
        first.id,
        1,
        {
            'relevant_quote': 'giữ tiêu đề Sample',
            'criteria': [
                artifact('Có nội dung revision hai', path=SAMPLE, must_contain=['REVISION TWO'])
            ],
            'guards': [artifact('Tiêu đề Sample còn giữ', path=SAMPLE, must_contain=['Sample'])],
        },
        revision_message(mid, 'Thêm nội dung REVISION TWO và giữ tiêu đề Sample nhé.'),
    )
    return second


def guard_verdict(goal):
    return R.observe_guards(store.get(AGENT, goal.id), make_deps()[0])[0]['verdict']


LOST_TITLE = 'REVISION TWO, quên mất tiêu đề.\n'
breaks_guard = sample_goal()
sample_clock = Clock()
deps_sample, _, engine_sample = make_deps(
    engine=FakeEngine(text=LOST_TITLE), notes=Notes(), clock=sample_clock
)
verdict = wake(breaks_guard, deps_sample)
drain(deps_sample.notify)
check(
    'round 2: a new draft that breaks the guard does NOT overwrite the valid file, guard stays clear',
    '# Sample' in sample_file.read_text(encoding='utf-8')
    and guard_verdict(breaks_guard) == 'clear'
    and has_event(breaks_guard, 'publish_blocked_by_guard'),
)
sample_sent = deps_sample.notify.sent
check(
    'round 2: not met, no maintained notice for the new revision, a retry with feedback',
    verdict.verdict == 'not_met'
    and status(breaks_guard) == 'active'
    and not any(
        kind == 'goal.maintained' and gid == breaks_guard.id and 'REVISION' in text
        for gid, kind, text in sample_sent
    )
    and deps_sample.notify.kinds_for(breaks_guard.id).count('goal.maintained') <= 1
    and any(
        r.get('evaluator') == 'guard' and r['verdict'] == 'not_met'
        for r in verdict.criterion_results
    ),
)
check(
    'round 2: the guard in the assessment is the result AFTER publishing',
    all(g['verdict'] == 'clear' for g in verdict.guards) and verdict.guards,
)
engine_sample.text = '# Sample\n\nREVISION TWO đã thêm.\n'
queries_before = engine_sample.queries
wake(breaks_guard, deps_sample)
check(
    'round 2 A2: waking before the retry mark calls no model',
    engine_sample.queries == queries_before,
)
sample_clock.t += R.HB.POLICY['RETRY_BASE_S']
verdict = wake(breaks_guard, deps_sample)
check(
    'round 2: the next pass gets guard feedback, a draft that keeps it is published and met',
    'Tiêu đề Sample còn giữ' in engine_sample.last_prompt
    and verdict.verdict == 'met'
    and 'REVISION TWO' in sample_file.read_text(encoding='utf-8')
    and guard_verdict(breaks_guard) == 'clear',
)


def paused_then_resumed(first_text, resume_text):
    """Run one pass that gets paused mid-query, unpause, and return what the resume needs."""
    goal = sample_goal()
    engine = FakeEngine(text=first_text, on_query=lambda: store.set_paused(OWNER, goal.id, True))
    deps, _, _ = make_deps(engine=engine)
    wake(goal, deps)
    store.set_paused(OWNER, goal.id, False)
    engine.on_query = None
    if resume_text is not None:
        engine.text = resume_text
    return goal, deps, engine


# The reuse-after-pause path.
resumed_bad, deps_resumed, engine_resumed = paused_then_resumed(
    LOST_TITLE, '# Sample\n\nREVISION TWO bản sửa.\n'
)
queries_before = engine_resumed.queries
verdict = wake(resumed_bad, deps_resumed)
check(
    'round 2 (resume): a saved output that breaks the guard is not published, no false close',
    guard_verdict(resumed_bad) == 'clear'
    and status(resumed_bad) == 'active'
    and has_event(resumed_bad, 'publish_blocked_by_guard'),
)
check(
    'round 2 (resume): that pass is redone with guard feedback and then met',
    engine_resumed.queries == queries_before + 1 and verdict.verdict == 'met',
)
# Control case: resuming with a valid output costs no extra model call.
resumed_ok, deps_resumed_ok, engine_resumed_ok = paused_then_resumed(
    '# Sample\n\nREVISION TWO ổn.\n', None
)
queries_before = engine_resumed_ok.queries
verdict = wake(resumed_ok, deps_resumed_ok)
check(
    'round 2 (resume, valid draft): published and met with no extra model call',
    engine_resumed_ok.queries == queries_before and verdict.verdict == 'met',
)

# Section: no_source_uses_bounded_review (A2, heartbeat.v1)
# The MVP used next_wake; A2 replaced it with a versioned policy. The old intent stands: without an
# event source there is only a bounded review, never dense polling; reactions do not change the
# pace; an event source without an adapter also just gets reviews.
now = 1_800_000_000.0
HB = R.HB
review_min = HB.POLICY['REVIEW_MIN_S']
review_max = HB.POLICY['REVIEW_MAX_S']
due, code = HB.check_due(now, HB.next_interval(0, False, review_min, review_max), {})
check(
    'no_source_uses_bounded_review: no event source means a bounded review, no dense polling',
    code == 'review' and due == now + R.REVIEW_MIN_S,
)
check(
    'unchanged reviews back off, up to a ceiling',
    HB.next_interval(R.REVIEW_MIN_S, False, review_min, review_max) == 2 * R.REVIEW_MIN_S
    and HB.next_interval(review_max, False, review_min, review_max) == review_max,
)
scheduled = make_goal(mode='maintain', horizon={'kind': 'maintain'})
schedule_clock = Clock()
deps_schedule, _, _ = make_deps(clock=schedule_clock)
review_at = schedule_clock() + 3 * 86400
advance(scheduled.id, {'kind': 'user_schedule', 'at': review_at}, deps_schedule)
check(
    'an owner instruction to review at a time is a timed event that qualifies on its own',
    any(
        r['code'] == 'user_schedule' and r['due_at'] == review_at
        for r in store.reasons(AGENT, scheduled.id)
    ),
)
advance(scheduled.id, {'kind': 'reaction', 'value': 'like'}, deps_schedule)
check(
    'a reaction changes no pace and records no reason',
    not any(r['code'] == 'reaction' for r in store.reasons(AGENT, scheduled.id)),
)
check('an unknown reason falls in the check-only class', HB.classify('event_adapter_x') == HB.CHECK)

if failures:
    print(f'\n{len(failures)} FAIL:', failures)
    sys.exit(1)
print('\nOK')
