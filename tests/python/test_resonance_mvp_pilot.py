"""Resonance M3 live pilot: one goal with a follow-up event, driven through Naota's real host path.

    NAOTA_RESONANCE_PILOT=1 NAOTA_RESONANCE_PILOT_SETTINGS=<real settings.json> \\
        python tests/run.py resonance_mvp_pilot -v

Without NAOTA_RESONANCE_PILOT=1 the file skips itself, so CI never calls a model. When it runs:
- NAOTA_STATE_DIR is a fresh temp folder and only the engine CHOICE fields are copied from the
  real settings.json, never any key.
- The brain is a temp folder with made-up data; no real brain or account is touched.
- Work goes through main._resonance_tick (the scheduler beat), main._resonance_engine (the chosen
  background engine, text only, no fallback chain) and main._RESONANCE_EVIDENCE (the real
  EvidenceStore). Owner notices are captured locally instead of being sent.
- The goal may spend 3 model calls; the scenario needs 2.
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
    print('pilot thật M3: bỏ qua (đặt NAOTA_RESONANCE_PILOT=1 để chạy)')
    print('\nOK')
    sys.exit(0)

state_dir = tempfile.mkdtemp(prefix='naota-resonance-m3p-')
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


brain = Path(tempfile.mkdtemp(prefix='brain-pilot-')).resolve()
(brain / 'Naota').mkdir(parents=True)
(brain / 'Naota' / 'resonance.json').write_text('{"enabled": true}', encoding='utf-8')
(brain / 'Notes').mkdir()
old_note = brain / 'Notes' / 'ghi-chu-cu.md'
old_note.write_text('Ghi chú cũ, không được xoá.\n', encoding='utf-8')
weekly_note = brain / 'Inbox' / 'viec-tuan.md'
agent = RS.Principal('agent', 'naota', main._brain_key(str(brain)))

first_message = (
    'Dữ liệu mô phỏng, không phải việc thật. Duy trì giúp anh ghi chú Inbox/viec-tuan.md '
    'liệt kê việc đang dở: gửi báo giá cho khách B, kiểm kho bút bi, đặt lịch họp nhóm thứ Năm. '
    'Đừng xoá ghi chú cũ.'
)
second_message = 'Thêm việc: gia hạn tên miền trước cuối tháng.'
KEEP_OLD = 'Đừng xoá ghi chú cũ'


def note_criteria(words):
    return [
        {
            'description': 'Ghi chú việc đang dở có đủ các việc',
            'evaluator': 'artifact_contract',
            'params': {'path': 'Inbox/viec-tuan.md', 'min_chars': 60, 'must_contain': words},
        }
    ]


def no_model(s, t):
    return None, {'blocked': 'tạo mục tiêu không gọi model'}


store = main._resonance_store()
proposal = {
    'understanding': 'Duy trì ghi chú Inbox/viec-tuan.md liệt kê việc đang dở',
    'criteria': note_criteria(['báo giá', 'kho', 'họp']),
    'relevant_quote': 'Duy trì giúp anh ghi chú Inbox/viec-tuan.md',
    'horizon': {'kind': 'maintain'},
    'mode': 'maintain',
    'constraints': [KEEP_OLD],
    'guards': [
        {
            'description': 'Ghi chú cũ vẫn còn',
            'evaluator': 'artifact_contract',
            'params': {'path': 'Notes/ghi-chu-cu.md'},
        }
    ],
}
request = {
    'principal': agent,
    'brain_root': agent.brain_id,
    'session_id': 'pilot',
    'message_id': 1,
    'user_text': first_message,
    'constraints': [KEEP_OLD],
    'budget_calls': 3,
    'proposal': proposal,
}
forming_deps = R.GoalDeps(engine_factory=no_model, budget=R.CallBudget(0), store=store)
goal = asyncio.run(R.form_goal(R.message_ref('pilot', 1), request, forming_deps))

notices = []


async def capture_notice(owner_chat, text, **kw):
    notices.append({'chat': owner_chat, 'text': text})
    return True, ''


def work_rows():
    return [row for row in store.actions(agent, goal.id) if row['kind'] == 'work']


def last_assessment():
    return (store.assessments(agent, goal.id) or [{}])[-1]


# Nothing leaves the machine during the pilot.
main._notify_owner = capture_notice
started = time.time()
asyncio.run(main._resonance_tick())  # beat 1: a new goal is due at once
after_first = time.time()
first_verdict = last_assessment()
check(
    'beat 1: exactly one work pass with the real engine, receipt succeeded',
    [row['status'] for row in work_rows()] == ['succeeded'],
)
check(
    'beat 1: the file is in the brain and the host judges it met',
    weekly_note.is_file() and first_verdict.get('verdict') == 'met',
)
check(
    'beat 1: the maintain goal stays active with a bounded review wake',
    store.get(agent, goal.id).status == 'active'
    and any(wake['kind'] == 'work' for wake in store.wakes(agent, goal.id)),
)

# The follow-up event: the user adds one more item. Then FAKE A RESTART by opening a fresh store
# and dropping the old object.
R.revise_goal(
    store,
    agent,
    goal.id,
    1,
    {
        'relevant_quote': 'gia hạn tên miền',
        'criteria': note_criteria(['báo giá', 'kho', 'họp', 'tên miền']),
    },
    {
        'message_ref': R.message_ref('pilot', 2),
        'session_id': 'pilot',
        'message_id': 2,
        'user_text': second_message,
    },
)
main._RESONANCE_STORE = None
store = main._resonance_store()
asyncio.run(main._resonance_tick())  # beat 2: continues on revision 2
after_second = time.time()
asyncio.run(main._resonance_tick())  # beat 3: nothing is due
all_actions = store.actions(agent, goal.id)
work = [row for row in all_actions if row['kind'] == 'work']
second_verdict = last_assessment()
final_text = weekly_note.read_text(encoding='utf-8')
check(
    'beat 2 after the restart: one more pass, revision 2 met',
    len(work) == 2
    and work[-1]['revision'] == 2
    and second_verdict.get('verdict') == 'met'
    and second_verdict.get('revision') == 2,
)
check(
    'beat 2: the file has the new item and keeps the old ones',
    all(word in final_text.lower() for word in ('báo giá', 'kho', 'họp', 'tên miền')),
)
check('beat 3: nothing due means no extra call', len(work_rows()) == 2)
check('budget: exactly 2 of 3 calls spent', store.get(agent, goal.id).calls_used == 2)
check('the old note (guard) is untouched', old_note.is_file())
check('no em dash in the brain file', '\u2014' not in final_text)

evidence_matches = []
for item in store.evidence_for(agent, goal.id, 2):
    stored = main._RESONANCE_EVIDENCE.valid(item['evidence_id'])
    evidence_matches.append(bool(stored) and stored['content_hash'] == item['content_hash'])
check(
    'revision 2 evidence reads back from the real EvidenceStore with matching hashes',
    bool(evidence_matches) and all(evidence_matches),
)


def file_hash(receipt):
    return hashlib.sha256(Path(receipt['output_ref']).read_bytes()).hexdigest()


for row in work:
    receipt = row['receipt']
    engine_info = receipt.get('engine', {})
    check(
        f'receipt {row["id"]}: chosen provider, no tool calls, hash matches the file on disk',
        engine_info.get('provider') == engine_info.get('requested_provider')
        and receipt.get('tool_calls_observed') == 0
        and receipt.get('output_sha256') == file_hash(receipt),
    )


def without_local_path(receipt):
    """Copy of a receipt whose output_ref keeps only the file name (no personal folders)."""
    cleaned = dict(receipt)
    if cleaned.get('output_ref'):
        cleaned['output_ref'] = Path(cleaned['output_ref']).name
    return cleaned


def git_out(*args):
    done = subprocess.run(['git', *args], cwd=str(ROOT), capture_output=True, text=True, timeout=10)
    return done.stdout.strip()


try:
    head = git_out('rev-parse', 'HEAD')
    dirty = bool(git_out('status', '--porcelain', '--', 'server'))
except Exception:  # noqa: BLE001
    head, dirty = '', None

final_goal = store.get(agent, goal.id)
report = {
    'commit': head,
    'server_dirty': dirty,
    'user_messages': [first_message, second_message],
    'seconds': {
        'tick1': round(after_first - started, 1),
        'tick2': round(after_second - after_first, 1),
    },
    'work_receipts': [without_local_path(row['receipt']) for row in work],
    'publish_actions': [
        {
            'status': row['status'],
            'path': row['receipt'].get('path'),
            'sha256': row['receipt'].get('sha256'),
        }
        for row in all_actions
        if row['kind'] == 'publish'
    ],
    'assessments': [
        {key: verdict.get(key) for key in ('revision', 'verdict', 'rationale', 'guards')}
        for verdict in store.assessments(agent, goal.id)
    ],
    'wakes_after': [
        {'kind': wake['kind'], 'reason': wake['reason']} for wake in store.wakes(agent, goal.id)
    ],
    'calls_used': final_goal.calls_used,
    'budget_calls': final_goal.budget_calls,
    'notices': notices,
    'final_output': final_text,
}
print('PILOT_REPORT ' + json.dumps(report, ensure_ascii=False)[:2000])
report_path = os.environ.get('NAOTA_RESONANCE_PILOT_OUT')
if report_path:
    Path(report_path).write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8', newline='\n'
    )

if failures:
    print(f'\n{len(failures)} FAIL:', failures)
    sys.exit(1)
print('\nOK')
