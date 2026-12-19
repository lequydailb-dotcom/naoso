"""Resonance A5: ngân sách lượt chia hai vai, đếm số lần thử lại review, lượt dự phòng và hoàn lượt
(thiết kế mục 6 và 5.6; ma trận 15.5, 15.8).

    python tests/run.py resonance_a5_budget -v

Chạy trên kho SQLite thật với engine giả cho hai vai (làm và review) và đồng hồ giả. Mục tiêu được
lập bằng `form_goal` thật, chạy bằng `R.advance` thật; không có model thật nào. Ở mỗi vết, test xem:
trạng thái và lý do chặn, số lượt (maker, reviewer, tổng), số lần engine giả được gọi, trạng thái
hành động, các hàng review (seq, charged) và các lý do đang chờ.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sqlite3
import tempfile
from pathlib import Path

_STATE = Path(tempfile.mkdtemp(prefix='naota-res-a5b-'))
os.environ['NAOTA_STATE_DIR'] = str(_STATE)
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)

import resonance as R  # noqa: E402
import resonance_heartbeat as HB  # noqa: E402
import resonance_store as RS  # noqa: E402
import _resonance_agent as RA  # noqa: E402
import _resonance_team as T  # noqa: E402

failures = []


def check(name, cond, detail=''):
    note = '' if cond or not detail else f'  [{str(detail)[:400]}]'
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        failures.append(name)


REVISED_ONCE = T.GOOD.replace('Xong.', 'Xong, bản sửa theo góp ý.')
REVISED_TWICE = T.GOOD.replace('Xong.', 'Xong, bản sửa lần hai.')
ENGINE_ERROR = {'error': 'engine giả báo lỗi'}
FIRST_BACKOFF = HB.POLICY['ERROR_BACKOFF_S'][0]
THREE_DRAFTS = [T.GOOD, REVISED_ONCE, REVISED_TWICE]


def review_rows(team, goal):
    """Mỗi hàng review rút gọn thành (seq, status, verdict, reason_code, charged)."""
    return [
        (r['seq'], r['status'], r['verdict'], r['reason_code'], r['charged'])
        for r in team.reviews(goal)
    ]


def column(team, goal, index):
    return [row[index] for row in review_rows(team, goal)]


def reason_codes(team, goal):
    return [code for code, _ref in team.reasons(goal)]


def count_in_db(team, sql, goal):
    conn = sqlite3.connect(str(team.store.path))
    return conn.execute(sql, (goal.id,)).fetchone()[0]


def is_state(team, goal, run_state, block_reason):
    return team.st(goal) == {'run_state': run_state, 'block_reason': block_reason}


def scenario(name, work=None, review=None):
    """Một đội mới với kịch bản trả lời cho từng vai, kèm mục tiêu vừa lập."""
    team = T.Team(_STATE, name)
    if work is not None:
        team.work.script = list(work)
    if review is not None:
        team.rev.script = list(review)
    return team, team.create()


def run_to_end(team, goal, n):
    team.run(goal, n=n, step=1)


def reserve_review(team, goal):
    """Giữ chỗ một lượt review theo đường thật (chuẩn bị lần thức rồi pha trước) mà chưa gọi engine.

    Trả về (ctx, hành động review vừa giữ).
    """
    deps = team.deps()
    ctx = R._advance_prepare(goal.id, 'wake', {}, deps, team.clock())
    assert isinstance(ctx, R._WakeCtx) and ctx.mode == 'review', ctx
    prepared = R._review_pre(ctx.goal, ctx, deps, team.clock())
    assert isinstance(prepared, tuple), prepared
    return ctx, prepared[0]


def cancel_before_engine(team, goal):
    ctx, action = reserve_review(team, goal)
    aborted = team.store.abort_action(team.owner, action['id'], team.clock())
    R._finish_wake(ctx, team.deps())
    return aborted


def awaiting_review(name):
    """Đội có bản làm đầu đã đạt (H1) và đang hẹn review."""
    team, goal = scenario(name)
    team.wake(goal)
    return team, goal


# ---- T5, T6: review không đọc được và thử lại ----

team, goal = scenario(
    't5', review=['không phải JSON', '{"verdict": "pass"}', T.verdict('pass', (False,))]
)
run_to_end(team, goal, 20)
check(
    'T5 ba lượt review không đọc được: thử lại hai lần (lần 2 và 3 có tính), rồi blocked/review_unknown; (1, 3, 4)',
    is_state(team, goal, 'blocked', 'review_unknown')
    and team.calls(goal) == (1, 3, 4)
    and column(team, goal, 3) == ['parse_error', 'parse_error', 'inconsistent']
    and team.g(goal).status == 'active',
    (team.st(goal), team.calls(goal), review_rows(team, goal)),
)

team, goal = scenario('t6', review=[ENGINE_ERROR, T.PASS])
run_to_end(team, goal, 20)
first_review = review_rows(team, goal)[0]
check(
    'T6 engine lỗi ở lượt review (engine đã chạy): unknown/engine_error, có tính lượt; lần sau pass; (1, 2, 3)',
    team.g(goal).status == 'succeeded'
    and team.calls(goal) == (1, 2, 3)
    and first_review[3] == 'engine_error'
    and first_review[4] == 1,
    (team.st(goal), review_rows(team, goal)),
)

# ---- T7: reviewer hết phần trong khi maker còn ----

team, goal = scenario('t7', work=THREE_DRAFTS, review=['x', 'y', T.CHANGES, T.CHANGES])
run_to_end(team, goal, 30)
check(
    'T7 reviewer tiêu hết 4 lượt: blocked/budget_reviewer, không lấy sang phần maker; (3, 4, 7)',
    is_state(team, goal, 'blocked', 'budget_reviewer')
    and team.calls(goal) == (3, 4, 7)
    and team.rev.queries == 4,
    (team.st(goal), team.calls(goal), review_rows(team, goal)),
)

# ---- T8, T51: maker hết phần trước khi có bản đạt; làn M không đề xuất trên mục tiêu có đội ----

team, goal = scenario('t8', work=[T.BAD])
run_to_end(team, goal, 20)
after_three_tries = (team.st(goal), team.calls(goal))
team.store.add_reason_event(team.owner, goal.id, 'feedback', 'fb:1')
run_to_end(team, goal, 10)
lesson_count = count_in_db(team, 'SELECT COUNT(*) FROM lessons WHERE goal_id=?', goal)
check(
    'T8 bản đầu cùng hai lần thử lại đều chưa đạt: chờ theo luật dự phòng (stalled), (3, 0, 3)',
    after_three_tries == ({'run_state': 'waiting', 'block_reason': 'stalled'}, (3, 0, 3)),
    after_three_tries,
)
check(
    'T8 lượt thứ tư chỉ mở được nhờ tin mới (NEW), vẫn chưa đạt: blocked/budget_maker; (4, 0, 4); bản chưa đạt không đem review',
    is_state(team, goal, 'blocked', 'budget_maker')
    and team.calls(goal) == (4, 0, 4)
    and team.rev.queries == 0,
    (team.st(goal), team.calls(goal)),
)
check(
    'T51 mục tiêu có đội bị bế tắc không đề xuất phép thử làn M (không có bài học)',
    lesson_count == 0,
    lesson_count,
)
experiment_id = team.store.begin_experiment(
    RS.Principal('agent', 'naota', team.brain),
    goal.id,
    team.g(goal).revision,
    'a',
    'b',
    2,
    2,
    {},
    agent=RA.pin(team.store, team.brain, T.MAKER),
)
check(
    'T51 kho từ chối begin_experiment trên mục tiêu có đội: trả None, calls_used giữ nguyên',
    experiment_id is None and team.g(goal).calls_used == 4,
    experiment_id,
)

# ---- T9: trần chung chạm trước khi phần vai hết ----

team, goal = scenario('t9')
team.wake(goal)
os.environ['NAOTA_RESONANCE_CALL_CEILING'] = '1'
team.run(goal, n=4)
ceiling_state, ceiling_calls, ceiling_reviews = team.st(goal), team.calls(goal), team.rev.queries
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
check(
    'T9 trần chung thắng phần của vai: không giữ chỗ review, engine không chạy; lượt giữ nguyên (1, 0, 1)',
    ceiling_calls == (1, 0, 1) and ceiling_reviews == 0 and ceiling_state['run_state'] == 'blocked',
    (ceiling_state, ceiling_calls, ceiling_reviews),
)

# ---- T47 tới T50: các vết V1, V2, V3, V5 ----

team, goal = scenario('t47', work=THREE_DRAFTS, review=[T.CHANGES, T.CHANGES, T.PASS])
run_to_end(team, goal, 30)
check(
    'T47 V1: hai vòng sửa, không có lỗi: succeeded; (3, 3, 6); engine 3 + 3',
    team.g(goal).status == 'succeeded'
    and team.calls(goal) == (3, 3, 6)
    and (team.work.queries, team.rev.queries) == (3, 3),
    (team.st(goal), team.calls(goal)),
)

team, goal = scenario(
    't48', work=[ENGINE_ERROR] + THREE_DRAFTS, review=[T.CHANGES, T.CHANGES, T.PASS]
)
run_to_end(team, goal, 30)
check(
    'T48 V2: maker lỗi một lần; vòng sửa thứ hai dùng lượt CUỐI của maker (FIX): succeeded; (4, 3, 7)',
    team.g(goal).status == 'succeeded' and team.calls(goal) == (4, 3, 7),
    (team.st(goal), team.calls(goal), review_rows(team, goal)),
)

team, goal = scenario(
    't49',
    work=[ENGINE_ERROR, ENGINE_ERROR, T.GOOD, REVISED_ONCE],
    review=[T.CHANGES, T.CHANGES],
)
run_to_end(team, goal, 30)
check(
    'T49 V3: maker lỗi hai lần nên mất một vòng sửa: blocked/budget_maker sau vòng 2; (4, 2, 6)',
    is_state(team, goal, 'blocked', 'budget_maker')
    and team.calls(goal) == (4, 2, 6)
    and team.store.review_rounds(team.owner, goal.id, 1) == 2,
    (team.st(goal), team.calls(goal)),
)

team, goal = scenario('t50', work=THREE_DRAFTS, review=[T.CHANGES, T.CHANGES, ENGINE_ERROR])
run_to_end(team, goal, 30)
check(
    'T50 V5: reviewer chỉ còn 1 lượt lúc unknown: không có review_retry; blocked/review_unknown; (3, 3, 6)',
    is_state(team, goal, 'blocked', 'review_unknown')
    and team.calls(goal) == (3, 3, 6)
    and 'review_retry' not in reason_codes(team, goal),
    (team.st(goal), team.calls(goal), team.reasons(goal)),
)

# ---- T15, T52 (huỷ trước khi engine chạy) và T62 ----

team, goal = awaiting_review('t15')
ctx, action = reserve_review(team, goal)
check(
    'T15 sau khi giữ chỗ review: (1, 1, 2), hàng running, charged=1',
    team.calls(goal) == (1, 1, 2) and review_rows(team, goal) == [(1, 'running', None, '', 1)],
    review_rows(team, goal),
)
aborted = team.store.abort_action(team.owner, action['id'], team.clock())
R._finish_wake(ctx, team.deps())
check(
    'T15 huỷ trước engine: hoàn cả tổng lẫn vai (1, 0, 1); hàng cancelled/not_run, charged=0; review_due chờ lại',
    aborted
    and team.calls(goal) == (1, 0, 1)
    and review_rows(team, goal) == [(1, 'cancelled', None, 'not_run', 0)]
    and 'review_due' in reason_codes(team, goal)
    and team.actions(goal, 'review')[0]['status'] == 'cancelled',
    (review_rows(team, goal), team.reasons(goal)),
)
team.run(goal)
check(
    'T15 lần thức kế: review chạy, pass, succeeded; (1, 1, 2); engine 1 lượt',
    team.g(goal).status == 'succeeded' and team.calls(goal) == (1, 1, 2) and team.rev.queries == 1,
    (team.st(goal), team.calls(goal)),
)

team, goal = awaiting_review('t62')
for _attempt in range(3):
    cancel_before_engine(team, goal)
team.run(goal)
check(
    'T62 huỷ trước engine ba lần rồi pass: trần thử không chặn; seq 1..4; chỉ tính một lần; (1, 1, 2)',
    team.g(goal).status == 'succeeded'
    and column(team, goal, 0) == [1, 2, 3, 4]
    and column(team, goal, 4) == [0, 0, 0, 1]
    and team.calls(goal) == (1, 1, 2)
    and team.rev.queries == 1,
    review_rows(team, goal),
)

# ---- T16, T63: huỷ khi engine có thể đã chạy ----

team, goal = awaiting_review('t16')


def raise_cancelled(engine):
    raise asyncio.CancelledError()


team.rev.hook = raise_cancelled
try:
    team.wake(goal)
    was_cancelled = False
except (asyncio.CancelledError, KeyboardInterrupt):
    was_cancelled = True
team.rev.hook = None
check(
    'T16 huỷ giữa lúc engine chạy: failed/cancelled, KHÔNG hoàn, charged=1; (1, 1, 2); hẹn thử lại theo luật',
    was_cancelled
    and review_rows(team, goal) == [(1, 'failed', 'unknown', 'cancelled', 1)]
    and team.calls(goal) == (1, 1, 2)
    and team.st(goal)['block_reason'] == 'review_retry',
    (was_cancelled, review_rows(team, goal), team.st(goal)),
)
run_to_end(team, goal, 10)
check(
    'T63 lượt có thể đã chạy được tính vào trần thử và ngân sách: lần sau là lần tính 2; succeeded; (1, 2, 3)',
    team.g(goal).status == 'succeeded'
    and column(team, goal, 4) == [1, 1]
    and team.calls(goal) == (1, 2, 3),
    review_rows(team, goal),
)

# ---- T53, T65: không dựng được engine ----

team, goal = awaiting_review('t53')
team.factory_raise = True
team.wake(goal)
pending_reasons = team.store.reasons(team.owner, goal.id)
check(
    'T53/T65 không dựng được engine: hoàn đúng phần reviewer (1, 0, 1); hàng cancelled, charged=0, không còn running',
    team.calls(goal) == (1, 0, 1)
    and review_rows(team, goal) == [(1, 'cancelled', None, 'engine_not_ready', 0)]
    and team.actions(goal, 'review')[0]['status'] == 'cancelled',
    (team.calls(goal), review_rows(team, goal)),
)
recheck_floor = team.clock() + R.REVIEW_ENGINE_RECHECK_S - 1
check(
    'T65 review_due chờ lại; review_recheck hẹn sau một quãng; không hẹn đối soát mồ côi; '
    'blocked/review_engine',
    is_state(team, goal, 'blocked', 'review_engine')
    and {r['code'] for r in pending_reasons} == {'review_due', 'review_recheck'}
    and all(
        float(r['due_at']) >= recheck_floor
        for r in pending_reasons
        if r['code'] == 'review_recheck'
    ),
    [(r['code'], r['due_at']) for r in pending_reasons],
)
team.wake(goal)
check(
    'T65 thức sớm hơn hạn kiểm lại: không dựng engine thêm, không có hàng mới',
    len(review_rows(team, goal)) == 1,
)
team.factory_raise = False
run_to_end(team, goal, 10)
check(
    'T53 tới hạn kiểm lại: review chạy, pass; tổng chỉ tính một lần; (1, 1, 2)',
    team.g(goal).status == 'succeeded'
    and column(team, goal, 4) == [0, 1]
    and team.calls(goal) == (1, 1, 2),
    (team.st(goal), review_rows(team, goal)),
)

# ---- T61: vết V8 ----

team, goal = awaiting_review('t61')
cancel_before_engine(team, goal)  # lần 1: huỷ trước khi engine chạy
team.factory_raise = True
team.wake(goal)  # lần 2: không dựng được engine
team.factory_raise = False
team.rev.script = [ENGINE_ERROR, T.PASS]
team.clock.t += R.REVIEW_ENGINE_RECHECK_S + 1
team.wake(goal)  # lần 3: engine chạy và trả unknown/engine_error
calls_before_retry = team.calls(goal)
retry_reasons = [r for r in team.store.reasons(team.owner, goal.id) if r['code'] == 'review_retry']
check(
    'T61 V8: seq 1..3, charged 0,0,1, n=1; trước lần thử lại reviewer.used = 1; review_retry hẹn đúng '
    'ERROR_BACKOFF_S[0]',
    column(team, goal, 0) == [1, 2, 3]
    and column(team, goal, 4) == [0, 0, 1]
    and calls_before_retry == (1, 1, 2)
    and retry_reasons
    and abs(float(retry_reasons[0]['due_at']) - (team.clock() + FIRST_BACKOFF)) < 2,
    (review_rows(team, goal), calls_before_retry, retry_reasons),
)
run_to_end(team, goal, 10)
check(
    'T61 thử lại đúng luật sau backoff: pass, succeeded; seq 4; (1, 2, 3); engine chạy thật 2 lượt',
    team.g(goal).status == 'succeeded'
    and column(team, goal, 0) == [1, 2, 3, 4]
    and team.calls(goal) == (1, 2, 3)
    and team.rev.queries == 2,
    (review_rows(team, goal), team.calls(goal)),
)

# ---- T64: hoàn lặp lại ----

team, goal = awaiting_review('t64')
ctx, action = reserve_review(team, goal)
first_abort = team.store.abort_action(team.owner, action['id'], team.clock())
second_abort = team.store.abort_action(team.owner, action['id'], team.clock())
release_after = team.store.release_call(team.owner, goal.id, action['id'])
team.reopen()
abort_after_reopen = team.store.abort_action(team.owner, action['id'], team.clock())
R._finish_wake(ctx, team.deps())
outcomes = (first_abort, second_abort, release_after, abort_after_reopen)
check(
    'T64 huỷ hai lần, release sau khi huỷ, mở lại kho rồi huỷ: chỉ lần đầu có hiệu lực; (1, 0, 1); một lý do chờ',
    outcomes == (True, False, False, False)
    and team.calls(goal) == (1, 0, 1)
    and review_rows(team, goal) == [(1, 'cancelled', None, 'not_run', 0)]
    and reason_codes(team, goal).count('review_due') == 1,
    (outcomes, team.calls(goal), team.reasons(goal)),
)

second_team, second_goal = awaiting_review('t64b')
ctx, action = reserve_review(second_team, second_goal)
released = second_team.store.release_call(second_team.owner, second_goal.id, action['id'])
aborted = second_team.store.abort_action(second_team.owner, action['id'], second_team.clock())
R._finish_wake(ctx, second_team.deps())
check(
    'T64 release rồi huỷ cùng một hành động: chỉ trừ một lần',
    (released, aborted) == (True, False) and second_team.calls(second_goal) == (1, 0, 1),
)

# Lượt việc của mục tiêu có đội: release (vì không dựng được engine) rồi huỷ; cờ `refunded` ngăn
# hoàn hai lần.
work_team, work_goal = scenario('t64c')
work_deps = work_team.deps()
work_ctx = R._advance_prepare(work_goal.id, 'wake', {}, work_deps, work_team.clock())
work_action = R._work_pre(work_ctx.goal, work_ctx.last, work_deps, work_team.clock(), work_ctx)[0]
work_outcomes = (
    work_team.store.release_call(work_team.owner, work_goal.id, work_action['id']),
    work_team.store.release_call(work_team.owner, work_goal.id, work_action['id']),
    work_team.store.abort_action(work_team.owner, work_action['id'], work_team.clock()),
)
R._finish_wake(work_ctx, work_deps)
check(
    'T64 lượt việc có đội: release hai lần rồi huỷ, tổng và phần maker chỉ bị trừ một lần (0, 0, 0)',
    work_outcomes == (True, False, True) and work_team.calls(work_goal) == (0, 0, 0),
    (work_outcomes, work_team.calls(work_goal)),
)

# ---- T66: khởi động lại khi review đang chạy, rồi tới hạn action_recovery ----

team, goal = awaiting_review('t66')
reserve_review(team, goal)
team.reopen()
team.clock.t += 700  # khoá vẫn còn, chưa tới hạn đối soát
team.wake(goal)
check(
    'T66 khoá chưa hết hạn: không đối soát, không gọi engine nào',
    team.reviews(goal)[0]['status'] == 'running'
    and team.work.queries == 1
    and team.rev.queries == 0,
)
team.clock.t += 200
team.wake(goal)
work_actions = team.actions(goal, 'work')
check(
    'T66 tới hạn action_recovery: đối soát CHỈ bằng code; không mở lượt work; chưa qua backoff thì chưa review',
    team.reviews(goal)[0]['status'] == 'failed'
    and len(work_actions) == 1
    and team.work.queries == 1
    and team.rev.queries == 0
    and team.st(goal)['block_reason'] == 'review_retry',
    (team.st(goal), len(work_actions)),
)

# ---- T67: kết luận lỗi thời hay lệch thì không tính vòng ----

team, goal = awaiting_review('t67')


def revise_during_first_review(engine):
    if engine.queries != 1:
        return
    current = team.g(goal)
    frame = team.store.get_revision(team.owner, goal.id, current.revision)
    changed = dict(frame, understanding='đổi giữa lúc review')
    team.store.revise(team.owner, goal.id, current.revision, changed, 'sửa')


team.rev.script = [T.CHANGES, T.PASS]
team.rev.hook = revise_during_first_review
team.run(goal, n=12)
stale_review = review_rows(team, goal)[0]
check(
    'T67 needs_changes lỗi thời (revision đổi giữa lúc review): không tính vào k, không sinh review_changes; '
    'bản đang dùng được review riêng',
    team.store.review_rounds(team.owner, goal.id, 1) == 0
    and stale_review[3] == 'stale'
    and stale_review[2] == 'needs_changes'
    and team.g(goal).status == 'succeeded'
    and team.calls(goal) == (1, 2, 3),
    (review_rows(team, goal), team.st(goal)),
)
change_reasons = count_in_db(
    team, "SELECT COUNT(*) FROM wake_reasons WHERE goal_id=? AND code='review_changes'", goal
)
check('T67 không có lý do review_changes nào được tạo', change_reasons == 0, change_reasons)

if failures:
    print(f'\n{len(failures)} FAIL:', failures)
    raise SystemExit(1)
print('\nOK')
