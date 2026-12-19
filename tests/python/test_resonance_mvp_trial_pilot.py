"""Resonance M5 live pilot: one improvement trial through the chosen background engine and the real
EvidenceStore.

    NAOTA_RESONANCE_PILOT=1 NAOTA_RESONANCE_PILOT_SETTINGS=<real settings.json> \\
        python tests/run.py resonance_mvp_trial_pilot -v

Without NAOTA_RESONANCE_PILOT=1 the file skips itself, so CI never calls a model. When it runs:
- NAOTA_STATE_DIR is a fresh temp folder and only the engine CHOICE fields of the real
  settings.json are copied, never a key.
- The brain is a temp folder; the made-up data is the "pilot" part of
  tests/fixtures/resonance/mvp_cases.json.
- The engine is main._resonance_engine (the chosen background engine, text only, no fallback
  chain) and evidence goes to main._RESONANCE_EVIDENCE. Nothing is published to the brain and
  nothing is sent anywhere.
- The goal may spend 8 calls with an explore share of 4, so the trial needs exactly 4 real model
  calls (2 cases x 2 methods); a case only the owner can grade is not run.
Host properties are checked STRICTLY (budget, receipts, evidence, no publishing, no method change
unless eligible). The model's grades are only RECORDED: a real model may disagree with the
fixture's expectation.
NAOTA_RESONANCE_PILOT_OUT: where to write the JSON report (it holds no personal paths).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

if os.environ.get('NAOTA_RESONANCE_PILOT') != '1':
    print('pilot thật M5: bỏ qua (đặt NAOTA_RESONANCE_PILOT=1 để chạy)')
    print('\nOK')
    sys.exit(0)

state_dir = tempfile.mkdtemp(prefix='naota-resonance-m5p-')
os.environ['NAOTA_STATE_DIR'] = state_dir
settings_source = os.environ.get('NAOTA_RESONANCE_PILOT_SETTINGS', '')
if not settings_source or not Path(settings_source).is_file():
    print('FAIL pilot: thiếu NAOTA_RESONANCE_PILOT_SETTINGS trỏ tới settings.json thật')
    sys.exit(1)

ENGINE_CHOICE_FIELDS = ('auxiliary', 'main', 'engine', 'claude_model')
real_model = json.loads(Path(settings_source).read_text(encoding='utf-8')).get('model') or {}
chosen = {field: real_model[field] for field in ENGINE_CHOICE_FIELDS if field in real_model}
Path(state_dir, 'settings.json').write_text(
    json.dumps({'model': chosen}, ensure_ascii=False), encoding='utf-8', newline='\n'
)

# main must load only after the temp NAOTA_STATE_DIR is in place.
import main  # noqa: E402
import resonance as R  # noqa: E402
import resonance_store as RS  # noqa: E402

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


fixture_path = Path(ROOT) / 'tests' / 'fixtures' / 'resonance' / 'mvp_cases.json'
FIXTURE = json.loads(fixture_path.read_text(encoding='utf-8'))
PLAN = FIXTURE['pilot']
brain = Path(tempfile.mkdtemp(prefix='brain-m5p-')).resolve()
(brain / 'Naota').mkdir(parents=True)
(brain / 'Naota' / 'resonance.json').write_text('{"enabled": true}', encoding='utf-8')
brain_key = main._brain_key(str(brain))
agent = RS.Principal('agent', 'naota', brain_key)
store = main._resonance_store()


def no_model(s, t):
    return None, {'blocked': 'tạo mục tiêu không gọi model'}


request = {
    'principal': agent,
    'brain_root': brain_key,
    'session_id': 'pilot5',
    'message_id': 1,
    'user_text': FIXTURE['goal']['user_text'],
    'constraints': [],
    'budget_calls': 8,
    'proposal': dict(FIXTURE['goal']['proposal']),
}
forming = R.GoalDeps(engine_factory=no_model, budget=R.CallBudget(0), store=store)
goal = asyncio.run(R.form_goal(R.message_ref('pilot5', 1), request, forming))
# The pilot runs only the trial; the scheduler must not take a work pass of its own.
store.clear_wake(agent, goal.id)
deps = main._resonance_deps(brain_key)
chosen_cases = {'cases': [case for case in FIXTURE['cases'] if case['id'] in PLAN['case_ids']]}

started = time.time()
result = asyncio.run(
    R.compare_methods(goal.id, PLAN['baseline'], PLAN['candidate'], chosen_cases, deps)
)
elapsed = round(time.time() - started, 1)
after = store.get(agent, goal.id)
trial_actions = [a for a in store.actions(agent, goal.id) if a['kind'] == 'trial']
call_count = result['usage']['baseline']['calls'] + result['usage']['candidate']['calls']
check(
    'the trial is created inside the explore share, on the right revision',
    result['created'] and result['revision'] == goal.revision,
)
check(
    'at most 4 real model calls, exactly as many as charged to the budget',
    call_count <= 4 and after.calls_used == call_count and len(trial_actions) == call_count,
)
owner_rows = [row for row in result['results'] if row['case_id'] == 'h2']
check(
    'the owner-graded case (h2) is not run and is unknown on both arms',
    len(owner_rows) == 1
    and owner_rows[0]['baseline'].get('skipped') is True
    and owner_rows[0]['baseline']['verdict'] == owner_rows[0]['candidate']['verdict'] == 'unknown'
    and not any(a['intent'].get('case_id') == 'h2' for a in trial_actions),
)


def file_hash(receipt):
    return hashlib.sha256(Path(receipt['output_ref']).read_bytes()).hexdigest()


for action in trial_actions:
    receipt = action['receipt']
    if receipt.get('status') != 'succeeded':
        continue
    engine_info = receipt.get('engine', {})
    arm_case = f'{action["intent"].get("arm")}/{action["intent"].get("case_id")}'
    check(
        f'receipt {action["id"]} ({arm_case}): chosen provider, no tool calls, '
        'hash matches the file on disk',
        engine_info.get('provider') == engine_info.get('requested_provider')
        and receipt.get('tool_calls_observed') == 0
        and receipt.get('output_sha256') == file_hash(receipt),
    )
readable = [bool(main._RESONANCE_EVIDENCE.valid(ref)) for ref in result['evidence_refs']]
check('the trial evidence reads back from the real EvidenceStore', all(readable))
check('the trial publishes nothing into the brain', not (brain / 'Inbox').exists())
switched = R.effective_method(after) == PLAN['candidate']
check(
    'the method changes only when eligible',
    switched == (result['verdict'] == 'eligible' and result['applied']),
)
stored_trials = store.experiments(agent, goal.id)
check(
    'the trial result is stored (even when the candidate loses)',
    stored_trials and stored_trials[0]['verdict'] == result['verdict'],
)


def output_text(action):
    """The text a trial call wrote, or '' when there is none or it cannot be read."""
    ref = action['receipt'].get('output_ref')
    if not ref:
        return ''
    try:
        return Path(ref).read_text(encoding='utf-8')
    except OSError:
        return ''


def git_out(*args):
    done = subprocess.run(['git', *args], cwd=str(ROOT), capture_output=True, text=True, timeout=10)
    return done.stdout.strip()


try:
    head = git_out('rev-parse', 'HEAD')
    dirty = bool(git_out('status', '--porcelain', '--', 'server'))
except Exception:  # noqa: BLE001
    head, dirty = '', None

ARM_FIELDS = ('verdict', 'reason', 'skipped', 'output_sha256', 'error_code')


def case_summary(row):
    summary = {'case_id': row['case_id'], 'split': row['split']}
    for arm in ('baseline', 'candidate'):
        summary[arm] = {field: row[arm].get(field) for field in ARM_FIELDS}
    return summary


report = {
    'commit': head,
    'server_dirty': dirty,
    'seconds': elapsed,
    'engine': trial_actions[0]['receipt'].get('engine') if trial_actions else None,
    'baseline': PLAN['baseline'],
    'candidate': PLAN['candidate'],
    'verdict': result['verdict'],
    'reason': result['reason'],
    'applied': result['applied'],
    'rubric_hash': result['rubric_hash'],
    'usage': result['usage'],
    'calls_used': after.calls_used,
    'budget_calls': after.budget_calls,
    'explore_used': after.explore_used,
    'results': [case_summary(row) for row in result['results']],
    'outputs': [
        {
            'case_id': action['intent'].get('case_id'),
            'arm': action['intent'].get('arm'),
            'method': action['intent'].get('method'),
            'status': action['status'],
            'usage': action['receipt'].get('usage'),
            'text': output_text(action),
        }
        for action in trial_actions
    ],
}
headline = {key: report[key] for key in ('verdict', 'reason', 'applied', 'usage', 'results')}
print('PILOT_REPORT ' + json.dumps(headline, ensure_ascii=False)[:3000])
report_path = os.environ.get('NAOTA_RESONANCE_PILOT_OUT')
if report_path:
    # ensure_ascii: model output may hold a long dash, which the repo never allows verbatim.
    Path(report_path).write_text(
        json.dumps(report, ensure_ascii=True, indent=2) + '\n', encoding='utf-8', newline='\n'
    )

if failures:
    print(f'\n{len(failures)} FAIL:', failures)
    sys.exit(1)
print('\nOK')
