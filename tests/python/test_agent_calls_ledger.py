"""T2: the shared call ledger `agent_calls`, the server ceiling for team turns and the life cycle of
wake reasons.

    python tests/run.py agent_calls -v

Design: team-adaptive sections 3.1 to 3.4 and 9.1. A real store on temporary SQLite and the real
team runner with a FAKE engine (no model is ever called). Cases:
- a partial unique index per `reason_ref`; retry after refunded / interrupted / error;
- the ceiling is counted in one place and never twice (counted = 0, refunded), 20% reserve;
- a ceiling of N right at the edge; threads and two separate store connections cannot exceed it;
- a team turn reserves its slot BEFORE the engine; a full ceiling refunds the turn;
- upgrade history, wake-reason claiming and release."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
import threading
import time
from contextlib import closing
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-agent-calls-')
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
TEMP = Path(tempfile.mkdtemp(prefix='naota-agent-calls-w-'))

import agent_ledger as ledger_mod  # noqa: E402
import resonance_store as store_mod  # noqa: E402
import sessions  # noqa: E402
import task_store  # noqa: E402
import team_runner as TR  # noqa: E402
import team_store  # noqa: E402

fails = []


def record(name, passed, detail=''):
    print(
        ('ok   ' if passed else 'FAIL ')
        + name
        + (f'  {str(detail)[:400]}' if detail and not passed else '')
    )
    if not passed:
        fails.append(name)


def ceiling(n):
    if n is None:
        os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
    else:
        os.environ['NAOTA_RESONANCE_CALL_CEILING'] = str(n)


_n = [0]


def fresh_ledger(label):
    _n[0] += 1
    work_dir = TEMP / f'{_n[0]:02d}-{label}'
    work_dir.mkdir()
    return work_dir, store_mod.GoalStore(work_dir / 'resonance.sqlite3')


def run(coro):
    return asyncio.run(coro)


# Section 1: the unique index is partial per reason_ref, and a ref can be retried after a call was
# refunded, interrupted or ended in error.
ceiling(None)
work_dir, core_store = fresh_ledger('unique')
call_ledger = ledger_mod.CallLedger(core_store)
c1 = call_ledger.reserve(purpose='reaction_review', reason_ref='wr:1', agent_key='ag_a')
try:
    call_ledger.reserve(purpose='reaction_review', reason_ref='wr:1', agent_key='ag_a')
    dup = False
except ledger_mod.ReasonBusy:
    dup = True
record('một lý do chỉ một lượt đang chạy: lượt thứ hai bị chặn', dup)
call_ledger.mark_engine(c1, 'fake', 'm')
call_ledger.settle(c1, 'ok')
try:
    call_ledger.reserve(purpose='reaction_review', reason_ref='wr:1')
    dup_ok = False
except ledger_mod.ReasonBusy:
    dup_ok = True
record('lượt đã ok vẫn giữ khoá của lý do', dup_ok)
for st in ('refunded', 'interrupted', 'error'):
    ref = f'wr:{st}'
    a = call_ledger.reserve(purpose='review', reason_ref=ref)
    if st == 'refunded':
        call_ledger.refund(a)
    else:
        call_ledger.mark_engine(a)
        call_ledger.settle(a, st)
    b = call_ledger.reserve(purpose='review', reason_ref=ref)
    record(
        f'thử lại sau {st}: được, attempt + 1',
        b and call_ledger.get(b)['attempt'] == 2 and call_ledger.get(a)['attempt'] == 1,
        call_ledger.rows(reason_ref=ref),
    )
a = call_ledger.reserve(purpose='review', reason_ref='wr:x')
call_ledger.mark_engine(a)
record(
    'đã qua mốc engine thì không hoàn được',
    call_ledger.refund(a) is False and call_ledger.get(a)['status'] == 'running',
)


# Section 2: the ceiling counts in exactly one place, never twice (a refunded call counts 0).
work_dir, core_store = fresh_ledger('count')
call_ledger = ledger_mod.CallLedger(core_store)
with core_store._Tx(core_store) as c:
    c.execute(
        'INSERT INTO goals(id,brain_id,owner,revision,status,idempotency_key,output_root,budget_calls,calls_used,'
        "created_at,updated_at) VALUES('g1','b','o',1,'active','k','x',10,3,0,0)"
    )
    c.execute(
        "INSERT INTO call_ledger(brain_id,kind,ref,status,created_at,updated_at) VALUES('b','plan','',"
        "'used',0,0)"
    )
    c.execute(
        "INSERT INTO call_ledger(brain_id,kind,ref,status,created_at,updated_at) VALUES('b','plan','',"
        "'released',0,0)"
    )
call_ledger.reserve(
    purpose='goal', reason_ref='goal_call:1', counted=False, mirror_ref='goal_call:1'
)
r1 = call_ledger.reserve(purpose='reply', reason_ref='team_turn:t1', obligation=True)
r2 = call_ledger.reserve(purpose='reply', reason_ref='team_turn:t2', obligation=True)
call_ledger.refund(r2)
r3 = call_ledger.reserve(purpose='scan', reason_ref='scan:1')
call_ledger.mark_engine(r3)
call_ledger.settle(r3, 'error')
record(
    'đếm = goals.calls_used + call_ledger used + agent_calls counted chưa hoàn (3 + 1 + 2)',
    call_ledger.used() == 6,
    call_ledger.used(),
)


# Section 3: a 20% reserve is held back, and a ceiling of N holds exactly at the edge.
work_dir, core_store = fresh_ledger('reserve')
call_ledger = ledger_mod.CallLedger(core_store)
ceiling(10)
got = [call_ledger.reserve(purpose='proactive', reason_ref=f'p:{idx}') for idx in range(10)]
record(
    'tự phát chỉ tới floor(10 * 0.8) = 8',
    sum(1 for claim_result in got if claim_result) == 8 and got[8] is None,
    got,
)
ob = [
    call_ledger.reserve(purpose='reply', reason_ref=f'o:{idx}', obligation=True) for idx in range(5)
]
record(
    'nghĩa vụ dùng được 20% cuối, tới đúng trần 10',
    sum(1 for claim_result in ob if claim_result) == 2 and ob[2] is None,
    ob,
)
record(
    'đầy trần: tự phát vẫn bị chặn',
    call_ledger.reserve(purpose='scan', reason_ref='s:late') is None,
)
record(
    'ceiling_limit(7) cho tự phát = 5',
    store_mod.ceiling_limit(7, False) == 5 and store_mod.ceiling_limit(7, True) == 7,
)
work_dir, core_store = fresh_ledger('boundary')
call_ledger = ledger_mod.CallLedger(core_store)
ceiling(3)
seq = [
    call_ledger.reserve(purpose='reply', reason_ref=f'b:{idx}', obligation=True) for idx in range(4)
]
record('trần N=3: lượt thứ 3 được, lượt thứ 4 bị chặn', all(seq[:3]) and seq[3] is None, seq)
call_ledger.refund(seq[0])
record(
    'hoàn một lượt (chưa gọi model) trả lại đúng một chỗ',
    call_ledger.reserve(purpose='reply', reason_ref='b:again', obligation=True) is not None
    and call_ledger.reserve(purpose='reply', reason_ref='b:again2', obligation=True) is None,
)
ceiling(0)
record(
    'trần 0 chặn hết', call_ledger.reserve(purpose='reply', reason_ref='z', obligation=True) is None
)
ceiling(None)


# Section 4: threads and two separate store connections must not be able to exceed the ceiling.
work_dir, core_store = fresh_ledger('concurrent')
gs2 = store_mod.GoalStore(work_dir / 'resonance.sqlite3')
ceiling(25)
barrier = threading.Barrier(40, timeout=30)
ok_ids, errs = [], []
lock = threading.Lock()


def worker(idx):
    store = core_store if idx % 2 else gs2
    led = ledger_mod.CallLedger(store)
    try:
        barrier.wait()
        claim_result = led.reserve(purpose='reply', reason_ref=f'cc:{idx}', obligation=True)
        with lock:
            if claim_result:
                ok_ids.append(claim_result)
    except Exception as ex:  # noqa: BLE001
        with lock:
            errs.append(repr(ex))


ths = [threading.Thread(target=worker, args=(idx,)) for idx in range(40)]
for thread in ths:
    thread.start()
for thread in ths:
    thread.join(60)
record(
    '40 lượt đồng thời (luồng, hai kết nối): đúng 25 lượt được, không vượt trần',
    len(ok_ids) == 25 and ledger_mod.CallLedger(core_store).used() == 25 and not errs,
    (len(ok_ids), errs[:2]),
)
ceiling(None)


# Section 5: team turns through the real runner with a fake engine (no model call).
class Fake:
    def __init__(self, core_store):
        self.calls, self.seen_rows, self.gs = [], [], core_store

    def engine_for(self, team, key, role):
        async def run_(req):
            self.calls.append(req)
            self.seen_rows.append(
                ledger_mod.CallLedger(self.gs).rows(mirror_ref=f"team_turn:{req['turn_id']}")
            )
            return {'text': f'{key} trả lời', 'tokens_in': 3, 'tokens_out': 4}

        return 'fake', 'fake-model', run_


def world(label, ceiling_obj=None):
    work_dir, core_store = fresh_ledger(label)
    session_store = sessions.SessionStore(db_path=work_dir / 'chat.db')
    task_db = task_store.TaskStore(work_dir / 'kanban.sqlite3')
    team_db = team_store.TeamStore(work_dir / 'team.sqlite3')
    fake_engine = Fake(core_store)
    pub = []
    ceil = ceiling_obj(core_store) if ceiling_obj else ledger_mod.TeamCeiling(core_store)
    runner = TR.TeamRunner(
        teams=team_db,
        tasks=task_db,
        sessions=session_store,
        engine_for=fake_engine.engine_for,
        publish=pub.append,
        agent_info=lambda root, key: {'slug': key, 'name': key.title(), 'system': ''},
        ceiling=ceil,
    )
    tid = team_store.new_team_id()
    sid = session_store.create_session(brain=str(work_dir), channel=f'team:{tid}')
    team_db.create_team(str(work_dir), 'Đội', '', sid, team_id=tid)
    for k in ('lan', 'minh'):
        team_db.add_member(tid, k, k)
    team_db.set_leader(tid, 'lan')
    return core_store, session_store, task_db, team_db, fake_engine, runner, team_db.get(tid)


core_store, session_store, task_db, team_db, fake_engine, runner, team_ctx = world('turn-ok')
ceiling(5)
run(runner.run_replies(runner.submit(team_ctx['team_id'], 'Chào', client_msg_id='m1')))
rows = ledger_mod.CallLedger(core_store).rows()
record('lượt nhóm: engine được gọi một lần', len(fake_engine.calls) == 1)
record(
    'lượt nhóm giữ chỗ dòng sổ TRƯỚC engine (lúc engine chạy đã có dòng running, counted = 1)',
    fake_engine.seen_rows
    and len(fake_engine.seen_rows[0]) == 1
    and fake_engine.seen_rows[0][0]['status'] == 'running'
    and fake_engine.seen_rows[0][0]['counted'] == 1
    and fake_engine.seen_rows[0][0]['obligation'] == 1,
    fake_engine.seen_rows,
)
turn = team_db.turns(team_ctx['team_id'])[0]
record(
    'dòng sổ chốt ok theo lượt nhóm, kèm token',
    len(rows) == 1
    and rows[0]['status'] == 'ok'
    and rows[0]['mirror_ref'] == f"team_turn:{turn['turn_id']}"
    and rows[0]['tokens_out'] == 4,
    rows,
)


# Full ceiling: the team turn is refunded, its cap is server_ceiling and the engine is never called.
core_store, session_store, task_db, team_db, fake_engine, runner, team_ctx = world('turn-cap')
ceiling(2)
call_ledger = ledger_mod.CallLedger(core_store)
call_ledger.reserve(purpose='reply', reason_ref='x1', obligation=True)
call_ledger.reserve(purpose='reply', reason_ref='x2', obligation=True)
sub = runner.submit(team_ctx['team_id'], 'Chào', client_msg_id='m1')
run(runner.run_replies(sub))
replies = team_db.replies_of(team_ctx['team_id'], sub['message_id'])
record('trần đầy: không gọi engine', fake_engine.calls == [])
record(
    'trần đầy: lượt nhóm vừa giữ được hoàn',
    [thread['status'] for thread in team_db.turns(team_ctx['team_id'])] == ['refunded'],
    team_db.turns(team_ctx['team_id']),
)
record(
    'trần đầy: kết cục lỗi lý do server_ceiling, chi tiết cap',
    replies
    and replies[0]['status'] == 'error'
    and replies[0]['reason'] == 'server_ceiling'
    and replies[0]['detail'] == 'server_ceiling',
    replies,
)
record('trần đầy: không thêm dòng sổ nào', call_ledger.used() == 2 and len(call_ledger.rows()) == 2)
turn_out = run(runner._turn(team_ctx, 'lan', 'leader_reply', 'x'))
record(
    '_turn trả {status: cap, cap: server_ceiling}',
    turn_out == {'status': 'cap', 'cap': 'server_ceiling'},
    turn_out,
)


# A work step is blocked by server_ceiling the same way.
core_store, session_store, task_db, team_db, fake_engine, runner, team_ctx = world('step-cap')
ceiling(0)
job = runner.submit(team_ctx['team_id'], 'Việc', as_job=True, client_msg_id='j1')
run(runner.dispatch_once(wait=True))
task = task_db.get_task(job['task_id'])
record(
    'bước việc gặp trần chung: việc chặn kind server_ceiling, không gọi engine',
    task['status'] == 'team_blocked'
    and task['block_kind'] == 'server_ceiling'
    and fake_engine.calls == [],
    task,
)
record(
    'bước về hàng chờ (Tiếp tục chạy lại được sau khi nâng trần)',
    any(src_row['status'] == 'queued' for src_row in team_db.steps(job['task_id'])),
    team_db.steps(job['task_id']),
)
ceiling(None)


# A failure of the shared store while settling must not break the team turn.
class BadSettle(ledger_mod.TeamCeiling):
    def settle(self, *a, **k):
        raise RuntimeError('kho chung hỏng')

    def mark(self, *a, **k):
        raise RuntimeError('kho chung hỏng')


core_store, session_store, task_db, team_db, fake_engine, runner, team_ctx = world(
    'bad-settle', BadSettle
)
sub = runner.submit(team_ctx['team_id'], 'Chào', client_msg_id='m1')
run(runner.run_replies(sub))
replies = team_db.replies_of(team_ctx['team_id'], sub['message_id'])
record(
    'lỗi kho chung lúc mốc/chốt: lượt vẫn xong, có tin trả lời',
    replies
    and replies[0]['status'] == 'done'
    and [thread['status'] for thread in team_db.turns(team_ctx['team_id'])] == ['ok'],
    replies,
)
turn_out = runner.ceiling.reconcile(team_db, now=time.time() + ledger_mod.RECONCILE_GRACE_S + 60)
row = ledger_mod.CallLedger(core_store).rows()[0]
record('đối soát sau đó sửa dòng sổ theo lượt nhóm (ok)', row['status'] == 'ok', (turn_out, row))


# The shared store failing at RESERVE time while the server has a ceiling: the turn is refunded and
# the engine is not called.
class BadReserve(ledger_mod.TeamCeiling):
    def reserve(self, *a, **k):
        raise RuntimeError('kho chung khoá')


core_store, session_store, task_db, team_db, fake_engine, runner, team_ctx = world(
    'bad-reserve', BadReserve
)
ceiling(10)
sub = runner.submit(team_ctx['team_id'], 'Chào', client_msg_id='m1')
run(runner.run_replies(sub))
record(
    'kho chung lỗi lúc giữ chỗ (có trần): không gọi engine, lượt nhóm hoàn',
    fake_engine.calls == []
    and [thread['status'] for thread in team_db.turns(team_ctx['team_id'])] == ['refunded'],
)
ceiling(None)
core_store, session_store, task_db, team_db, fake_engine, runner, team_ctx = world(
    'bad-reserve-nocap', BadReserve
)
run(runner.run_replies(runner.submit(team_ctx['team_id'], 'Chào', client_msg_id='m1')))
runner.ceiling.reconcile(team_db, now=time.time() + ledger_mod.RECONCILE_GRACE_S + 60)
record(
    'kho chung lỗi lúc giữ chỗ (không đặt trần): lượt chạy, đối soát dựng lại dòng counted',
    len(fake_engine.calls) == 1
    and [claim_result['status'] for claim_result in ledger_mod.CallLedger(core_store).rows()]
    == ['ok'],
)


# Section 6: reconciliation of missing and surplus mirror rows.
core_store, session_store, task_db, team_db, fake_engine, runner, team_ctx = world('reconcile')
TC = runner.ceiling
call_ledger = ledger_mod.CallLedger(core_store)
t_ref = team_db.reserve_turn(team_ctx['team_id'], None, None, 'lan', 'leader_reply')
TC.reserve(
    {'turn_id': t_ref, 'team_id': team_ctx['team_id'], 'agent_key': 'lan', 'role': 'leader_reply'}
)
team_db.refund_turn(t_ref)
t_miss = team_db.reserve_turn(team_ctx['team_id'], None, None, 'minh', 'member_reply')
team_db.mark_engine(t_miss, 'fake', 'm')
t_done = team_db.reserve_turn(team_ctx['team_id'], None, None, 'lan', 'leader_reply')
TC.reserve(
    {'turn_id': t_done, 'team_id': team_ctx['team_id'], 'agent_key': 'lan', 'role': 'leader_reply'}
)
team_db.mark_engine(t_done, 'fake', 'm')
team_db.settle_turn(t_done, 'error')
t_run = team_db.reserve_turn(team_ctx['team_id'], None, None, 'minh', 'member_reply')
TC.reserve(
    {'turn_id': t_run, 'team_id': team_ctx['team_id'], 'agent_key': 'minh', 'role': 'member_reply'}
)
team_db.mark_engine(t_run, 'fake', 'm')
stale = call_ledger.reserve(purpose='scan', reason_ref='scan:old', now=time.time() - 3600)
stale_e = call_ledger.reserve(purpose='proactive', reason_ref='pro:old', now=time.time() - 3600)
call_ledger.mark_engine(stale_e)
fresh_row = call_ledger.reserve(purpose='scan', reason_ref='scan:new')
rep1 = TC.reconcile(team_db, now=time.time() + ledger_mod.RECONCILE_GRACE_S + 60)


def st_of(tid):
    rows = call_ledger.rows(mirror_ref=f'team_turn:{tid}')
    return [claim_result['status'] for claim_result in rows]


record('dư: lượt nhóm đã hoàn thì dòng sổ refunded', st_of(t_ref) == ['refunded'], st_of(t_ref))
record(
    'thiếu: lượt nhóm đã tới mốc engine thì dựng lại dòng counted',
    st_of(t_miss) == ['running']
    and call_ledger.rows(mirror_ref=f'team_turn:{t_miss}')[0]['counted'] == 1,
    st_of(t_miss),
)
record(
    'lượt nhóm đã chốt thì dòng sổ chốt theo (error, vẫn tính)',
    st_of(t_done) == ['error'],
    st_of(t_done),
)
record('lượt nhóm đang chạy thì dòng sổ running', st_of(t_run) == ['running'], st_of(t_run))
record(
    'dòng tự phát quá 10 phút: chưa mốc engine thì refunded, có mốc thì interrupted',
    call_ledger.get(stale)['status'] == 'refunded'
    and call_ledger.get(stale_e)['status'] == 'interrupted',
    rep1,
)
record(
    'dòng tự phát mới (chưa quá 10 phút) giữ nguyên',
    call_ledger.get(fresh_row)['status'] == 'reserved',
)
rep2 = TC.reconcile(team_db, now=time.time() + ledger_mod.RECONCILE_GRACE_S + 60)
record(
    'đối soát idempotent: lần hai không đổi gì',
    rep2['refunded'] == 0 and rep2['rebuilt'] == 0 and rep2['settled'] == 0 and rep2['marked'] == 0,
    rep2,
)
used_before = call_ledger.used()
team_db.settle_turn(t_miss, 'ok')
TC.reconcile(team_db, now=time.time() + ledger_mod.RECONCILE_GRACE_S + 60)
record(
    'dòng dựng lại chốt theo lượt nhóm, không đếm hai lần',
    st_of(t_miss) == ['ok'] and call_ledger.used() == used_before,
)


# Section 6b: a team turn is not refunded just by age; there is a 120 second grace window (design
# 9.1, corrected after the second T1 review round).
core_store, session_store, task_db, team_db, fake_engine, runner, team_ctx = world('no-age')
TC = runner.ceiling
call_ledger = ledger_mod.CallLedger(core_store)
wait = team_db.reserve_turn(team_ctx['team_id'], None, None, 'lan', 'leader_reply')
TC.reserve(
    {'turn_id': wait, 'team_id': team_ctx['team_id'], 'agent_key': 'lan', 'role': 'leader_reply'},
    now=time.time() - 3000,
)
for startup in (False, True):
    TC.reconcile(team_db, startup=startup, now=time.time() + 4000)
record(
    'lượt nhóm đang chờ khoá bận lâu: dòng sổ KHÔNG bị hoàn theo tuổi (thường và lúc khởi động)',
    [claim_result['status'] for claim_result in call_ledger.rows(mirror_ref=f'team_turn:{wait}')]
    == ['reserved'],
)
step_run = team_db.reserve_turn(team_ctx['team_id'], None, None, 'minh', 'work')
TC.reserve(
    {'turn_id': step_run, 'team_id': team_ctx['team_id'], 'agent_key': 'minh', 'role': 'work'},
    now=time.time() - 3500,
)
team_db.mark_engine(step_run, 'fake', 'm')
TC.mark(step_run, 'fake', 'm')
TC.reconcile(team_db, now=time.time() + 4000)
record(
    'bước đang chạy rất lâu (tới STEP_TIMEOUT_S): dòng sổ giữ running',
    [
        claim_result['status']
        for claim_result in call_ledger.rows(mirror_ref=f'team_turn:{step_run}')
    ]
    == ['running'],
)
young = team_db.reserve_turn(team_ctx['team_id'], None, None, 'lan', 'leader_reply')
TC.reserve(
    {'turn_id': young, 'team_id': team_ctx['team_id'], 'agent_key': 'lan', 'role': 'leader_reply'}
)
team_db.refund_turn(young)
TC.reconcile(team_db)
record(
    'cửa sổ ân hạn: dòng sổ mới hơn 120 giây không bị đụng',
    [claim_result['status'] for claim_result in call_ledger.rows(mirror_ref=f'team_turn:{young}')]
    == ['reserved'],
)
TC.reconcile(team_db, now=time.time() + ledger_mod.RECONCILE_GRACE_S + 5)
record(
    'qua cửa sổ ân hạn: theo lượt nhóm đã hoàn thì refunded',
    [claim_result['status'] for claim_result in call_ledger.rows(mirror_ref=f'team_turn:{young}')]
    == ['refunded'],
)
half = team_db.reserve_turn(team_ctx['team_id'], None, None, 'minh', 'member_reply')
team_db.mark_engine(half, 'fake', 'm')
TC.reconcile(team_db)
record(
    'cửa sổ ân hạn: lượt nhóm mới chưa có dòng sổ không bị dựng lại vội',
    call_ledger.rows(mirror_ref=f'team_turn:{half}') == [],
)
TC.reconcile(team_db, now=time.time() + ledger_mod.RECONCILE_GRACE_S + 5)
record(
    'qua cửa sổ: lượt nhóm đã tới mốc engine mà thiếu dòng sổ thì dựng lại',
    [claim_result['status'] for claim_result in call_ledger.rows(mirror_ref=f'team_turn:{half}')]
    == ['running'],
)
lost = runner._reserve_both(team_ctx, None, None, 'lan', 'leader_reply')
runner._refund_if_unmarked(lost)
record(
    'đường hoàn trước engine (lease_lost lúc chờ khoá, busy_long, lỗi dựng engine): hoàn cả hai kho',
    team_db.turn(lost)['status'] == 'refunded'
    and [
        claim_result['status'] for claim_result in call_ledger.rows(mirror_ref=f'team_turn:{lost}')
    ]
    == ['refunded'],
)


# Section 7: a restart between reserve and settle.
core_store, session_store, task_db, team_db, fake_engine, runner, team_ctx = world('restart')
TC = runner.ceiling
a = team_db.reserve_turn(team_ctx['team_id'], None, None, 'lan', 'leader_reply')
TC.reserve(
    {'turn_id': a, 'team_id': team_ctx['team_id'], 'agent_key': 'lan', 'role': 'leader_reply'}
)
b = team_db.reserve_turn(team_ctx['team_id'], None, None, 'minh', 'member_reply')
TC.reserve(
    {'turn_id': b, 'team_id': team_ctx['team_id'], 'agent_key': 'minh', 'role': 'member_reply'}
)
team_db.mark_engine(b, 'fake', 'm')
TC.mark(b, 'fake', 'm')

# "Process died": reopen the store and let a fresh runner recover.
gs2 = store_mod.GoalStore(core_store.path)
tm2 = team_store.TeamStore(team_db.path)
r2 = TR.TeamRunner(
    teams=tm2,
    tasks=task_db,
    sessions=session_store,
    engine_for=fake_engine.engine_for,
    publish=lambda e: None,
    agent_info=lambda root, key: {'slug': key, 'name': key, 'system': ''},
    ceiling=ledger_mod.TeamCeiling(gs2),
)
r2.recover()
L2 = ledger_mod.CallLedger(gs2)
record(
    'restart: lượt chưa tới mốc engine hoàn cả hai kho',
    tm2.turn(a)['status'] == 'refunded'
    and [claim_result['status'] for claim_result in L2.rows(mirror_ref=f'team_turn:{a}')]
    == ['refunded'],
)
record(
    'restart: lượt đã qua mốc engine interrupted ở cả hai kho (vẫn tính)',
    tm2.turn(b)['status'] == 'interrupted'
    and [claim_result['status'] for claim_result in L2.rows(mirror_ref=f'team_turn:{b}')]
    == ['interrupted']
    and L2.used() == 1,
)


# Section 8: the life cycle of wake reasons (claim, settle, supersede, retry, remove source).
work_dir, core_store = fresh_ledger('reasons')
wake_reasons = ledger_mod.WakeReasons(core_store)
call_ledger = ledger_mod.CallLedger(core_store)
reason_id = wake_reasons.add_source('ag_a', 'dm:ag_a', 'reaction_review', 'rx:dm:1', 'g1')
for idx in range(2, 6):
    wake_reasons.add_source('ag_a', 'dm:ag_a', 'reaction_review', f'rx:dm:{idx}', f'g{idx}')
record(
    'N nguồn gom vào MỘT lý do chờ',
    len(wake_reasons.reasons(status='pending')) == 1 and len(wake_reasons.sources(reason_id)) == 5,
)
record(
    'add_source idempotent theo source_ref',
    wake_reasons.add_source('ag_a', 'dm:ag_a', 'reaction_review', 'rx:dm:1') == reason_id
    and len(wake_reasons.sources(reason_id)) == 5,
)
other = wake_reasons.add_source('ag_a', 'team:t1', 'reaction_review', 'rx:team:1')
record('ngữ cảnh khác có lý do riêng', other != reason_id)
busy = wake_reasons.claim(reason_id, try_busy=lambda: False)
record(
    'bận: không nhận, lý do giữ pending, attempt không tăng',
    busy['outcome'] == 'busy'
    and wake_reasons.get(reason_id)['status'] == 'pending'
    and wake_reasons.get(reason_id)['attempt'] == 0
    and call_ledger.rows() == [],
    busy,
)
released = []
cl = wake_reasons.claim(reason_id, try_busy=lambda: True, release_busy=lambda: released.append(1))
record(
    'CAS nhận: claimed, attempt 1, giữ chỗ agent_calls (reason_ref wr:<id>)',
    cl['outcome'] == 'claimed'
    and wake_reasons.get(reason_id)['status'] == 'claimed'
    and wake_reasons.get(reason_id)['attempt'] == 1
    and call_ledger.get(cl['call_id'])['reason_ref'] == f'wr:{reason_id}'
    and len(cl['sources']) == 5,
    cl,
)
record('nhận lần hai (đã claimed): gone', wake_reasons.claim(reason_id)['outcome'] == 'gone')
new_pending = wake_reasons.add_source('ag_a', 'dm:ag_a', 'reaction_review', 'rx:dm:6', 'g6')
record(
    'nguồn đến lúc lượt đang chạy vào lý do pending MỚI',
    new_pending != reason_id
    and wake_reasons.get(new_pending)['status'] == 'pending'
    and wake_reasons.get(reason_id)['status'] == 'claimed',
)
res = wake_reasons.settle(reason_id, 'ok', consumed=['rx:dm:1', 'rx:dm:2', 'rx:dm:3'])
moved = {src_row['source_ref'] for src_row in wake_reasons.sources(new_pending, live_only=True)}
record(
    'served: nguồn chưa tiêu thụ chuyển sang lý do chờ cùng loại',
    res['status'] == 'served'
    and res['moved_to'] == new_pending
    and moved == {'rx:dm:4', 'rx:dm:5', 'rx:dm:6'},
    (res, moved),
)
record(
    'nguồn đã tiêu thụ có consumed_at',
    all(src_row['consumed_at'] for src_row in wake_reasons.sources(reason_id)),
)
record('dòng sổ lượt chốt ok', call_ledger.get(cl['call_id'])['status'] == 'ok')

# A failure while a newer pending reason exists: the sources move to the pending one, the larger
# attempt count is kept and the old reason becomes superseded.
cl2 = wake_reasons.claim(new_pending, try_busy=lambda: True)
wake_reasons.add_source('ag_a', 'dm:ag_a', 'reaction_review', 'rx:dm:7', 'g7')
newer_wake = wake_reasons.reasons(agent_key='ag_a', context_ref='dm:ag_a', status='pending')[0][
    'id'
]
with core_store._Tx(core_store) as c:
    c.execute('UPDATE agent_wake_reasons SET attempt=0 WHERE id=?', (newer_wake,))
call_ledger.mark_engine(cl2['call_id'])
res2 = wake_reasons.settle(new_pending, 'error')
record(
    'lỗi khi đã có lý do chờ mới hơn: chuyển nguồn sang lý do chờ, giữ attempt lớn hơn, lý do chạy superseded',
    res2 == {'status': 'superseded', 'moved_to': newer_wake}
    and wake_reasons.get(new_pending)['status'] == 'superseded'
    and wake_reasons.get(newer_wake)['attempt'] == 1
    and {src_row['source_ref'] for src_row in wake_reasons.sources(newer_wake, live_only=True)}
    == {'rx:dm:4', 'rx:dm:5', 'rx:dm:6', 'rx:dm:7'},
    (res2, wake_reasons.get(newer_wake)),
)
record('lượt lỗi sau mốc engine vẫn tính', call_ledger.get(cl2['call_id'])['status'] == 'error')

# After the maximum number of attempts the reason becomes failed (shown, the owner presses retry).
for idx in range(5):
    claim_result = wake_reasons.claim(newer_wake, try_busy=lambda: True)
    if claim_result['outcome'] != 'claimed':
        break
    call_ledger.mark_engine(claim_result['call_id'])
    turn_out = wake_reasons.settle(newer_wake, 'interrupted')
record(
    'lỗi đủ 3 lần thì failed (hiển thị, chủ bấm thử lại)',
    wake_reasons.get(newer_wake)['status'] == 'failed'
    and wake_reasons.get(newer_wake)['attempt'] == ledger_mod.MAX_ATTEMPTS,
    wake_reasons.get(newer_wake),
)
back = wake_reasons.retry_failed(newer_wake)
record(
    'chủ thử lại: về pending, attempt 0',
    back == newer_wake
    and wake_reasons.get(newer_wake)['status'] == 'pending'
    and wake_reasons.get(newer_wake)['attempt'] == 0,
)

# A refunded turn (the model was never called) must not cost an attempt.
claim_result = wake_reasons.claim(newer_wake, try_busy=lambda: True)
wake_reasons.settle(newer_wake, 'refunded')
record(
    'lượt hoàn không tốn lần thử',
    wake_reasons.get(newer_wake)['status'] == 'pending'
    and wake_reasons.get(newer_wake)['attempt'] == 0
    and call_ledger.get(claim_result['call_id'])['status'] == 'refunded',
)

# A full ceiling: the claim is refused without costing an attempt, and the busy lock is released.
ceiling(0)
rel = []
q = wake_reasons.claim(newer_wake, try_busy=lambda: True, release_busy=lambda: rel.append(1))
record(
    'trần đầy: không nhận (quota), attempt giữ nguyên, nhả khoá bận',
    q['outcome'] == 'quota'
    and wake_reasons.get(newer_wake)['status'] == 'pending'
    and wake_reasons.get(newer_wake)['attempt'] == 0
    and rel == [1],
    q,
)
ceiling(None)

srcs = [src_row['source_ref'] for src_row in wake_reasons.sources(newer_wake, live_only=True)]
wake_reasons.remove_source(srcs[0])
record(
    'gỡ một nguồn khi lý do còn pending: removed_at, lý do vẫn chờ',
    wake_reasons.source(srcs[0])['removed_at'] is not None
    and wake_reasons.get(newer_wake)['status'] == 'pending',
)
for sref in srcs[1:]:
    wake_reasons.remove_source(sref)
record(
    'lý do không còn nguồn nào thì superseded',
    wake_reasons.get(newer_wake)['status'] == 'superseded',
)
g = wake_reasons.add_source('ag_b', 'dm:ag_b', 'reaction_review', 'rx:dm:100', 'grp')
wake_reasons.add_source('ag_b', 'dm:ag_b', 'reaction_review', 'rx:dm:101', 'grp')
removed = wake_reasons.remove_group('grp', keep=['rx:dm:101'])
record(
    'gỡ theo cặp (tin, người phản hồi) trừ nguồn mới nhất',
    removed == ['rx:dm:100']
    and [src_row['source_ref'] for src_row in wake_reasons.sources(g, live_only=True)]
    == ['rx:dm:101'],
)
cl3 = wake_reasons.claim(g, try_busy=lambda: True)
record(
    'gỡ nguồn của lý do đang chạy: đánh removed_at, lý do vẫn claimed (review T2 P2-1)',
    wake_reasons.remove_source('rx:dm:101') is True
    and wake_reasons.source('rx:dm:101')['removed_at'] is not None
    and wake_reasons.get(g)['status'] == 'claimed',
)
record(
    'lý do tự phát dùng sổ chung với obligation = 0',
    call_ledger.get(cl3['call_id'])['obligation'] == 0,
)


# Review T2 P2-1: the owner changes or removes a reaction while the review turn is running.
work_dir, core_store = fresh_ledger('claimed-change')
wake_reasons = ledger_mod.WakeReasons(core_store)
r1 = wake_reasons.add_source('ag_c', 'dm:ag_c', 'reaction_review', 'rx:dm:1', 'dm:s:9:owner')
wake_reasons.claim(r1, try_busy=lambda: True)
wake_reasons.add_source('ag_c', 'dm:ag_c', 'reaction_review', 'rx:dm:2', 'dm:s:9:owner')
wake_reasons.remove_group('dm:s:9:owner', keep=['rx:dm:2'])
turn_out = wake_reasons.settle(r1, 'ok', consumed=[])
nxt = wake_reasons.reasons(agent_key='ag_c', status='pending')
record(
    'đổi reaction lúc đang xem xét: lý do chờ kế tiếp chỉ giữ nguồn MỚI',
    len(nxt) == 1
    and [
        claim_result['source_ref']
        for claim_result in wake_reasons.sources(nxt[0]['id'], live_only=True)
    ]
    == ['rx:dm:2'],
    (turn_out, nxt),
)
r3 = wake_reasons.add_source('ag_d', 'dm:ag_d', 'reaction_review', 'rx:dm:3', 'dm:s:10:owner')
wake_reasons.claim(r3, try_busy=lambda: True)
wake_reasons.remove_group('dm:s:10:owner')
turn_out = wake_reasons.settle(r3, 'ok', consumed=[])
record(
    'bỏ reaction lúc đang xem xét: không mang gì sang lượt sau',
    turn_out == {'status': 'served', 'moved_to': None}
    and wake_reasons.reasons(agent_key='ag_d', status='pending') == [],
    turn_out,
)


# Review T2 P3: an empty reason settles as truly superseded, and the busy lock does not leak when
# the store fails.
work_dir, core_store = fresh_ledger('claim-p3')
wake_reasons = ledger_mod.WakeReasons(core_store)
e = wake_reasons.add_source('ag_e', 'dm:ag_e', 'reaction_review', 'rx:dm:50')
with core_store._Tx(core_store) as c:
    c.execute("UPDATE agent_wake_sources SET removed_at=1 WHERE source_ref='rx:dm:50'")
rel = []
res_e = wake_reasons.claim(e, try_busy=lambda: True, release_busy=lambda: rel.append(1))
record(
    'nhận lý do không còn nguồn: superseded được GHI (không bị rollback), nhả khoá bận',
    res_e['outcome'] == 'gone' and wake_reasons.get(e)['status'] == 'superseded' and rel == [1],
    (res_e, wake_reasons.get(e)),
)
f = wake_reasons.add_source('ag_f', 'dm:ag_f', 'reaction_review', 'rx:dm:60')


class Boom(ledger_mod.CallLedger):
    def reserve(self, **k):
        raise RuntimeError('kho khoá')


Wb = ledger_mod.WakeReasons(core_store, ledger=Boom(core_store))
rel = []
try:
    Wb.claim(f, try_busy=lambda: True, release_busy=lambda: rel.append(1))
    boom = False
except RuntimeError:
    boom = True
record(
    'lỗi kho bất ngờ lúc nhận: lỗi nổi lên, khoá bận vẫn được nhả, lý do giữ pending',
    boom
    and rel == [1]
    and wake_reasons.get(f)['status'] == 'pending'
    and wake_reasons.get(f)['attempt'] == 0,
)


# Review T2 P3: an unexpected store error while claiming a reason still releases the busy lock.
work_dir, core_store = fresh_ledger('claim-leak')
wake_reasons = ledger_mod.WakeReasons(core_store)
rid_l = wake_reasons.add_source('ag_l', 'dm:ag_l', 'reaction_review', 'rx:dm:900')
_orig_reserve = wake_reasons.ledger.reserve


def _reserve_boom(*a, **k):
    raise RuntimeError('disk I/O error')


wake_reasons.ledger.reserve = _reserve_boom
rel = []
try:
    wake_reasons.claim(rid_l, try_busy=lambda: True, release_busy=lambda: rel.append(1))
    leak_out = 'no-raise'
except RuntimeError:
    leak_out = 'raised'
wake_reasons.ledger.reserve = _orig_reserve
record(
    'review T2 P3: kho lỗi bất ngờ khi nhận lý do: khoá bận vẫn được nhả, lý do giữ pending',
    rel == [1]
    and wake_reasons.get(rid_l)['status'] == 'pending'
    and wake_reasons.get(rid_l)['attempt'] == 0,
    (leak_out, rel, wake_reasons.get(rid_l)),
)


# Review T2 P2-3: A5's path that enables a reviewer records resumed_at.
work_dir, core_store = fresh_ledger('reviewer-enable')
own = store_mod.Principal('owner', 'owner', 'brainX')
mk = core_store.agent_register(own, 'maker')
rv = core_store.agent_register(own, 'reviewer')
with core_store._Tx(core_store) as c:
    c.execute(
        'INSERT INTO goals(id,brain_id,owner,revision,status,idempotency_key,output_root,budget_calls,calls_used,'
        "created_at,updated_at) VALUES('gr','brainX','o',1,'active','kr','x',10,0,0,0)"
    )
    c.execute(
        'INSERT INTO goal_team(goal_id,maker_agent_key,reviewer_agent_key,reviewer_version_at_attach,'
        "pair_config_version,max_rounds,status,created_at) VALUES('gr',?,?,1,1,2,'active',0)",
        (mk['agent_key'], rv['agent_key']),
    )
record('người review chưa bật: chưa có mốc bật lại', core_store.resumed_at(rv['agent_key']) is None)
core_store.team_reviewer_enable(own, 'gr', rv['agent_key'])
record(
    "bật người review (A5): ghi resumed_at, nhịp thôi 'off'",
    (core_store.resumed_at(rv['agent_key']) or 0) > 0
    and all(
        claim_result['state'] != 'off' for claim_result in core_store.pulse_rows(rv['agent_key'])
    ),
    core_store.pulse_rows(rv['agent_key']),
)


# Review T2 P1: an upgrade must not count the old team-turn history against the ceiling.
ceiling(20)
work_dir = TEMP / 'upgrade-history'
work_dir.mkdir()
tm_u = team_store.TeamStore(work_dir / 'team.sqlite3')
old = time.time() - 30 * 86400
with closing(tm_u._conn()) as c:
    for idx in range(30):
        c.execute(
            'INSERT INTO team_turns(turn_id,team_id,agent_key,role,engine,model,status,engine_at,created_at,'
            'settled_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
            (
                f'old{idx}',
                'tm_x',
                'lan',
                'leader_reply',
                'e',
                'm',
                'ok',
                old + idx,
                old + idx,
                old + idx + 1,
            ),
        )
    c.commit()
gs_u = store_mod.GoalStore(work_dir / 'resonance.sqlite3')
TC_u = ledger_mod.TeamCeiling(gs_u)
rep_u = TC_u.reconcile(tm_u, startup=True, now=time.time() + 300)
record(
    'nâng cấp: 30 lượt nhóm đã chốt từ trước KHÔNG bị dựng lại, đã dùng vẫn 0',
    rep_u['rebuilt'] == 0 and ledger_mod.CallLedger(gs_u).used() == 0,
    rep_u,
)
record(
    'lượt nhóm kế tiếp vẫn được giữ chỗ',
    TC_u.reserve(
        {'turn_id': 'new1', 'team_id': 'tm_x', 'agent_key': 'lan', 'role': 'leader_reply'}
    ),
)
with closing(gs_u._conn()) as c:
    record('đường kiểm trần của goal A2 vẫn cho chạy', store_mod._under_ceiling(c, 1))
rep_u2 = TC_u.reconcile(tm_u, now=time.time() + 3600)
record(
    'đối soát theo nhịp sau đó cũng không dựng lại lịch sử',
    rep_u2['rebuilt'] == 0
    and not any(
        claim_result['mirror_ref'].startswith('team_turn:old')
        for claim_result in ledger_mod.CallLedger(gs_u).rows()
    ),
    rep_u2,
)
d2 = TEMP / 'upgrade-open'
d2.mkdir()
tm_o = team_store.TeamStore(d2 / 'team.sqlite3')
with closing(tm_o._conn()) as c:
    c.execute(
        'INSERT INTO team_turns(turn_id,team_id,agent_key,role,engine,model,status,engine_at,created_at) '
        "VALUES('open1','tm_y','lan','work','e','m','running',?,?)",
        (old, old),
    )
    c.execute(
        'INSERT INTO team_turns(turn_id,team_id,agent_key,role,status,engine_at,created_at,settled_at) '
        "VALUES('done1','tm_y','lan','work','ok',?,?,?)",
        (old, old, old + 5),
    )
    c.commit()
gs_o = store_mod.GoalStore(d2 / 'resonance.sqlite3')
tm_o.settle_turn('open1', 'interrupted')
rep_o = ledger_mod.TeamCeiling(gs_o).reconcile(tm_o, startup=True, now=time.time() + 300)
record(
    'lượt còn mở lúc nâng (đã tới mốc engine) được dựng lại và tính; lượt đã chốt trước đó thì không',
    rep_o['rebuilt'] == 1
    and [claim_result['mirror_ref'] for claim_result in ledger_mod.CallLedger(gs_o).rows()]
    == ['team_turn:open1']
    and ledger_mod.CallLedger(gs_o).rows()[0]['status'] == 'interrupted',
    (rep_o, ledger_mod.CallLedger(gs_o).rows()),
)
gs_o2 = store_mod.GoalStore(d2 / 'resonance.sqlite3')
with closing(gs_o2._conn()) as c:
    m1 = c.execute("SELECT value FROM ceiling_state WHERE name='t2_migrated_at'").fetchone()[0]
with closing(gs_o._conn()) as c:
    m0 = c.execute("SELECT value FROM ceiling_state WHERE name='t2_migrated_at'").fetchone()[0]
record('mốc t2_migrated_at ghi một lần, mở lại kho không ghi đè', m0 == m1)
ceiling(None)


# Reconciliation has a row limit per pass and resumes from the previous mark, so it does not load
# the whole table every 60 seconds.
core_store, session_store, task_db, team_db, fake_engine, runner, team_ctx = world('batch')
ids = []
for idx in range(5):
    tid_b = team_db.reserve_turn(team_ctx['team_id'], None, None, 'lan', 'leader_reply')
    team_db.mark_engine(tid_b, 'e', 'm')
    team_db.settle_turn(tid_b, 'ok')
    ids.append(tid_b)
later = time.time() + ledger_mod.RECONCILE_GRACE_S + 60
p1 = runner.ceiling.reconcile(team_db, now=later, batch=2)
p2 = runner.ceiling.reconcile(team_db, now=later + 1, batch=2)
p3 = runner.ceiling.reconcile(team_db, now=later + 2, batch=2)
built = {claim_result['mirror_ref'] for claim_result in ledger_mod.CallLedger(core_store).rows()}
record(
    'đối soát theo lô: mỗi lần tối đa batch dòng, các lần sau quét tiếp, cuối cùng đủ cả 5, không trùng',
    p1['truncated']
    and built == {f'team_turn:{claim_result}' for claim_result in ids}
    and len(ledger_mod.CallLedger(core_store).rows()) == 5,
    (p1, p2, p3, built),
)

print(f"\n{'FAIL' if fails else 'PASS'} - test_agent_calls_ledger: {len(fails)} lỗi")
raise SystemExit(1 if fails else 0)
