"""Resonance A5: test hồi quy cho ba lỗi P2 của vòng review mã thứ nhất.

    python tests/run.py resonance_a5_code_r1 -v

- R1: lỗi trong pha chuẩn bị, sau bước giữ chỗ và trước lời gọi engine, phải được hoàn đúng hành
  động đó theo đường not-run (lượt tổng và lượt vai, `charged`, lý do chờ) trong cùng một giao
  dịch. Điều này đúng cả khi lỗi đến cùng lúc với huỷ lặp, và khi chính lần hoàn cũng lỗi (khi đó
  đối soát sau lúc hết khoá dựa vào mốc `engine_at`). Đối chứng: lượt đã qua mốc gọi engine vẫn tính.
- R2: nút "Bật lại người review" trên thẻ gửi mã bền của agent; thẻ cũ không bật được agent mới
  trùng slug (409).
- R3: mục tiêu duy trì và bước khám phá có đội cũng phải review bản đã đạt kiểm khách quan rồi mới
  chuyển trạng thái theo mode/stage; lịch định kỳ không review lại cùng bộ ghim.

Dùng kho SQLite thật, `form_goal`, `_gate`, `R.advance` và lịch thật; chỉ engine hai vai là giả.
Request của nút được dựng bằng `teamHtml` và `requestFor` thật (chạy qua node) rồi gửi vào route
FastAPI thật. Không gọi model thật.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sqlite3
import subprocess
import tempfile
import threading
import time
from pathlib import Path

_STATE = Path(tempfile.mkdtemp(prefix='naota-res-a5r1-'))
os.environ['NAOTA_STATE_DIR'] = str(_STATE)
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)

import resonance as R  # noqa: E402
import resonance_heartbeat as HB  # noqa: E402
import resonance_store as RS  # noqa: E402
import _resonance_agent as RA  # noqa: E402
import _resonance_team as T  # noqa: E402

failures = []


def check(name, cond, detail=''):
    note = '' if cond or not detail else f'  [{str(detail)[:500]}]'
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        failures.append(name)


ENGINE_ERROR = {'error': 'engine giả báo lỗi'}
REVISED_ONCE = T.GOOD.replace('Xong.', 'Xong, bản sửa theo góp ý.')
REVISED_TWICE = T.GOOD.replace('Xong.', 'Xong, bản sửa lần hai.')
RECHECK_DELAY = R.REVIEW_ENGINE_RECHECK_S
PREPARE_ERROR_ROW = (1, 'cancelled', None, 'prepare_error', 0)
DAY = 86400


def review_rows(team, goal):
    """Hàng review rút gọn: (seq, status, verdict, reason_code, charged)."""
    return [
        (r['seq'], r['status'], r['verdict'], r['reason_code'], r['charged'])
        for r in team.reviews(goal)
    ]


def pending_codes(team, goal):
    return sorted(r['code'] for r in team.store.reasons(team.owner, goal.id))


def is_state(team, goal, run_state, block_reason):
    return team.st(goal) == {'run_state': run_state, 'block_reason': block_reason}


def awaiting_review(name, **team_options):
    """Đội mới mà lượt làm đầu đã đạt kiểm và đang hẹn review."""
    team = T.Team(_STATE, name, **team_options)
    goal = team.create()
    team.wake(goal)
    return team, goal


def fresh_goal(name, **team_options):
    team = T.Team(_STATE, name, **team_options)
    return team, team.create()


class FailOnce:
    """Thay owner.attr bằng bản ném lỗi ở lần gọi đầu tiên, các lần sau gọi bản gốc."""

    def __init__(self, owner, attr, error=None, before_raise=None):
        self.owner = owner
        self.attr = attr
        self.original = getattr(owner, attr)
        self.error = error
        self.before_raise = before_raise
        self.triggered = 0
        setattr(owner, attr, self._replacement)

    def _replacement(self, *args, **kwargs):
        if self.triggered:
            return self.original(*args, **kwargs)
        self.triggered = 1
        if self.before_raise is not None:
            self.before_raise()
        raise self.error or sqlite3.OperationalError(f'lỗi chèn một lần ở {self.attr}')

    def restore(self):
        setattr(self.owner, self.attr, self.original)


def wake_with_failures(team, goal, *failing):
    """Đánh thức một lần trong khi các điểm lỗi đang cắm, rồi gỡ hết."""
    team.wake(goal)
    for failure in failing:
        failure.restore()


def reopen_after(team, seconds):
    team.reopen()
    team.clock.t += seconds


# ---- R1: lỗi trong pha chuẩn bị của lượt review ----

# R1a: lỗi bình thường ở bước cuối pha chuẩn bị (ghi mốc gọi engine), khi chỗ đã được giữ.
team, goal = awaiting_review('r1a')
mark_failure = FailOnce(team.store, 'mark_engine')
wake_with_failures(team, goal, mark_failure)
review_action = team.actions(goal, 'review')[0]
pending = team.store.reasons(team.owner, goal.id)
check(
    'R1a lỗi sau khi giữ chỗ, trước engine: engine review không chạy; hoàn đúng phần vai (1, 0, 1)',
    mark_failure.triggered == 1 and team.rev.queries == 0 and team.calls(goal) == (1, 0, 1),
    (team.calls(goal), team.rev.queries),
)
check(
    'R1a hàng review cancelled, charged=0, lý do prepare_error; hành động cancelled/not_run, không còn running',
    review_rows(team, goal) == [PREPARE_ERROR_ROW]
    and review_action['status'] == 'cancelled'
    and review_action['receipt'].get('error_code') == 'not_run'
    and review_action['receipt'].get('not_run_reason') == 'prepare_error',
    (review_rows(team, goal), review_action['status'], review_action['receipt']),
)
expected_recheck = team.clock() + RECHECK_DELAY
check(
    'R1a trong cùng giao dịch: review_due chờ lại, gác blocked/review_engine, review_recheck hẹn sau một quãng',
    is_state(team, goal, 'blocked', 'review_engine')
    and {r['code'] for r in pending} == {'review_due', 'review_recheck'}
    and all(
        abs(float(r['due_at']) - expected_recheck) < 2
        for r in pending
        if r['code'] == 'review_recheck'
    ),
    (team.st(goal), [(r['code'], r['due_at']) for r in pending]),
)
work_wakes = [w for w in team.store.wakes(team.owner, goal.id) if w['kind'] == 'work']
check(
    'R1a lịch thật chỉ còn hẹn kiểm lại (lý do vừa trả lại không kéo lịch về quá khứ)',
    len(work_wakes) == 1 and float(work_wakes[0]['due_at']) >= team.clock() + RECHECK_DELAY - 2,
    work_wakes,
)
team.wake(goal)
check(
    'R1a thức sớm hơn hạn kiểm lại: không giữ chỗ lần nữa, engine không chạy',
    len(review_rows(team, goal)) == 1 and team.rev.queries == 0,
)
reopen_after(team, 1200)
team.wake(goal)
check(
    'R1a mở lại kho: lượt chắc chắn chưa chạy không bị biến thành `interrupted` có tính',
    review_rows(team, goal) == [PREPARE_ERROR_ROW] and team.calls(goal) == (1, 0, 1),
    review_rows(team, goal),
)
team.run(goal, n=10, step=1)
check(
    'R1a tới hạn kiểm lại: review chạy, pass, succeeded; chỉ tính một lần (1, 1, 2)',
    team.g(goal).status == 'succeeded'
    and [row[4] for row in review_rows(team, goal)] == [0, 1]
    and team.calls(goal) == (1, 1, 2)
    and team.rev.queries == 1,
    (team.st(goal), review_rows(team, goal), team.calls(goal)),
)

# R1b: lỗi ở một chỗ khác của pha chuẩn bị (đọc mô tả vai reviewer).
team, goal = awaiting_review('r1b')
role_failure = FailOnce(R, '_reviewer_role_text', OSError('đọc file agent lỗi'))
wake_with_failures(team, goal, role_failure)
check(
    'R1b lỗi khi đọc vai reviewer: cùng đường hoàn (1, 0, 1), hàng cancelled/prepare_error charged=0',
    role_failure.triggered == 1
    and team.calls(goal) == (1, 0, 1)
    and review_rows(team, goal) == [PREPARE_ERROR_ROW]
    and team.rev.queries == 0,
    (team.calls(goal), review_rows(team, goal)),
)

# R1c: lỗi cùng lúc với huỷ lặp. Pha chuẩn bị đang chạy ở luồng phụ (dừng trong mốc engine rồi ném
# lỗi) trong khi lần thức bị huỷ hai lần. Lease chỉ được nhả sau khi pha đó xử lý xong (đã hoàn).
team, goal = awaiting_review('r1c')
inside_prepare = threading.Event()
let_it_fail = threading.Event()


def pause_then_fail():
    inside_prepare.set()
    let_it_fail.wait(5)


slow_failure = FailOnce(team.store, 'mark_engine', before_raise=pause_then_fail)
rows_when_released = []
real_release_lease = team.store.release_lease


def recording_release(principal, goal_id, owner):
    rows_when_released.append(review_rows(team, goal))
    return real_release_lease(principal, goal_id, owner)


team.store.release_lease = recording_release


async def cancel_twice():
    advancing = asyncio.ensure_future(R.advance(goal.id, {'kind': 'wake'}, team.deps()))
    while not inside_prepare.is_set():
        await asyncio.sleep(0.005)
    for _round in range(2):
        advancing.cancel()
        await asyncio.sleep(0.01)
    let_it_fail.set()
    try:
        await advancing
        return False
    except asyncio.CancelledError:
        return True


was_cancelled = asyncio.run(cancel_twice())
slow_failure.restore()
team.store.release_lease = real_release_lease
lease_row = (
    sqlite3.connect(str(_STATE / 'r1c.sqlite3'))
    .execute('SELECT lease_owner FROM goals WHERE id=?', (goal.id,))
    .fetchone()
)
lease_owner = lease_row[0]
check(
    'R1c lỗi kèm huỷ lặp: lời huỷ vẫn được ném ra; hoàn đúng một lần (1, 0, 1); hàng cancelled charged=0',
    was_cancelled
    and team.calls(goal) == (1, 0, 1)
    and review_rows(team, goal) == [PREPARE_ERROR_ROW]
    and team.rev.queries == 0,
    (was_cancelled, team.calls(goal), review_rows(team, goal)),
)
check(
    'R1c lease chỉ được nhả sau khi pha đang chạy đã hoàn xong; lease đã nhả',
    rows_when_released and rows_when_released[-1] == [PREPARE_ERROR_ROW] and lease_owner is None,
    (rows_when_released, lease_owner),
)

# R1d: lần hoàn cũng lỗi. Hành động vẫn `running` nhưng chưa có mốc `engine_at`; đối soát sau khi
# hết khoá phải hoàn đúng (không `interrupted`, không tính lần), rồi review chạy như thường.
team, goal = awaiting_review('r1d')
mark_failure = FailOnce(team.store, 'mark_engine')
abort_failure = FailOnce(team.store, 'abort_action', sqlite3.OperationalError('hoàn cũng lỗi'))
wake_with_failures(team, goal, mark_failure, abort_failure)
review_action = team.actions(goal, 'review')[0]
check(
    'R1d lần hoàn cũng lỗi: engine không chạy; hành động còn running và CHƯA có mốc engine_at (dấu để đối soát)',
    mark_failure.triggered == 1
    and abort_failure.triggered == 1
    and team.rev.queries == 0
    and review_action['status'] == 'running'
    and review_action['intent'].get('engine_mark') == 1
    and not review_action['intent'].get('engine_at'),
    review_action,
)
reopen_after(team, 3600)
team.wake(goal)
first_review = team.reviews(goal)[0]
check(
    'R1d đối soát sau khi hết khoá: hàng đầu cancelled/prepare_error charged=0 (không interrupted); lượt reviewer '
    'bằng đúng số lần engine chạy',
    (first_review['status'], first_review['reason_code'], first_review['charged'])
    == ('cancelled', 'prepare_error', 0)
    and all(r['reason_code'] != 'interrupted' for r in team.reviews(goal))
    and team.calls(goal)[1] == team.rev.queries,
    (review_rows(team, goal), team.calls(goal), team.rev.queries),
)
team.run(goal, n=10, step=1)
check(
    'R1d sau đó review chạy, pass, succeeded; (1, 1, 2)',
    team.g(goal).status == 'succeeded' and team.calls(goal) == (1, 1, 2) and team.rev.queries == 1,
    (team.st(goal), review_rows(team, goal)),
)

# R1e đối chứng: tiến trình chết sau mốc gọi engine (engine có thể đã chạy) thì vẫn tính lượt và lần.
team, goal = awaiting_review('r1e')
deps = team.deps()
ctx = R._advance_prepare(goal.id, 'wake', {}, deps, team.clock())
prepared = R._review_pre(ctx.goal, ctx, deps, team.clock())
review_action = team.store.get_action(team.owner, prepared[0]['id'])
check(
    'R1e pha chuẩn bị xong: mốc engine_at đã ghi, mục tiêu đang running',
    bool(review_action['intent'].get('engine_at')) and team.st(goal)['run_state'] == 'running',
    (review_action['intent'], team.st(goal)),
)
reopen_after(team, 3600)
team.wake(goal)
check(
    'R1e chết sau mốc gọi engine: đối soát ghi failed/interrupted charged=1; lượt reviewer vẫn tính',
    review_rows(team, goal)[0] == (1, 'failed', 'unknown', 'interrupted', 1)
    and team.calls(goal)[1] >= 1,
    (review_rows(team, goal), team.calls(goal)),
)

# R1f: hành động kiểu CŨ (chưa có giao thức mốc) còn dở thì vẫn theo luật đối soát cũ (coi là có thể
# đã chạy).
team, goal = fresh_goal('r1f', pair=False)
held_intent = R._agent_intent(team.store.get(team.owner, goal.id), team.deps())
legacy_action = team.store.begin_action(
    team.owner,
    goal.id,
    goal.revision,
    'work',
    lease_until=team.clock() + 5,
    now=team.clock(),
    intent={'prompt_kind': 'work', **held_intent},
)
# Giả một hàng do bản cũ ghi: bỏ cờ engine_mark khỏi intent.
with sqlite3.connect(str(_STATE / 'r1f.sqlite3')) as conn:
    stored = conn.execute(
        'SELECT intent_json FROM actions WHERE id=?', (legacy_action['id'],)
    ).fetchone()
    intent = json.loads(stored[0])
    intent.pop('engine_mark', None)
    conn.execute(
        'UPDATE actions SET intent_json=? WHERE id=?', (json.dumps(intent), legacy_action['id'])
    )
reopen_after(team, 3600)
team.wake(goal)
reconciled = team.store.get_action(team.owner, legacy_action['id'])
check(
    'R1f hành động cũ không có mốc: đối soát vẫn ghi interrupted (không coi mọi lượt gián đoạn là chưa gọi)',
    reconciled['status'] == 'failed' and reconciled['receipt'].get('error_code') == 'interrupted',
    reconciled,
)

# ---- R1: lỗi trong pha chuẩn bị của lượt VIỆC (vai làm) ----

team, goal = fresh_goal('r1w')
mark_failure = FailOnce(team.store, 'mark_engine')
wake_with_failures(team, goal, mark_failure)
work_action = team.actions(goal, 'work')[0]
check(
    'R1w lỗi sau khi giữ chỗ lượt việc: engine làm không chạy; lượt maker và tổng được hoàn (0, 0, 0)',
    mark_failure.triggered == 1
    and team.work.queries == 0
    and team.calls(goal) == (0, 0, 0)
    and work_action['status'] == 'cancelled'
    and work_action['receipt'].get('not_run_reason') == 'prepare_error',
    (team.calls(goal), work_action['status'], work_action['receipt']),
)
check(
    'R1w lý do bước đầu chờ lại; gác blocked/prepare_error kèm hẹn prepare_recheck',
    is_state(team, goal, 'blocked', 'prepare_error')
    and 'prepare_recheck' in pending_codes(team, goal)
    and 'created' in pending_codes(team, goal),
    (team.st(goal), pending_codes(team, goal)),
)
team.wake(goal)
check(
    'R1w thức trước hạn: không giữ chỗ lại',
    len(team.actions(goal, 'work')) == 1 and team.work.queries == 0,
)
team.run(goal, n=12, step=1)
check(
    'R1w tới hạn kiểm lại: làm, review, succeeded; (1, 1, 2)',
    team.g(goal).status == 'succeeded' and team.calls(goal) == (1, 1, 2) and team.work.queries == 1,
    (team.st(goal), team.calls(goal)),
)

team, goal = fresh_goal('r1wn')
wake_with_failures(team, goal, FailOnce(team.store, 'mark_engine'))
team.store.add_reason_event(team.owner, goal.id, 'feedback', 'fb:r1wn')
team.wake(goal)
check(
    'R1w người dùng nhắn tin mới trong lúc chờ kiểm lại: lượt làm vẫn mở ngay, không bị gác',
    team.work.queries == 1 and team.calls(goal)[0] == 1,
    (team.st(goal), team.calls(goal), team.work.queries),
)

team, goal = fresh_goal('r1w2')
wake_with_failures(
    team,
    goal,
    FailOnce(team.store, 'mark_engine'),
    FailOnce(team.store, 'abort_action', sqlite3.OperationalError('hoàn cũng lỗi')),
)
check(
    'R1w2 lượt việc, lần hoàn cũng lỗi: hành động running chưa có mốc; lượt vẫn đang giữ (1, 0, 1)',
    team.actions(goal, 'work')[0]['status'] == 'running'
    and team.calls(goal) == (1, 0, 1)
    and team.work.queries == 0,
)
reopen_after(team, 3600)
team.wake(goal)
first_work = team.actions(goal, 'work')[0]
interrupted_log = [
    e for e in team.store.wake_log(team.owner, goal.id) if e.get('error_code') == 'interrupted'
]
check(
    'R1w2 đối soát: lượt việc chưa tới mốc được hoàn (not_run/prepare_error), không ghi lượt lỗi interrupted',
    first_work['status'] == 'cancelled'
    and first_work['receipt'].get('not_run_reason') == 'prepare_error'
    and not interrupted_log,
    first_work,
)
team.run(goal, n=12, step=1)
check(
    'R1w2 sau đó làm, review, succeeded; lượt maker bằng đúng số lần engine làm chạy',
    team.g(goal).status == 'succeeded'
    and team.calls(goal)[0] == team.work.queries == 1
    and team.calls(goal) == (1, 1, 2),
    (team.st(goal), team.calls(goal), team.work.queries),
)

# ---- R2: nút Bật lại người review ghim mã bền ----
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import resonance_api as API  # noqa: E402

# Dựng HTML thẻ bằng teamHtml thật, tìm nút reviewer_enable, đọc các data-* của nó rồi hỏi
# requestFor xem nút sẽ gửi request nào. Không có nút thì in null.
BUTTON_REQUEST_JS = """const ui = require(process.argv[1]);
const card = JSON.parse(process.argv[2]);
const button = ui.teamHtml(card).match(/<button[^>]*data-act="reviewer_enable"[^>]*>/);
if (!button) { console.log("null"); process.exit(0); }
const data = {};
for (const attr of button[0].matchAll(/data-([a-z-]+)="([^"]*)"/g)) data[attr[1]] = attr[2];
console.log(JSON.stringify(ui.requestFor('reviewer_enable', card, '', data, 't')));"""
CARD_SCRIPT = Path(ROOT) / 'dashboard' / 'chat-resonance.js'


def button_request(team, goal):
    """Request mà nút trên thẻ đang hiện sẽ gửi, lấy từ goal view, teamHtml và requestFor thật."""
    card = R.goal_view(team.store, team.owner, goal.id, team.brain)
    command = [
        'node',
        '-e',
        BUTTON_REQUEST_JS,
        str(CARD_SCRIPT),
        json.dumps(card, ensure_ascii=False),
    ]
    return json.loads(subprocess.check_output(command, text=True, encoding='utf-8'))


def api_client(team):
    app = FastAPI()
    deps = API.ResonanceApiDeps(
        store=lambda: team.store,
        brain_key=lambda b: team.brain,
        engine_factory=lambda s, tag: (None, {}),
        session_store=lambda: None,
        agent_file=lambda root, slug: Path(root) / 'agents' / f'{slug}.md',
    )
    for register in (API.register, API.register_agents, API.register_a5):
        register(app, deps)
    return TestClient(app)


def ledger_snapshot(team, goal):
    """Sổ vai, số vòng review, tổng lượt và mã reviewer đang ghim của mục tiêu."""
    team_row = team.team(goal)
    current = team.g(goal)
    return (
        json.dumps(team_row['calls'], sort_keys=True),
        team.store.review_rounds(team.owner, goal.id, current.revision),
        current.calls_used,
        team_row['reviewer_agent_key'],
    )


def reviewer_switched_off(name):
    """Đội đang chờ review mà người review bị tắt; trả đội, mục tiêu và mã reviewer đang ghim."""
    team, goal = awaiting_review(name)
    RA.disable(team.store, team.brain, T.REVIEWER)
    team.wake(goal)
    return team, goal, team.reviewer['agent_key']


def goal_id_in(response):
    return (response.json().get('goal') or {}).get('goal_id')


def raises(error_type, call):
    try:
        call()
    except error_type:
        return True
    return False


# Kho tên "resonance" vì route đọc kho mặc định nằm trong NAOTA_STATE_DIR.
team, goal, pinned_key = reviewer_switched_off('resonance')
request = button_request(team, goal)
check(
    'R2 thẻ cũ: nút gửi mã bền của reviewer đang hiện tới route của thẻ',
    request
    and request['url'] == f'/goals/{goal.id}/reviewer/enable'
    and request['body'].get('agent_key') == pinned_key,
    request,
)
team.store.agent_retire(team.owner, T.REVIEWER)
replacement = RA.enable(team.store, team.brain, T.REVIEWER)
RA.disable(team.store, team.brain, T.REVIEWER)
before = ledger_snapshot(team, goal)
client = api_client(team)
response = client.post(request['url'], json=request['body'])
check(
    'R2 thẻ cũ gặp agent mới cùng slug: 409, agent mới KHÔNG bật, mục tiêu vẫn ghim mã cũ; trả trạng thái mới',
    response.status_code == 409
    and not team.ag(T.REVIEWER)['enabled']
    and replacement['agent_key'] != pinned_key
    and team.team(goal)['reviewer_agent_key'] == pinned_key
    and goal_id_in(response) == goal.id,
    (response.status_code, response.json().get('error'), team.ag(T.REVIEWER)),
)
check(
    'R2 trả 409 thì sổ vai, số vòng và tổng lượt không đổi',
    ledger_snapshot(team, goal) == before,
    (before, ledger_snapshot(team, goal)),
)
response = client.post('/resonance/agents/toggle', json={'slug': T.REVIEWER, 'enabled': True})
check(
    'R2 nút bật thường ở trang trợ lý giữ hành vi cũ: bật agent hiện hành của slug',
    response.status_code == 200
    and team.ag(T.REVIEWER)['enabled']
    and team.ag(T.REVIEWER)['agent_key'] == replacement['agent_key'],
    (response.status_code, response.json()),
)

# Ca hợp lệ: request thật của thẻ tới route thật (vẫn kho "resonance", brain khác).
team, goal, pinned_key = reviewer_switched_off('resonance')
request = button_request(team, goal)
before = ledger_snapshot(team, goal)
response = api_client(team).post(request['url'], json=request['body'])
check(
    'R2 qua route, cùng mã A: 200, bật lại đúng mã đó, lượt, vòng và ghim không đổi; trả goal view mới',
    response.status_code == 200
    and response.json()['agent']['agent_key'] == pinned_key
    and team.ag(T.REVIEWER)['agent_key'] == pinned_key
    and team.ag(T.REVIEWER)['enabled']
    and ledger_snapshot(team, goal) == before
    and goal_id_in(response) == goal.id,
    (response.status_code, response.json(), before, ledger_snapshot(team, goal)),
)
response = api_client(team).post(request['url'], json=request['body'])
check(
    'R2 bấm thêm lần nữa: 200, version không tăng thêm',
    response.status_code == 200
    and response.json()['agent']['config_version'] == team.ag(T.REVIEWER)['config_version'],
)

team, goal, pinned_key = reviewer_switched_off('r2ok')
request = button_request(team, goal)
before = ledger_snapshot(team, goal)
state_before = team.st(goal)
enabled_agent = team.store.team_reviewer_enable(team.owner, goal.id, request['body']['agent_key'])
check(
    'R2 cùng mã A: host bật lại đúng agent_key đó, lượt, vòng và ghim không đổi',
    state_before['block_reason'] == 'reviewer_off'
    and enabled_agent['agent_key'] == pinned_key
    and enabled_agent['enabled']
    and ledger_snapshot(team, goal) == before,
    (state_before, enabled_agent, before, ledger_snapshot(team, goal)),
)
team.store.wake_agent_goals(team.brain, pinned_key)
team.run(goal, n=10, step=1)
check(
    'R2 sau khi bật lại: review chạy, pass, succeeded; (1, 1, 2)',
    team.g(goal).status == 'succeeded' and team.calls(goal) == (1, 1, 2),
    (team.st(goal), team.calls(goal)),
)

team, goal, _pinned = reviewer_switched_off('r2d')
request = button_request(team, goal)
team.store.team_detach(team.owner, goal.id)
card_key = request['body']['agent_key']
refused = raises(
    RS.ConflictError, lambda: team.store.team_reviewer_enable(team.owner, goal.id, card_key)
)
check(
    'R2 đội đã bị bỏ: nút từ thẻ cũ bị từ chối, không ai được bật',
    refused and not team.ag(T.REVIEWER)['enabled'],
)
maker_key = team.maker['agent_key']
refused = raises(
    RS.ConflictError, lambda: team.store.team_reviewer_enable(team.owner, goal.id, maker_key)
)
check('R2 mã không phải reviewer của đội (như mã người làm): bị từ chối', refused)
agent_principal = RS.Principal('agent', maker_key, team.brain)
refused = raises(
    Exception, lambda: team.store.team_reviewer_enable(agent_principal, goal.id, card_key)
)
check('R2 chỉ chủ dự án gọi được (agent không tự bật người review)', refused)


# ---- R3: duy trì và khám phá cũng review bản đã đạt ----
def team_with_mode(name, mode, stage):
    """Đội mà mọi đề xuất mục tiêu mang mode và stage cho trước."""
    team = T.Team(_STATE, name)
    base_proposal = team.proposal

    def proposal(human=False, path=T.DELIV):
        return dict(base_proposal(human, path), mode=mode, stage=stage)

    team.proposal = proposal
    return team


def pending_outbox(team, goal, kind):
    return [
        item
        for item in team.store.outbox_pending(500)
        if item['goal_id'] == goal.id and item['kind'] == kind
    ]


PASSED_ONCE = [(1, 'done', 'pass', '', 1)]

team = team_with_mode('r3m', 'maintain', 'delivery')
goal = team.create()
team.wake(goal)
check(
    'R3 duy trì: lượt làm đạt kiểm xong CHƯA báo cập nhật, đang chờ review (review_pending)',
    team.st(goal)['block_reason'] == 'review_pending'
    and not pending_outbox(team, goal, 'goal.maintained'),
    (team.st(goal),),
)
team.run(goal, n=10, step=1)
check(
    'R3 duy trì: review pass; mục tiêu vẫn active/healthy; (1, 1, 2); báo cập nhật đúng một lần sau pass',
    team.g(goal).status == 'active'
    and is_state(team, goal, 'waiting', 'healthy')
    and team.calls(goal) == (1, 1, 2)
    and review_rows(team, goal) == PASSED_ONCE
    and len(pending_outbox(team, goal, 'goal.maintained')) == 1,
    (team.g(goal).status, team.st(goal), team.calls(goal), review_rows(team, goal)),
)
for _week in range(4):
    team.run(goal, n=6, step=1)
    team.clock.t += 7 * DAY
team.run(goal, n=6, step=1)
check(
    'R3 duy trì: nhiều nhịp kiểm định kỳ trên cùng bộ ghim không review lại, không thêm lượt model',
    team.rev.queries == 1
    and len(review_rows(team, goal)) == 1
    and team.calls(goal) == (1, 1, 2)
    and team.g(goal).status == 'active',
    (team.rev.queries, review_rows(team, goal), team.calls(goal), team.st(goal)),
)
team.target().write_text(T.GOOD + '\nSửa tay.\n', encoding='utf-8', newline='\n')
team.clock.t += 7 * DAY
team.run(goal, n=6, step=1)
check(
    'R3 duy trì, file bị sửa tay sau pass: chờ source_drift, không gọi model, không ghi đè (phương án A)',
    team.st(goal)['block_reason'] == 'source_drift'
    and team.calls(goal) == (1, 1, 2)
    and team.target().read_text(encoding='utf-8').endswith('Sửa tay.\n'),
    (team.st(goal), team.calls(goal)),
)

team = team_with_mode('r3d', 'achieve', 'discovery')
goal = team.create()
team.run(goal, n=10, step=1)
check(
    'R3 khám phá: review pass rồi mới waiting/discovery_done; mục tiêu vẫn active; (1, 1, 2); báo xong bước khám phá',
    team.g(goal).status == 'active'
    and is_state(team, goal, 'waiting', 'discovery_done')
    and team.calls(goal) == (1, 1, 2)
    and review_rows(team, goal) == PASSED_ONCE
    and len(pending_outbox(team, goal, 'goal.discovery_done')) == 1,
    (team.st(goal), team.calls(goal), review_rows(team, goal)),
)

team = team_with_mode('r3dc', 'achieve', 'discovery')
team.rev.script = [T.CHANGES, T.PASS]
team.work.script = [T.GOOD, REVISED_ONCE]
goal = team.create()
team.run(goal, n=12, step=1)
check(
    'R3 khám phá cần sửa: vòng 1 sửa theo góp ý, pass, discovery_done; (2, 2, 4)',
    team.st(goal)['block_reason'] == 'discovery_done'
    and team.calls(goal) == (2, 2, 4)
    and [row[2] for row in review_rows(team, goal)] == ['needs_changes', 'pass']
    and 'góp ý' in team.work.prompts[1].lower(),
    (team.st(goal), team.calls(goal), review_rows(team, goal)),
)

team = team_with_mode('r3mc', 'maintain', 'delivery')
team.rev.script = [T.CHANGES, T.CHANGES, T.CHANGES]
team.work.script = [T.GOOD, REVISED_ONCE, REVISED_TWICE]
goal = team.create()
team.run(goal, n=16, step=1)
check(
    'R3 duy trì cần sửa ba lần: hai vòng sửa rồi blocked/review_rounds; (3, 3, 6); không báo cập nhật',
    is_state(team, goal, 'blocked', 'review_rounds')
    and team.calls(goal) == (3, 3, 6)
    and not pending_outbox(team, goal, 'goal.maintained'),
    (team.st(goal), team.calls(goal), review_rows(team, goal)),
)

team = team_with_mode('r3mu', 'maintain', 'delivery')
team.rev.script = [ENGINE_ERROR]
goal = team.create()
team.run(goal, n=20, step=1)
charged_total = sum(row[4] for row in review_rows(team, goal))
check(
    'R3 duy trì, review không đọc được: thử lại theo luật rồi blocked/review_unknown; lượt reviewer nằm trong phần vai',
    team.st(goal)['block_reason'] == 'review_unknown'
    and 1 <= team.calls(goal)[1] <= 4
    and team.g(goal).calls_used <= 8
    and charged_total <= HB.REVIEW_MAX_CHARGED,
    (team.st(goal), team.calls(goal), review_rows(team, goal)),
)

team = team_with_mode('r3mo', 'maintain', 'delivery')
goal = team.create()
RA.disable(team.store, team.brain, T.REVIEWER)
team.run(goal, n=10, step=1)
check(
    'R3 duy trì, người review tắt: blocked/reviewer_off, 0 lượt model, không báo cập nhật',
    team.st(goal)['block_reason'] == 'reviewer_off'
    and team.calls(goal) == (0, 0, 0)
    and not pending_outbox(team, goal, 'goal.maintained'),
    (team.st(goal), team.calls(goal)),
)

team = team_with_mode('r3a', 'achieve', 'delivery')
goal = team.create()
team.run(goal, n=10, step=1)
check(
    'R3 đối chứng achieve/delivery không đổi: succeeded; (1, 1, 2)',
    team.g(goal).status == 'succeeded' and team.calls(goal) == (1, 1, 2),
)

print(f'\n{len(failures)} FAIL: {failures}' if failures else '\nOK')
raise SystemExit(1 if failures else 0)
