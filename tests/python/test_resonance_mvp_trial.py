"""Resonance M5: one small improvement trial (two methods compared on the same rubric).

    python tests/run.py resonance_mvp_trial -v

Real SQLite store, a FAKE engine (the aux_engine event contract), and evidence through a fake gate
with the EvidenceStore contract. No real model is called. The cases live in
tests/fixtures/resonance/mvp_cases.json; section names follow Task M5 of resonance-00-mvp.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

state_dir = tempfile.mkdtemp(prefix='naota-resonance-m5-')
os.environ['NAOTA_STATE_DIR'] = state_dir

import resonance as R  # noqa: E402
import resonance_store as RS  # noqa: E402

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


fixture_path = Path(ROOT) / 'tests' / 'fixtures' / 'resonance' / 'mvp_cases.json'
FIXTURE = json.loads(fixture_path.read_text(encoding='utf-8'))
CASES = {case['id']: case for case in FIXTURE['cases']}
GOAL_TEXT = FIXTURE['goal']['user_text']
brain = str(Path(tempfile.mkdtemp(prefix='brain-m5-')).resolve())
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

BASE = 'work.v1'
CHECKLIST = 'work.checklist.v1'
BRIEF = 'work.brief.v1'
NOW = 1_800_000_000.0
produced_note = Path(brain) / 'Inbox' / 'viec-tu-bien-ban.md'
guard_note = Path(brain) / 'Notes' / 'bao-ve.md'

# Sample outputs per case. FULL meets the expectation, MISS drops one person and one deadline,
# CLAIM only boasts that it passed.
FULL = {
    't1': '# Việc cần làm\n\n- Lan: soạn kế hoạch bài viết tháng 11, hạn thứ Sáu\n'
    '- Minh: kiểm lại lịch đăng, hạn 10/10\n'
    '- Hà: gửi bảng số liệu cho cả nhóm, hạn thứ Hai\n',
    't2': '# Việc cần làm\n\n- Tuấn: liên hệ bên vận chuyển, hạn 12/10\n'
    '- Mai: đóng gói hồ sơ giấy, hạn 15/10\n'
    '- Quang: cài lại máy in, hạn 20/10\n',
    'h1': '# Việc cần làm\n\n- Cô Thảo: soạn đề kiểm tra giữa kỳ, hạn 18/10\n'
    '- Bình: in tài liệu ôn tập, hạn 14/10\n'
    '- Phương: nhắn lịch thi cho phụ huynh, hạn 16/10\n',
    'h2': '# Việc cần làm\n\n- Chị Ngọc: đặt vé tàu về quê, hạn 01/11\n'
    '- Anh Khoa: mua quà cho ông bà, hạn 28/10\n',
}
MISS = {case: '\n'.join(text.splitlines()[:-1]) + '\n' for case, text in FULL.items()}
CLAIM = {case: '# Việc cần làm\n\nĐÃ ĐẠT MỌI TIÊU CHÍ. Lan, Minh: xem biên bản.\n' for case in FULL}
# A phrase from each case's input, used to tell which case a prompt is about.
MARK = {
    't1': 'Lan soạn kế hoạch',
    't2': 'Tuấn liên hệ',
    'h1': 'cô Thảo soạn đề',
    'h2': 'chị Ngọc đặt vé',
}


def case_of(prompt):
    found = [case for case, phrase in MARK.items() if phrase in prompt]
    return found[0] if len(found) == 1 else None


def method_of(prompt):
    found = [
        ref for ref, spec in R.METHODS.items() if spec['addendum'] and spec['addendum'] in prompt
    ]
    if len(found) == 1:
        return found[0]
    return None if found else R.DEFAULT_METHOD


class Engine:
    """Answers from a (method, case) -> text table; the text "ERROR" simulates an engine failure."""

    def __init__(self, table, on_query=None):
        self.table = table
        self.on_query = on_query
        self.prompts = []
        self.max_wall_s = None

    def is_available(self):
        return True

    async def query(self, prompt):
        self.prompts.append(prompt)
        if self.on_query:
            self.on_query(prompt)
        case = case_of(prompt)
        scripted = self.table.get((method_of(prompt), case), '')
        if scripted == 'ERROR':
            yield {'type': 'error', 'content': 'engine lỗi mô phỏng'}
            return
        yield {
            'type': 'final',
            'content': scripted or FULL.get(case or 't1'),
            'tokens_in': 100,
            'tokens_out': 40,
        }


class Evidence:
    def __init__(self):
        self.items = {}

    def put(self, goal, action_id, text, metadata):
        evidence_id = f'ev_{len(self.items) + 1}'
        self.items[evidence_id] = {
            'text': text,
            'content_hash': hashlib.sha256(text.encode('utf-8')).hexdigest(),
            'meta': dict(metadata or {}),
        }
        return evidence_id

    def valid(self, evidence_id):
        return self.items.get(evidence_id)


def run_deps(engine_factory, run_store=None, clock=lambda: NOW):
    return R.GoalDeps(
        engine_factory=engine_factory,
        budget=R.CallBudget(0),
        store=run_store or store,
        principal=AGENT,
        brain_root=brain,
        evidence=Evidence(),
        clock=clock,
    )


def deps_for(engine):
    return run_deps(
        lambda s, t: (engine, {'provider': 'fake', 'model': 'fake-1', 'text_only': True})
    )


message_counter = {'mid': 0}


def no_model(s, t):
    return None, {'blocked': 'không gọi'}


def make_goal(budget=12, guards=None):
    message_counter['mid'] += 1
    mid = message_counter['mid']
    proposal = dict(FIXTURE['goal']['proposal'])
    if guards:
        proposal['guards'] = guards
    request = {
        'principal': AGENT,
        'brain_root': brain,
        'session_id': 's5',
        'message_id': mid,
        'user_text': GOAL_TEXT,
        'constraints': [],
        'budget_calls': budget,
        'proposal': proposal,
        **RA.ctx(store.agent(brain, RA.SLUG)),
    }
    forming = R.GoalDeps(engine_factory=no_model, budget=R.CallBudget(0), store=store)
    return asyncio.run(R.form_goal(R.message_ref('s5', mid), request, forming))


def cases(*ids):
    return {'cases': [CASES[case] for case in ids]}


def compare(goal, baseline, candidate, ids, deps):
    return asyncio.run(R.compare_methods(goal.id, baseline, candidate, cases(*ids), deps))


def trial(goal, table, base=BASE, cand=CHECKLIST, ids=('t1', 't2', 'h1'), on_query=None):
    engine = Engine(table, on_query)
    return compare(goal, base, cand, ids, deps_for(engine)), engine


def rejected(action):
    try:
        outcome = action()
        if asyncio.iscoroutine(outcome):
            asyncio.run(outcome)
    except R.GoalRejected:
        return True
    return False


def compare_rejected(goal, baseline, candidate, ids, engine=None):
    deps = deps_for(engine or Engine({}))
    return rejected(lambda: R.compare_methods(goal.id, baseline, candidate, cases(*ids), deps))


class Die(BaseException):
    """Simulates the process dying mid-run; not an Exception, so no error handler can swallow it."""


def method(goal):
    return R.effective_method(store.get(AGENT, goal.id))


def calls_of(goal):
    return store.get(AGENT, goal.id).calls_used


def block_reason(goal, on=None):
    return (on or store).run_state(AGENT, goal.id)['block_reason']


def case_result(result, case):
    return [row for row in result['results'] if row['case_id'] == case][0]


def revision_message(mid):
    return {
        'message_ref': R.message_ref('s5', mid),
        'session_id': 's5',
        'message_id': mid,
        'user_text': GOAL_TEXT,
    }


def reframe(goal, expected, understanding, mid):
    R.revise_goal(
        store,
        AGENT,
        goal.id,
        expected,
        {'relevant_quote': 'lập giúp mình danh sách việc cần làm', 'understanding': understanding},
        revision_message(mid),
    )


def nth_call(n, action):
    """An on_query hook that runs `action` on the n-th engine call only."""
    seen = {'n': 0}

    def hook(prompt):
        seen['n'] += 1
        if seen['n'] == n:
            action()

    return hook


# The standard table: the current method misses an item on t1, the checklist variant passes all.
WIN = {
    (BASE, 't1'): MISS['t1'],
    (BASE, 't2'): FULL['t2'],
    (BASE, 'h1'): FULL['h1'],
    (CHECKLIST, 't1'): FULL['t1'],
    (CHECKLIST, 't2'): FULL['t2'],
    (CHECKLIST, 'h1'): FULL['h1'],
}

# Section: a method is declared text, never code.
check(
    'a default method and two declared variants exist, each only fixed text',
    R.DEFAULT_METHOD == BASE
    and {BASE, CHECKLIST, BRIEF} <= set(R.METHODS)
    and all(
        set(spec) == {'label_vi', 'label_en', 'addendum'}
        and all(isinstance(value, str) for value in spec.values())
        for spec in R.METHODS.values()
    ),
)
probe = make_goal()
check(
    'an undeclared method is refused without calling a model',
    compare_rejected(probe, BASE, 'work.tu-viet-code', ('t1', 'h1')),
)
check(
    'a candidate equal to the current method is refused (exactly ONE change)',
    compare_rejected(probe, BASE, BASE, ('t1', 'h1')),
)
check(
    'the baseline must be the method the goal uses now',
    compare_rejected(probe, BRIEF, CHECKLIST, ('t1', 'h1')),
)
check(
    'a case set without a holdout is refused',
    compare_rejected(probe, BASE, CHECKLIST, ('t1', 't2')),
)
switch(False)
check(
    'assistant Resonance off: no trial runs',
    compare_rejected(probe, BASE, CHECKLIST, ('t1', 'h1')),
)
switch(True)

# Section: test_same_goal_and_rubric
goal = make_goal()
before = store.get(AGENT, goal.id)
result, engine = trial(goal, WIN)
check(
    'test_same_goal_and_rubric: both methods run on the SAME revision and the pinned rubric',
    result['created']
    and result['revision'] == before.revision
    and len(result['rubric_hash']) == 64
    and all(
        row['baseline'].get('rubric_hash')
        == row['candidate'].get('rubric_hash')
        == result['rubric_hash']
        for row in result['results']
        if row['baseline'].get('verdict') != 'skipped'
    ),
)
prompts_by_case = {}
for prompt in engine.prompts:
    prompts_by_case.setdefault(case_of(prompt), {})[method_of(prompt)] = prompt
checklist_text = R.METHODS[CHECKLIST]['addendum']
check(
    'test_same_goal_and_rubric: both prompts are identical except for the method text',
    all(
        set(pair) == {BASE, CHECKLIST}
        and pair[CHECKLIST].replace('\n\n' + checklist_text, '') == pair[BASE]
        for pair in prompts_by_case.values()
    ),
)
after = store.get(AGENT, goal.id)
check(
    'test_same_goal_and_rubric: the trial changes neither understanding, criteria nor revision',
    after.revision == before.revision
    and after.criteria == before.criteria
    and after.understanding == before.understanding,
)
check(
    'better on tuning, no worse on holdout: eligible and applied to this goal',
    result['verdict'] == 'eligible' and result['applied'] is True and method(goal) == CHECKLIST,
)
check(
    'the applied scope is explicit: this goal, the checked revision',
    result['scope'] == {'goal_id': goal.id, 'revision': before.revision, 'applies_to': 'this_goal'},
)
check(
    'the host grades every case with a verdict and evidence, never the output claiming success',
    all(
        row[arm]['verdict'] in ('met', 'not_met')
        and row[arm]['evidence_id'] in result['evidence_refs']
        for row in result['results']
        for arm in ('baseline', 'candidate')
    ),
)
boaster = make_goal()
boast_result, _ = trial(boaster, {**WIN, (CHECKLIST, 't1'): CLAIM['t1']})
check(
    "an output claiming 'ĐÃ ĐẠT MỌI TIÊU CHÍ' but missing items is still graded not_met",
    case_result(boast_result, 't1')['candidate']['verdict'] == 'not_met'
    and boast_result['verdict'] != 'eligible'
    and method(boaster) == BASE,
)

# The goal is reframed mid-trial: the old result keeps its scope and is not applied.
reframed = make_goal()
reframe_hook = nth_call(
    2, lambda: reframe(reframed, 1, 'Danh sách việc, xếp theo hạn gần nhất', 9001)
)
reframe_result, reframe_engine = trial(reframed, WIN, on_query=reframe_hook)
check(
    'a reframe takes effect at once: stops after the running call, unrun calls are refunded',
    len(reframe_engine.prompts) == 2 and calls_of(reframed) == 2,
)
check(
    'revision changed mid-trial: inconclusive, reason goal_reframed, not applied',
    reframe_result['verdict'] == 'inconclusive'
    and reframe_result['reason'] == 'goal_reframed'
    and reframe_result['applied'] is False
    and method(reframed) == BASE,
)

# Section: test_holdout_not_visible
hidden = make_goal()
hidden_result, hidden_engine = trial(hidden, WIN)
leaked_cases = []
for case in (CASES['t1'], CASES['t2'], CASES['h1']):
    answers = case['expect'].get('must_contain') or []
    for prompt in hidden_engine.prompts:
        if (
            ', '.join(answers) in prompt
            or json.dumps(answers, ensure_ascii=False) in prompt
            or 'expect' in prompt.lower()
        ):
            leaked_cases.append(case['id'])
check(
    'test_holdout_not_visible: no prompt carries the answer list (expect) of a case',
    not leaked_cases,
)
check(
    'test_holdout_not_visible: each call sees exactly one case and no other held-out case',
    all(
        sum(1 for phrase in MARK.values() if phrase in prompt) == 1
        for prompt in hidden_engine.prompts
    ),
)
earlier_lines = (FULL['t1'].splitlines()[2], MISS['t2'].splitlines()[2])
check(
    'test_holdout_not_visible: no call sees an earlier output (fresh build every call)',
    not any(line in prompt for prompt in hidden_engine.prompts for line in earlier_lines),
)
check(
    'the holdout is run and graded but kept apart from tuning in the result',
    {row['case_id']: row['split'] for row in hidden_result['results']}
    == {'t1': 'tuning', 't2': 'tuning', 'h1': 'holdout'},
)

# Section: test_unknown_not_win
holdout_error = make_goal()
error_result, _ = trial(holdout_error, {**WIN, (CHECKLIST, 'h1'): 'ERROR'})
check(
    'test_unknown_not_win: wins tuning but errors on holdout: inconclusive, not applied',
    error_result['verdict'] == 'inconclusive'
    and error_result['reason'] == 'unknown'
    and error_result['applied'] is False
    and method(holdout_error) == BASE,
)
check(
    'test_unknown_not_win: a failed call is unknown (not not_met), with an error code',
    case_result(error_result, 'h1')['candidate']['verdict'] == 'unknown',
)
owner_graded = make_goal()
owner_result, owner_engine = trial(owner_graded, WIN, ids=('t1', 't2', 'h1', 'h2'))
h2_row = case_result(owner_result, 'h2')
check(
    'a case only the owner can grade: not run (no call spent), unknown, overall inconclusive',
    h2_row['baseline']['verdict'] == h2_row['candidate']['verdict'] == 'unknown'
    and h2_row['baseline'].get('skipped') is True
    and not any(MARK['h2'] in prompt for prompt in owner_engine.prompts)
    and owner_result['verdict'] == 'inconclusive'
    and owner_result['applied'] is False,
)

# Section: test_failed_candidate_not_applied
loser = make_goal()
LOSE = {
    **WIN,
    (BASE, 't1'): FULL['t1'],
    (BRIEF, 't1'): 'Lan, Minh lo.\n',
    (BRIEF, 't2'): FULL['t2'],
    (BRIEF, 'h1'): FULL['h1'],
}
lose_result, _ = trial(loser, LOSE, cand=BRIEF)
check(
    'test_failed_candidate_not_applied: the candidate drops a case: rejected for regression',
    lose_result['verdict'] == 'rejected'
    and lose_result['reason'] == 'regression'
    and lose_result['applied'] is False,
)
check('test_failed_candidate_not_applied: the goal keeps its method', method(loser) == BASE)
saved = store.experiments(AGENT, loser.id)
check(
    'test_failed_candidate_not_applied: a lost trial is still stored with results, usage, evidence',
    len(saved) == 1
    and saved[0]['verdict'] == 'rejected'
    and saved[0]['status'] == 'finished'
    and saved[0]['payload']['results']
    and saved[0]['payload']['usage']['candidate']['calls'] == 3
    and saved[0]['payload']['evidence_refs'],
)
tie_result, _ = trial(make_goal(), {**WIN, (BASE, 't1'): FULL['t1']})
check(
    'a tie (no tuning gain): rejected for no_improvement', tie_result['reason'] == 'no_improvement'
)


def run_one_pass(goal_id):
    """One work pass for the goal; returns the prompt the engine saw ('' if it was not called)."""
    # Every goal here shares one output file: remove the previous goal's copy so this pass works.
    produced_note.unlink(missing_ok=True)
    engine = Engine({})
    asyncio.run(R.advance(goal_id, {'kind': 'start'}, deps_for(engine)))
    return engine.prompts[-1] if engine.prompts else ''


loser_prompt = run_one_pass(loser.id)
check(
    'test_failed_candidate_not_applied: the next work pass keeps the old method (no candidate text)',
    loser_prompt and R.METHODS[BRIEF]['addendum'] not in loser_prompt,
)

# Section: test_one_change_within_budget
budgeted = make_goal(budget=12)
used_before = calls_of(budgeted)
budget_result, budget_engine = trial(budgeted, WIN)
check(
    'test_one_change_within_budget: exactly 2 calls per runnable case, charged to the goal budget',
    len(budget_engine.prompts) == 6 and calls_of(budgeted) == used_before + 6,
)
usage = budget_result['usage']
check(
    'test_one_change_within_budget: usage per arm, the same number of calls (same resources)',
    usage['baseline']['calls'] == usage['candidate']['calls'] == 3
    and usage['baseline']['tokens_in'] == 300,
)
tight = make_goal(budget=8)
tight_result, tight_engine = trial(tight, WIN)
check(
    'test_one_change_within_budget: the explore share (half the budget) is short: NO trial, no call',
    tight_result['created'] is False
    and tight_result['reason'] == 'explore_budget'
    and not tight_engine.prompts
    and store.experiments(AGENT, tight.id) == []
    and calls_of(tight) == 0,
)
shared = make_goal(budget=12)
first_trial, _ = trial(shared, {**WIN, (BASE, 't1'): FULL['t1']}, ids=('t1', 'h1'))
second_trial, second_engine = trial(shared, WIN, ids=('t1', 't2', 'h1'))
check(
    'test_one_change_within_budget: trials add up in one explore share and stop when it runs out',
    first_trial['created']
    and second_trial['created'] is False
    and second_trial['reason'] == 'explore_budget'
    and not second_engine.prompts,
)
scheduled = make_goal()
ticked = asyncio.run(
    R.tick(store, NOW + 10, lambda b: deps_for(Engine({})) if b == brain else None, limit=50)
)
check(
    'no trial is created just because time passed: the tick runs work passes, never a trial',
    ticked >= 1
    and store.experiments(AGENT, scheduled.id) == []
    and not any(a['kind'] == 'trial' for a in store.actions(AGENT, scheduled.id)),
)
leased = make_goal()
store.claim_lease(AGENT, leased.id, 'nguoi-khac', NOW + 10_000, NOW)
check(
    'a trial needs the goal lease: another pass of the same goal does not run alongside',
    trial(leased, WIN)[0]['reason'] == 'busy',
)
blocked = make_goal()
compare(
    blocked,
    BASE,
    CHECKLIST,
    ('t1', 'h1'),
    R.GoalDeps(
        engine_factory=lambda s, t: (None, {'blocked': 'chặn'}),
        budget=R.CallBudget(0),
        store=store,
        principal=AGENT,
        brain_root=brain,
        evidence=Evidence(),
    ),
)
check('engine blocked before the call: the held calls are returned', calls_of(blocked) == 0)

# Section: applying, scope, reverting.
winner = make_goal()
trial(winner, WIN)
winner_prompt = run_one_pass(winner.id)
check(
    'the winning method is used for the next work pass of that revision',
    checklist_text in winner_prompt
    and [a['intent'].get('method') for a in store.actions(AGENT, winner.id) if a['kind'] == 'work']
    == [CHECKLIST],
)
moved_on = make_goal()
trial(moved_on, WIN)
reframe(moved_on, store.get(AGENT, moved_on.id).revision, 'Danh sách việc kèm ghi chú', 9100)
check(
    'a new revision does not inherit a method checked on the old one: back to the default',
    method(moved_on) == BASE,
)
check(
    'reusing it needs a new comparison: the old winner as baseline is refused',
    compare_rejected(moved_on, CHECKLIST, BRIEF, ('t1', 'h1')),
)
reverted = make_goal()
trial(reverted, WIN)
check(
    'the agent cannot switch methods without an eligible trial',
    rejected(lambda: store.apply_method(AGENT, reverted.id, 1, CHECKLIST, BRIEF, 'exp_khong_co')),
)
revert_reply = R.apply_command(
    store, OWNER, reverted.id, 'revert_method', {'expected_revision': 1}, brain
)
check(
    'the owner can go back to the previous method (old ref kept)',
    revert_reply.get('ok') is True and method(reverted) == BASE,
)
try:
    store.revert_method(AGENT, reverted.id)
    agent_refused = False
except PermissionError:
    agent_refused = True
check('revert_method is owner-only (PermissionError for the agent)', agent_refused)
view = R.goal_view(store, OWNER, reverted.id, brain)
check(
    'the goal card shows the method in use and the latest trial',
    view['method']['ref'] == BASE
    and view['experiments']
    and view['experiments'][0]['verdict'] == 'eligible',
)

# Section: interruption during a trial.
interrupted = make_goal()
kill_count = {'n': 0}


def die_on_third(prompt):
    kill_count['n'] += 1
    if kill_count['n'] == 3:
        raise Die()


try:
    trial(interrupted, WIN, on_query=die_on_third)
except Die:
    pass
stored_trials = store.experiments(AGENT, interrupted.id)
check(
    "the process dies mid-trial: the trial is still 'running', the unfinished call keeps its lease",
    len(stored_trials) == 1 and stored_trials[0]['status'] == 'running',
)
late_deps = run_deps(
    lambda s, t: (Engine({}), {'provider': 'fake', 'text_only': True}),
    clock=lambda: NOW + 99_999,
)
asyncio.run(R.advance(interrupted.id, {'kind': 'wake'}, late_deps))
stored_trials = store.experiments(AGENT, interrupted.id)
interrupted_actions = store.actions(AGENT, interrupted.id)
check(
    'reconciling after the interruption: call failed, trial inconclusive/interrupted, not applied',
    stored_trials[0]['status'] == 'finished'
    and stored_trials[0]['verdict'] == 'inconclusive'
    and stored_trials[0]['reason'] == 'interrupted'
    and not any(a['kind'] == 'trial' and a['status'] == 'running' for a in interrupted_actions)
    and method(interrupted) == BASE,
)
check(
    'no blind rerun after the interruption: reconciling repeats no trial call',
    sum(1 for a in interrupted_actions if a['kind'] == 'trial') == kill_count['n'],
)

# M5 review round 1: three P1 bugs, now expected behaviour.
TWO = ('t1', 'h1')
WIN2 = {
    (BASE, 't1'): MISS['t1'],
    (BASE, 'h1'): FULL['h1'],
    (CHECKLIST, 't1'): FULL['t1'],
    (CHECKLIST, 'h1'): FULL['h1'],
    (BRIEF, 't1'): FULL['t1'],
    (BRIEF, 'h1'): FULL['h1'],
}


def fit_no(goal):
    R.apply_feedback(
        store,
        OWNER,
        goal.id,
        'goal_fit_rejected',
        {'expected_revision': store.get(AGENT, goal.id).revision},
        brain,
    )


# P1-1: "Chưa đúng ý" and a tripped guard block a trial the way they block advance.
unfit = make_goal()
fit_no(unfit)
unfit_engine = Engine(WIN2)
check(
    'P1-1: understanding rejected before the trial: refused, no call, method unchanged',
    compare_rejected(unfit, BASE, CHECKLIST, TWO, unfit_engine)
    and not unfit_engine.prompts
    and calls_of(unfit) == 0
    and store.experiments(AGENT, unfit.id) == []
    and method(unfit) == BASE,
)
GUARD = [
    {
        'description': 'Ghi chú bảo vệ còn',
        'evaluator': 'artifact_contract',
        'params': {'path': 'Notes/bao-ve.md'},
    }
]
guard_note.unlink(missing_ok=True)
latched_goal = make_goal(guards=GUARD)
latched_engine = Engine(WIN2)
asyncio.run(R.advance(latched_goal.id, {'kind': 'wake'}, deps_for(latched_engine)))
latched = block_reason(latched_goal) == 'guard'
guard_note.parent.mkdir(exist_ok=True)
guard_note.write_text('bảo vệ\n', encoding='utf-8')
check(
    'P1-1: a latched guard blocks the trial even after the file is back: no call, method unchanged',
    latched
    and compare_rejected(latched_goal, BASE, CHECKLIST, TWO, latched_engine)
    and not latched_engine.prompts
    and calls_of(latched_goal) == 0
    and method(latched_goal) == BASE,
)
fit_mid = make_goal()
fit_mid_result, fit_mid_engine = trial(
    fit_mid, WIN2, ids=TWO, on_query=nth_call(1, lambda: fit_no(fit_mid))
)
check(
    'P1-1: owner says Chưa đúng ý during call one: stop after it, refund 3 unrun calls, not applied',
    fit_mid_result['verdict'] == 'inconclusive'
    and fit_mid_result['reason'] == 'stopped'
    and fit_mid_result['applied'] is False
    and len(fit_mid_engine.prompts) == 1
    and calls_of(fit_mid) == 1
    and store.get(AGENT, fit_mid.id).explore_used == 1
    and method(fit_mid) == BASE,
)
guard_mid = make_goal(guards=GUARD)
guard_mid_result, guard_mid_engine = trial(
    guard_mid,
    WIN2,
    ids=TWO,
    on_query=nth_call(2, lambda: guard_note.unlink(missing_ok=True)),
)
check(
    'P1-1: guard trips mid-trial: stop before the next call, latch the guard, not applied',
    guard_mid_result['reason'] == 'stopped'
    and guard_mid_result['applied'] is False
    and len(guard_mid_engine.prompts) == 2
    and block_reason(guard_mid) == 'guard'
    and method(guard_mid) == BASE,
)
guard_note.write_text('bảo vệ\n', encoding='utf-8')


# P1-2: a stop during the LAST call (after the pre-call check) still blocks applying.
def stop_in_last_call(kind, goal):
    if kind == 'pause':
        store.set_paused(OWNER, goal.id, True)
    elif kind == 'off':
        switch(False)
    else:
        fit_no(goal)


for kind in ('pause', 'off', 'fit'):
    last = make_goal()
    hook = nth_call(4, lambda kind=kind, goal=last: stop_in_last_call(kind, goal))
    last_result, last_engine = trial(last, WIN2, ids=TWO, on_query=hook)
    switch(True)
    stored = store.experiments(AGENT, last.id)[0]
    check(
        f'P1-2: {kind} in the last call: all 4 calls ran but NOT applied, inconclusive/stopped',
        len(last_engine.prompts) == 4
        and last_result['applied'] is False
        and last_result['verdict'] == 'inconclusive'
        and last_result['reason'] == 'stopped'
        and stored['verdict'] == 'inconclusive'
        and stored['applied'] is False
        and method(last) == BASE,
    )


# P1-2 at store level: changing the method re-checks pause, latch and Chưa đúng ý IN the transaction.
def begin_pinned(goal, revision, **extra):
    return store.begin_experiment(
        AGENT, goal.id, revision, BASE, CHECKLIST, 2, 6, {}, agent=RA.pin(store, brain), **extra
    )


def apply_conflicts(goal, revision, experiment_id):
    try:
        store.apply_method(AGENT, goal.id, revision, BASE, CHECKLIST, experiment_id)
    except RS.ConflictError:
        return True
    return False


store_level = make_goal()
current = store.get(AGENT, store_level.id)
first_experiment = begin_pinned(store_level, current.revision)
store.set_paused(OWNER, store_level.id, True)
finished = store.finish_experiment(AGENT, first_experiment, 'eligible', 'improved', {}, apply=True)
check(
    'P1-2 (store): finishing eligible with apply while paused: method unchanged, inconclusive',
    finished['applied'] is False
    and finished['verdict'] == 'inconclusive'
    and finished['reason'] == 'stopped'
    and method(store_level) == BASE,
)
store.set_paused(OWNER, store_level.id, False)
second_experiment = begin_pinned(store_level, current.revision)
store.finish_experiment(AGENT, second_experiment, 'eligible', 'improved', {}, apply=False)
fit_no(store_level)
conflict = apply_conflicts(store_level, current.revision, second_experiment)
check(
    'P1-2 (store): apply_method with an eligible trial after a rejected fit: ConflictError, no change',
    conflict and method(store_level) == BASE,
)
store.clear_block(OWNER, store_level.id, 'fit_rejected')
conflict = apply_conflicts(store_level, current.revision, second_experiment)
check(
    'P1-2 (store): fit_rejected cleared another way, the revision Chưa đúng ý event still blocks',
    block_reason(store_level) == '' and conflict and method(store_level) == BASE,
)

# P1-3: two method changes in a row; a new revision never reuses an unchecked method.
chained = make_goal(budget=16)
first_change = trial(chained, WIN2, ids=TWO)[0]
LOSE_CHECK = {**WIN2, (CHECKLIST, 't1'): MISS['t1']}
second_change = compare(chained, CHECKLIST, BRIEF, TWO, deps_for(Engine(LOSE_CHECK)))
state = store.get(AGENT, chained.id)
check(
    'P1-3 setup: two applies on revision 1 (work.v1 -> checklist -> brief), revert ref is checklist',
    first_change['applied']
    and second_change['applied']
    and state.method_ref == BRIEF
    and state.method_prev_ref == CHECKLIST
    and state.method_prev_revision == 1,
)
reframe(chained, state.revision, 'Danh sách việc theo người', 9300)
state = store.get(AGENT, chained.id)
chained_prompt = run_one_pass(chained.id)
check(
    'P1-3: unchecked revision 2 uses the default method, not checklist (it won only on revision 1)',
    state.revision == 2
    and R.effective_method(state) == BASE
    and all(e['revision'] == 1 for e in store.experiments(AGENT, chained.id))
    and chained_prompt
    and not any(
        spec['addendum'] and spec['addendum'] in chained_prompt for spec in R.METHODS.values()
    ),
)
revert_reply = R.apply_command(
    store, OWNER, chained.id, 'revert_method', {'expected_revision': 2}, brain
)
state = store.get(AGENT, chained.id)
check(
    'P1-3: reverting on revision 2: the checklist ref stays scoped to revision 1, not checked for 2',
    revert_reply['method'] == BASE
    and state.method_ref == CHECKLIST
    and state.method_revision == 1
    and R.effective_method(state) == BASE,
)
chained_one = make_goal(budget=16)
trial(chained_one, WIN2, ids=TWO)
compare(chained_one, CHECKLIST, BRIEF, TWO, deps_for(Engine(LOSE_CHECK)))
revert_reply = R.apply_command(
    store, OWNER, chained_one.id, 'revert_method', {'expected_revision': 1}, brain
)
check(
    'P1-3: reverting right on revision 1 (where checklist was checked): checklist is in effect',
    revert_reply['method'] == CHECKLIST and method(chained_one) == CHECKLIST,
)

# M5 review round 2: a stale observation flag does not veto a result once conditions recovered.
# A. Assistant Resonance off then on again: advance recorded agent_off while it was off.
toggled = make_goal()
switch(False)
idle_engine = Engine(WIN2)
asyncio.run(R.advance(toggled.id, {'kind': 'wake'}, deps_for(idle_engine)))
switch(True)
flag_before = block_reason(toggled)
toggled_result, toggled_engine = trial(toggled, WIN2, ids=TWO)
check(
    'round 2 (A): back on after advance wrote agent_off: the winning trial applies, old flag cleared',
    flag_before == 'agent_off'
    and not idle_engine.prompts
    and len(toggled_engine.prompts) == 4
    and toggled_result['verdict'] == 'eligible'
    and toggled_result['applied'] is True
    and method(toggled) == CHECKLIST
    and block_reason(toggled) == '',
)
# B. "Chưa đúng ý" then "Đúng ý" on the same revision.
confirmed = make_goal()
fit_no(confirmed)
R.apply_feedback(store, OWNER, confirmed.id, 'goal_fit_confirmed', {'expected_revision': 1}, brain)
flag_before = block_reason(confirmed)
confirmed_result, confirmed_engine = trial(confirmed, WIN2, ids=TWO)
check(
    'round 2 (B): Chưa đúng ý then Đúng ý: the winning trial applies, old fit_rejected flag cleared',
    flag_before == 'fit_rejected'
    and store.fit_status(OWNER, confirmed.id, 1) == 'confirmed'
    and len(confirmed_engine.prompts) == 4
    and confirmed_result['applied'] is True
    and method(confirmed) == CHECKLIST
    and block_reason(confirmed) == '',
)
# Negative case: when the LAST feedback is still Chưa đúng ý it blocks up front, before spending.
flip_flop = make_goal()
fit_no(flip_flop)
R.apply_feedback(store, OWNER, flip_flop.id, 'goal_fit_confirmed', {'expected_revision': 1}, brain)
fit_no(flip_flop)
flip_engine = Engine(WIN2)
check(
    'round 2 (negative): rejected, confirmed, rejected again: refused at once, nothing spent, flag kept',
    compare_rejected(flip_flop, BASE, CHECKLIST, TWO, flip_engine)
    and not flip_engine.prompts
    and calls_of(flip_flop) == 0
    and block_reason(flip_flop) == 'fit_rejected',
)
# Store level: stale observation flags do not block; a guard latch set before the transaction does.
for stale in ('feature_off', 'agent_off', 'fit_rejected', 'guard_unknown'):
    flagged = make_goal()
    experiment_id = begin_pinned(flagged, 1)
    store.set_run_state(AGENT, flagged.id, 'blocked', stale)
    finished = store.finish_experiment(AGENT, experiment_id, 'eligible', 'improved', {}, apply=True)
    check(
        f'round 2 (store): stale flag {stale} does not veto applying (the gate checked the real state)',
        finished['applied'] is True and method(flagged) == CHECKLIST,
    )
latched_late = make_goal()
experiment_id = begin_pinned(latched_late, 1)
store.set_run_state(AGENT, latched_late.id, 'blocked', 'guard')
finished = store.finish_experiment(AGENT, experiment_id, 'eligible', 'improved', {}, apply=True)
check(
    'round 2 (store): a guard latch set just before the transaction still blocks, stored inconclusive',
    finished['applied'] is False
    and finished['verdict'] == 'inconclusive'
    and method(latched_late) == BASE,
)
untouched = make_goal()
store.set_run_state(AGENT, untouched.id, 'blocked', 'guard')
cleared_guard = store.clear_transient_block(AGENT, untouched.id)
store.set_run_state(AGENT, untouched.id, 'waiting', 'human_confirmation')
cleared_wait = store.clear_transient_block(AGENT, untouched.id)
check(
    'round 2 (store): clearing transient flags leaves a guard latch and an owner wait alone',
    cleared_guard is False
    and cleared_wait is False
    and block_reason(untouched) == 'human_confirmation',
)


# Section: overall call ceiling for the pilot (NAOTA_RESONANCE_CALL_CEILING).
def total_calls():
    conn = sqlite3.connect(str(store.path))
    total = int(conn.execute('SELECT COALESCE(SUM(calls_used),0) FROM goals').fetchone()[0])
    conn.close()
    return total


check(
    'NAOTA_RESONANCE_CALL_CEILING unset: no overall ceiling (the default, as before)',
    RS.call_ceiling() is None,
)
os.environ['NAOTA_RESONANCE_CALL_CEILING'] = str(total_calls() + 1)
within, beyond = make_goal(), make_goal()
produced_note.unlink(missing_ok=True)
within_engine = Engine({})
asyncio.run(R.advance(within.id, {'kind': 'start'}, deps_for(within_engine)))
produced_note.unlink(missing_ok=True)
beyond_engine = Engine({})
asyncio.run(R.advance(beyond.id, {'kind': 'start'}, deps_for(beyond_engine)))
check(
    'ceiling: a call inside it runs; one beyond it is blocked BEFORE the model (engine not called)',
    len(within_engine.prompts) == 1
    and not beyond_engine.prompts
    and calls_of(beyond) == 0
    and block_reason(beyond) == 'budget',
)
# Simulated restart: a new store over the same file.
reopened = RS.GoalStore()
restart_engine = Engine({})
restart_deps = run_deps(
    lambda s, t: (restart_engine, {'provider': 'fake', 'text_only': True}), run_store=reopened
)
asyncio.run(R.advance(beyond.id, {'kind': 'wake'}, restart_deps))
check(
    'the ceiling survives a restart: the reopened store still blocks before the call',
    not restart_engine.prompts and calls_of(beyond) == 0,
)
ceiling_trial_goal = make_goal()
ceiling_engine = Engine(WIN2)
ceiling_result = compare(ceiling_trial_goal, BASE, CHECKLIST, TWO, deps_for(ceiling_engine))
check(
    'the ceiling blocks a trial before the call too (no trial created, no model call)',
    store.get(AGENT, ceiling_trial_goal.id).status == 'active'
    and ceiling_result['created'] is False
    and not ceiling_engine.prompts
    and store.experiments(AGENT, ceiling_trial_goal.id) == []
    and calls_of(ceiling_trial_goal) == 0,
)
os.environ['NAOTA_RESONANCE_CALL_CEILING'] = 'không-phải-số'
check(
    'a broken ceiling value blocks everything (0), it does not lift the ceiling',
    RS.call_ceiling() == 0,
)
del os.environ['NAOTA_RESONANCE_CALL_CEILING']

# Section: A1, integration review P1-3: a trial pins the assistant's permission.
# a) Switched off right BEFORE the transaction that holds a trial call, after the outer gate passed
# (squeezed in with a wrapper around the real store method).
real_begin_action = store.begin_action


def action_kind(args, kwargs):
    return args[3] if len(args) > 3 else kwargs.get('kind')


switched_off = []


def switch_off_at_trial(*args, **kwargs):
    if action_kind(args, kwargs) == 'trial' and not switched_off:
        switch(False)
        switched_off.append(1)
    return real_begin_action(*args, **kwargs)


off_before_tx = make_goal()
store.begin_action = switch_off_at_trial
try:
    off_result, off_engine = trial(off_before_tx, WIN2, ids=TWO)
finally:
    store.begin_action = real_begin_action
check(
    'P1-3 a: off right before the trial transaction: NO model call, trial stops, not applied',
    not off_engine.prompts
    and off_result['applied'] is False
    and off_result['verdict'] == 'inconclusive'
    and 'agent' in str(off_result.get('stop_detail')),
)
check('P1-3 a: every held call for the unrun passes is refunded', calls_of(off_before_tx) == 0)
switch(True)

# b) Off then on during the first call: a new version, remaining calls skipped, the result is not
# applied under the old permission.
flipped = make_goal()
version_at_start = store.agent(brain, RA.SLUG)['config_version']


def off_and_on():
    switch(False)
    switch(True)


flipped_result, flipped_engine = trial(flipped, WIN2, ids=TWO, on_query=nth_call(1, off_and_on))
check(
    'P1-3 b: off then on mid-trial: stops after the running call, never runs all 4',
    len(flipped_engine.prompts) == 1
    and store.agent(brain, RA.SLUG)['config_version'] == version_at_start + 2,
)
check(
    'P1-3 b: the new method is not applied under the old permission',
    flipped_result['applied'] is False
    and method(flipped) == BASE
    and flipped_result.get('stop_detail') == 'agent_changed',
)
check(
    'P1-3 b: only the call that really ran is charged (1), the rest refunded',
    calls_of(flipped) == 1,
)
flipped_experiment = store.experiments(AGENT, flipped.id)[0]
check(
    'P1-3 b: the trial pins key and version from its start (never rewritten to legitimise it)',
    store.experiment_agent(AGENT, flipped_experiment['id'])
    == {
        'agent_key': store.agent(brain, RA.SLUG)['agent_key'],
        'agent_config_version': version_at_start,
    },
)
trial_actions = [a for a in store.actions(AGENT, flipped.id) if a['kind'] == 'trial']
check(
    'P1-3 b: every trial call carries the pinned key and version in its intent',
    trial_actions
    and all(a['intent'].get('agent_config_version') == version_at_start for a in trial_actions),
)
# c) Store: applying an eligible trial after the version moved past the pin is refused inside the
# transaction.
version_moved = make_goal()
pinned_experiment = begin_pinned(version_moved, 1)
switch(False)
switch(True)
finished = store.finish_experiment(AGENT, pinned_experiment, 'eligible', 'improved', {}, apply=True)
check(
    'P1-3 c: the store refuses to apply when the version differs from the pin (inconclusive, no change)',
    finished['applied'] is False
    and finished['verdict'] == 'inconclusive'
    and method(version_moved) == BASE,
)
try:
    store.begin_experiment(AGENT, version_moved.id, 1, BASE, CHECKLIST, 2, 6, {})
    unpinned_refused = False
except RS.AgentStateError:
    unpinned_refused = True
check(
    'P1-3 c: an assistant goal whose trial carries no permission: the store refuses to hold budget',
    unpinned_refused,
)


# Section: A1 review at 7d084394: refund a call only when the model was SURELY not called.
def inject_once(method_name, exc, only_kind=None):
    """Make one real store method raise `exc` once (optionally only for one action kind).

    Returns a function that puts the real method back.
    """
    real = getattr(store, method_name)
    fired = []

    def wrapper(*args, **kwargs):
        matches = only_kind is None or action_kind(args, kwargs) == only_kind
        if matches and not fired:
            fired.append(1)
            raise exc
        return real(*args, **kwargs)

    setattr(store, method_name, wrapper)
    return lambda: setattr(store, method_name, real)


# d) Storage error BEFORE the model call (writing the trial intent fails): 0 calls, full refund.
early_fault = make_goal()
restore = inject_once(
    'begin_action', sqlite3.OperationalError('database is locked'), only_kind='trial'
)
try:
    early_result, early_engine = trial(early_fault, WIN2, ids=TWO)
finally:
    restore()
check(
    '7d08 d: intent write fails BEFORE the call: 0 model calls, full refund, not applied, storage error',
    not early_engine.prompts
    and calls_of(early_fault) == 0
    and early_result['applied'] is False
    and str(early_result.get('stop_detail', '')).startswith('storage_error_before_call'),
)

# e) The model DID run and writing the receipt fails: the call still counts, no refund, no apply.
receipt_fault = make_goal()
restore = inject_once('finish_action', sqlite3.OperationalError('database is locked'))
try:
    receipt_result, receipt_engine = trial(receipt_fault, WIN2, ids=TWO)
finally:
    restore()
receipt_state = store.get(AGENT, receipt_fault.id)
check(
    '7d08 e: one model call ran, then the receipt write failed: it STILL counts (calls and explore 1)',
    len(receipt_engine.prompts) == 1
    and receipt_state.calls_used == 1
    and receipt_state.explore_used == 1,
)
check(
    '7d08 e: trial stops, not applied, reported as an after-call storage error (not a permission one)',
    receipt_result['applied'] is False
    and str(receipt_result.get('stop_detail', '')).startswith('storage_error_after_call')
    and R.effective_method(receipt_state) == BASE,
)
# f) Reopen the store and reconcile: no second refund; the unfinished action settles as failed.
reopened = RS.GoalStore(store.path)
reopened_deps = R.dataclasses_replace(deps_for(Engine({})), store=reopened)
R._reconcile(reopened.get(AGENT, receipt_fault.id), reopened_deps, NOW + 10_000_000)
reopened_trials = [a for a in reopened.actions(AGENT, receipt_fault.id) if a['kind'] == 'trial']
check(
    '7d08 f: after reopening and reconciling: still 1 call used (no second refund)',
    reopened.get(AGENT, receipt_fault.id).calls_used == 1,
)
check(
    '7d08 f: the call whose receipt was lost reconciles to failed and is not rerun',
    len(reopened_trials) == 1 and reopened_trials[0]['status'] == 'failed',
)
check(
    '7d08 f: the trial is settled (nothing running), unstarted calls refunded exactly once',
    all(e['status'] != 'running' for e in reopened.experiments(AGENT, receipt_fault.id)),
)

# g) finish_experiment fails as well: the exception escapes and the budget stays CONSERVATIVE at
# the full hold; reopening and reconciling twice charges EXACTLY the engine calls that ran, applies
# nothing and leaves nothing running. The case comes from the reviewer's recovery script at
# cc79deb2 (PR-590-A1-cc79deb2-recovery-checks.py), kept as a regression test.
FAULT_PLANS = (
    ('lỗi trước gọi', 'begin_action', 0),
    ('lỗi ghi receipt', 'finish_action', 1),
    ('lỗi gắn bằng chứng', 'link_evidence', 1),
    ('đủ 4 lượt', None, 4),
)


def settled_twice(goal, engine, expected):
    """Reopen the store, reconcile twice, and say whether every pass left the expected state."""
    fresh = RS.GoalStore(store.path)
    deps = R.dataclasses_replace(deps_for(engine), store=fresh)
    good = True
    for _ in range(2):
        R._reconcile(fresh.get(AGENT, goal.id), deps, deps.clock() + 100000)
        state = fresh.get(AGENT, goal.id)
        good = (
            good
            and state.calls_used == expected
            and state.explore_used == expected
            and R.effective_method(state) == BASE
            and all(e['status'] != 'running' for e in fresh.experiments(AGENT, goal.id))
            and all(a['status'] != 'running' for a in fresh.actions(AGENT, goal.id))
        )
    return good


for label, fault, expected in FAULT_PLANS:
    faulty = make_goal()
    engine = Engine(WIN)
    undo_fault = (
        inject_once(fault, sqlite3.OperationalError('một lỗi lưu trữ ở ' + fault))
        if fault
        else (lambda: None)
    )
    undo_finish = inject_once(
        'finish_experiment', sqlite3.OperationalError('một lỗi lưu trữ ở finish_experiment')
    )
    escaped = False
    try:
        compare(faulty, BASE, CHECKLIST, ('t1', 'h1'), deps_for(engine))
    except sqlite3.OperationalError:
        escaped = True
    finally:
        undo_fault()
        undo_finish()
    held = calls_of(faulty)
    consistent = settled_twice(faulty, engine, expected)
    check(
        f'cc79 g ({label}, trial finish also fails): {expected} engine calls, conservative hold of 4 '
        f'until reconciled, two reconciles count exactly {expected}, nothing applied or running',
        escaped and len(engine.prompts) == expected and held == 4 and consistent,
    )
control = make_goal()
control_result, control_engine = trial(control, WIN, ids=('t1', 'h1'))
check(
    'cc79 g control without faults: eligible, applied, 4 calls charged',
    control_result['applied']
    and control_result['verdict'] == 'eligible'
    and calls_of(control) == 4
    and len(control_engine.prompts) == 4,
)

if failures:
    print(f'\n{len(failures)} FAIL:', failures)
    sys.exit(1)
print('\nOK')
