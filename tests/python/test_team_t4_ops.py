"""T4: operational checks across T1-T3 through the real host (design section 11, GOAL section 10).

Run with `python tests/run.py team_t4_ops -v`.

main.app behind a TestClient, with scripted engines for team turns, judge batches and pulse sweeps
(_t4_host blocks any real engine). Covered: several tabs, a dropped connection that comes back, a
restart (stores reopened), cancel, retry, a member leaving, a new leader, Auto (resonance) switched
off and on, full authority revoked, a store error while projecting effects, a skewed clock, and
blocked teams or sleeping agents not taking the slot of a team that has work. Anything T1-T3 tests
in depth is checked here only ONCE more, through the full host path after the merge.
"""

from _t4_host import (
    Q,
    api,
    c as client,
    check,
    dispatch,
    drain,
    fakes,
    finish,
    main,
    new_team,
    send,
    sent,
    toggle_auto,
)
import asyncio  # noqa: E402
import sqlite3  # noqa: E402
import re  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402
from pathlib import Path  # noqa: E402

import agent_pulse as AP  # noqa: E402
import config as cfgmod  # noqa: E402
import sessions as SS  # noqa: E402,F401
import team_store as TS  # noqa: E402

STATE = Path(cfgmod.STATE_DIR)
DAY = 86400


def team_messages(team_id):
    return client.get(f'/teams/{team_id}/messages{Q}').json()['messages']


def message_by_id(team_id, message_id):
    return next(m for m in team_messages(team_id) if m['id'] == message_id)


def react(team_id, message_id, **body):
    return client.post(f'/teams/{team_id}/messages/{message_id}/reaction{Q}', json=body)


def team_db_value(sql, args=()):
    with sqlite3.connect(STATE / 'team.sqlite3') as db:
        return db.execute(sql, args).fetchone()[0]


def effect_state(nonce):
    return team_db_value('SELECT effect_state FROM team_reaction_log WHERE nonce=?', (nonce,))


def packets_about(events, message_id):
    return [
        e
        for e in events
        if e.get('type') == 'team_message' and (e.get('message') or {}).get('id') == message_id
    ]


def reply_rows(team_id, message_id):
    return api.teams().replies_for(team_id, [message_id]).get(message_id) or []


toggle_auto('minh', True)
toggle_auto('hoa', True)
TEAM, KEYS = new_team('Vận hành')
TID, SID = TEAM['team_id'], TEAM['session_id']

# ----- several tabs -----
send(TID, 'Minh viết giúp mô tả sản phẩm', mentions=[KEYS['minh']], cm='tab-1')
listing = team_messages(TID)
minh_answers = [
    m for m in listing if m['author_kind'] == 'agent' and m['author_ref'] == KEYS['minh']
]
check(
    'lượt trả lời bằng engine giả đã lưu',
    len(minh_answers) == 1 and fakes.team_calls >= 1,
    listing,
)
MID = minh_answers[-1]['id']
sent_before = len(sent)
first_try = react(TID, MID, value='love', nonce='tab-a-1')
resend = react(TID, MID, value='love', nonce='tab-a-1')
check(
    'tab A thả, gửi lại cùng nonce (tab rớt mạng thử lại): cùng trạng thái, 200',
    first_try.status_code == resend.status_code == 200
    and first_try.json()['reaction']['revision'] == resend.json()['reaction']['revision'],
    (first_try.text, resend.text),
)
log_rows = team_db_value('SELECT COUNT(*) FROM team_reaction_log WHERE message_id=?', (MID,))
check('gửi lại cùng nonce không thêm dòng nhật ký', log_rows == 1, log_rows)
drain()
broadcast = packets_about(sent[sent_before:], MID)
check(
    'mọi tab nhận gói team_message mang reaction mới (phát cho mọi tab)',
    broadcast and broadcast[-1]['message']['reaction']['value'] == 'love',
    sent[sent_before:],
)
first_tab_view = team_messages(TID)
second_tab_view = team_messages(TID)
check(
    'hai tab tải lại thấy cùng trạng thái',
    [m.get('reaction') for m in first_tab_view] == [m.get('reaction') for m in second_tab_view],
)

# Two real tabs registered with ChatRuntime (the real fan-out, not the packets captured at
# publish), plus one tab whose socket is already dead.
captured_publish = main._CHAT_RUNTIME.publish
del main._CHAT_RUNTIME.publish  # fall back to the class's real method
tab_a, tab_b = [], []


async def write_tab_a(event):
    tab_a.append(event)


async def write_tab_b(event):
    tab_b.append(event)


async def write_dead_tab(event):
    raise ConnectionResetError('tab đã đóng')


TABS = {'tab-a': write_tab_a, 'tab-b': write_tab_b, 'tab-dead': write_dead_tab}
for tab_id, writer in TABS.items():
    main._CHAT_RUNTIME.add_client(tab_id, writer)
try:
    switched = react(TID, MID, value='wow', nonce='tab-b-1')
    drain()
finally:
    for tab_id in TABS:
        main._CHAT_RUNTIME.remove_client(tab_id)
    main._CHAT_RUNTIME.publish = captured_publish

seen_a, seen_b = packets_about(tab_a, MID), packets_about(tab_b, MID)
check(
    'tab B đổi sang wow: tab A và tab B đều NHẬN gói team_message mang wow (dù một tab khác đã chết)',
    switched.status_code == 200
    and seen_a
    and seen_b
    and seen_a[-1]['message']['reaction']['value'] == 'wow'
    and seen_b[-1]['message']['reaction']['value'] == 'wow',
    (len(tab_a), len(tab_b)),
)
check(
    'hai tab nhận cùng nội dung gói (cùng content_sha, cùng revision)',
    seen_a
    and seen_b
    and seen_a[-1]['message'].get('content_sha') == seen_b[-1]['message'].get('content_sha')
    and seen_a[-1]['message']['reaction']['revision']
    == seen_b[-1]['message']['reaction']['revision'],
)
check('tab A tải lại thấy wow', message_by_id(TID, MID)['reaction']['value'] == 'wow')


# ----- connection lost, then back -----
async def publish_to_closed_socket(event):
    raise ConnectionError('socket đã đóng')


async def publish_and_record(event):
    sent.append(event)


main._CHAT_RUNTIME.publish = publish_to_closed_socket
offline = react(TID, MID, value='like', reasons=['too_long'], nonce='dc-1')
errors = drain(tolerate=True)
check(
    'gói WS gửi lỗi (mất kết nối): thao tác vẫn 200, lỗi chỉ ở việc gửi gói',
    offline.status_code == 200 and errors and all(isinstance(e, ConnectionError) for e in errors),
    (offline.text, errors),
)
main._CHAT_RUNTIME.publish = publish_and_record
reloaded = message_by_id(TID, MID)
check(
    'nối lại và tải lại trang (team_resync): thấy trạng thái đã lưu trong lúc mất kết nối',
    reloaded['reaction']['value'] == 'like' and reloaded['reaction']['reasons'] == ['too_long'],
    reloaded.get('reaction'),
)
with_replies = [m for m in team_messages(TID) if m.get('replies')]
check(
    'kết cục lượt trả lời đi kèm tin của chủ (tải lại vẫn thấy)',
    with_replies and with_replies[0]['replies'][0]['status'] == 'done',
    with_replies,
)

# ----- restart: reopen the stores -----
reopened_teams = TS.TeamStore(STATE / 'team.sqlite3')
check(
    'khởi động lại: reaction còn nguyên sau khi mở lại kho nhóm',
    (reopened_teams.reaction_of(SID, MID) or {}).get('value') == 'like',
)
pulse_store = main._pulse_store()
AP.ensure(pulse_store)
AP.wake(pulse_store, KEYS['minh'], f'team:{TID}', 'direct')
import resonance_store as RS  # noqa: E402

reopened_goals = RS.GoalStore(STATE / 'resonance.sqlite3')
AP.ensure(reopened_goals, force=True)
pulse_view = AP.view(reopened_goals, KEYS['minh'])
check(
    'khởi động lại: trạng thái nhịp theo ngữ cảnh còn sau khi mở lại kho',
    any(x.get('context_ref') == f'team:{TID}' for x in (pulse_view.get('contexts') or [])),
    pulse_view,
)

# A genuine restart: a NEW runner (as in a new process) meets one running job that never reached
# the engine and one whose turn had. The first runs on to done; the second's turn ends
# "interrupted" and is counted once.
import team_runner as TRM  # noqa: E402,F401

task_db = main.tasks_feature.store
RESUME_TEAM, RESUME_KEYS = new_team('Khởi động lại', members=('lan', 'minh'), leader='lan')
resume_job = send(
    RESUME_TEAM['team_id'],
    'Việc dở trước khi tắt',
    mentions=[RESUME_KEYS['minh']],
    as_job=True,
    cm='rs-1',
    run=False,
)
task_db.claim_team_next(RESUME_TEAM['team_id'], 'tien-trinh-cu')
# The old process claimed the job and made its first step (as _claim_batch does), then died before
# the turn reached the engine.
api.teams().add_step(
    resume_job['task_id'], RESUME_TEAM['team_id'], 'work', RESUME_KEYS['minh'], 1, 'làm phần dở', []
)
MID_TEAM, MID_KEYS = new_team('Khởi động lại 2', members=('lan', 'minh'), leader='lan')
engine_job = send(
    MID_TEAM['team_id'],
    'Việc đang ở engine khi tắt',
    mentions=[MID_KEYS['minh']],
    as_job=True,
    cm='rs-2',
    run=False,
)
task_db.claim_team_next(MID_TEAM['team_id'], 'tien-trinh-cu')
engine_step = api.teams().add_step(
    engine_job['task_id'], MID_TEAM['team_id'], 'work', MID_KEYS['minh'], 1, 'làm', []
)
engine_turn = api.teams().reserve_turn(
    MID_TEAM['team_id'], engine_job['task_id'], engine_step['step_id'], MID_KEYS['minh'], 'work'
)
api.teams().mark_engine(engine_turn, 'fake', 'fake-model')
previous_runner = api.runner()
api._runner = None  # a new process: the runner is rebuilt from deps
fresh_runner = api.runner()
check(
    'khởi động lại: bộ chạy mới là đối tượng khác, pool trống',
    fresh_runner is not previous_runner and not fresh_runner._pool,
)
recovery = fresh_runner.recover()
check(
    'phục hồi: việc chưa tới engine được nhận lại để chạy tiếp',
    resume_job['task_id'] in recovery['resumed'],
    recovery,
)
# 16/11/2026, the owner asked that teams carry on by themselves after every update, so such a job
# is no longer parked for a Continue click; it goes on with a fresh step
# (tests/python/test_team_resume_after_restart.py).
check(
    'phục hồi: việc có lượt đã tới engine tự làm tiếp bằng một bước mới',
    engine_job['task_id'] in recovery['resumed']
    and task_db.get_task(engine_job['task_id'])['status'] == 'team_running',
    (recovery, task_db.get_task(engine_job['task_id'])['status']),
)
engine_turn_row = next(
    t for t in api.teams().turns(MID_TEAM['team_id']) if t['turn_id'] == engine_turn
)
check(
    'phục hồi: lượt đã tới engine chốt interrupted (tính một lần, không hoàn)',
    engine_turn_row['status'] == 'interrupted',
)
calls_before_resume = fakes.team_calls


async def resume_on_fresh_runner():
    fresh_runner._bind_loop()
    await fresh_runner.resume_jobs(recovery['resumed'])
    await fresh_runner.wait_jobs()


asyncio.run(resume_on_fresh_runner())
drain()
resumed_task = task_db.get_task(resume_job['task_id'])
check(
    'bộ chạy mới chạy tiếp việc dở tới xong bằng engine giả',
    resumed_task['status'] == 'done' and fakes.team_calls > calls_before_resume,
    (
        {key: resumed_task[key] for key in ('status', 'block_kind', 'block_reason')},
        calls_before_resume,
        fakes.team_calls,
    ),
)
check(
    'khởi động lại không để khoá bận nào treo',
    api.teams().busy_of(MID_KEYS['minh']) is None
    and api.teams().busy_of(RESUME_KEYS['minh']) is None,
)

# ----- cancel -----
long_job = send(
    TID,
    'Việc dài: lập báo cáo quý',
    mentions=[KEYS['hoa']],
    as_job=True,
    cm='job-cancel',
    run=False,
)
cancel_url = f"/teams/{TID}/tasks/{long_job['task_id']}/cancel{Q}"
calls_before = fakes.team_calls
cancelled = client.post(cancel_url, json={})
check(
    'huỷ việc đang chờ: 200, việc thành cancelled',
    cancelled.status_code == 200
    and main.tasks_feature.store.get_task(long_job['task_id'])['status'] == 'cancelled',
    cancelled.text,
)
dispatch()
check(
    'việc đã huỷ không mở lượt model nào',
    fakes.team_calls == calls_before,
    (calls_before, fakes.team_calls),
)
cancelled_again = client.post(cancel_url, json={})
check(
    'huỷ lặp lại không làm hỏng gì (không 500)',
    cancelled_again.status_code < 500,
    cancelled_again.status_code,
)

# ----- retry -----
fakes.team_error = RuntimeError('engine giả lỗi')
question = send(TID, 'Hoa trả lời giúp câu này', mentions=[KEYS['hoa']], cm='retry-1')
fakes.team_error = None
rows = reply_rows(TID, question['message_id'])
check('lượt lỗi ghi kết cục error', rows and rows[0]['status'] == 'error', rows)
calls_before = fakes.team_calls
retried = client.post(
    f"/teams/{TID}/messages/{question['message_id']}/replies/{KEYS['hoa']}/retry{Q}", json={}
)
drain()
rows = reply_rows(TID, question['message_id'])
check(
    'Thử lại: đúng một lượt mới, kết cục done',
    retried.status_code == 200
    and rows
    and rows[0]['status'] == 'done'
    and fakes.team_calls == calls_before + 1,
    (retried.text, rows, calls_before, fakes.team_calls),
)

# ----- a member leaves -----
removed = client.delete(f"/teams/{TID}/members/{KEYS['hoa']}{Q}")
check('bỏ thành viên: 200', removed.status_code == 200, removed.text)
judge_store = main._agent_judge().store(True)
context = f'team:{TID}'


def judged(agent):
    return len(judge_store.decisions(KEYS[agent], context, 500))


hoa_judged, minh_judged = judged('hoa'), judged('minh')
send(TID, 'Cả nhóm ơi, ai xem giúp kế hoạch nhập hàng được không?', cm='after-leave')
check(
    'người đã rời không còn được phán xử cho tin mới (thành viên còn lại thì có)',
    judged('hoa') == hoa_judged and judged('minh') > minh_judged,
    (hoa_judged, judged('hoa'), minh_judged),
)

# ----- a new leader -----
promoted = client.post(f'/teams/{TID}/leader{Q}', json={'agent_key': KEYS['minh']})
check(
    'đổi trưởng nhóm sang Minh: 200',
    promoted.status_code == 200 and promoted.json()['team']['leader_key'] == KEYS['minh'],
    promoted.text,
)
send(TID, 'Trưởng nhóm tóm tắt giúp tiến độ', mentions=[], cm='new-leader')
newest_agent = [m for m in team_messages(TID) if m['author_kind'] == 'agent'][-1]
check(
    'tin không @ do trưởng nhóm MỚI trả lời',
    newest_agent['author_ref'] == KEYS['minh'],
    newest_agent,
)

# ----- Auto off, then on again -----
toggle_auto('minh', False)
react(TID, newest_agent['id'], value='love', nonce='auto-off-1')
drain()
asyncio.run(main._feedback_pulse_tick())
reaction = message_by_id(TID, newest_agent['id'])['reaction']
check('Auto tắt: phản hồi chỉ lưu (stored_only)', reaction['status'] == 'stored_only', reaction)
toggle_auto('minh', True)
asyncio.run(main._feedback_pulse_tick())
reaction = message_by_id(TID, newest_agent['id'])['reaction']
check(
    'bật lại Auto: phản hồi cũ không bị phát lại (vẫn stored_only)',
    reaction['status'] == 'stored_only',
    reaction,
)

# ----- full authority revoked -----
authority_url = f'/teams/{TID}/authority{Q}'
grant = {
    'caps': {},
    'ceilings': {'daily_turns': 150},
    'providers_unlimited': [],
    'can_interrupt': False,
}
granted = client.post(authority_url, json={'mode': 'full', 'grant': grant})
check('cấp Toàn quyền: 200', granted.status_code == 200, granted.text)
check(
    'trưởng nhóm có Toàn quyền: lượt quét được phép xếp việc',
    main._pulse_can_enqueue(KEYS['minh'], context),
)
revoked = client.post(authority_url, json={'mode': 'limited', 'reason': 'thử thu hồi'})
check(
    'thu hồi: 200, không còn Toàn quyền',
    revoked.status_code == 200 and api.teams().active_authority(TID) is None,
    revoked.text,
)
check(
    'sau thu hồi: lượt quét chỉ còn đề xuất (không xếp việc)',
    not main._pulse_can_enqueue(KEYS['minh'], context),
)

# ----- a store error while projecting the effect (outbox) -----
runner = api.runner()
real_project = runner.projector.project
projection_attempts = []


def locked_projection(kind, log_id):
    projection_attempts.append(log_id)
    raise sqlite3.OperationalError('database is locked (giả)')


runner.projector.project = locked_projection
during_error = react(TID, MID, value='haha', nonce='store-err-1')
runner.projector.project = real_project
check(
    'kho lỗi lúc chiếu: thao tác vẫn 200, reaction đã lưu',
    during_error.status_code == 200
    and during_error.json()['reaction']['value'] == 'haha'
    and len(projection_attempts) == 1,
    during_error.text,
)
state_after_error = effect_state('store-err-1')
check('dòng nhật ký giữ pending để chiếu lại', state_after_error == 'pending', state_after_error)
asyncio.run(main._feedback_pulse_tick())
state_after_tick = effect_state('store-err-1')
check(
    'nhịp chiếu lại: dòng nhật ký hết pending (không mất, không tác động kép)',
    state_after_tick != 'pending',
    state_after_tick,
)

# ----- clock skew -----
now = time.time()
AP.wake(pulse_store, KEYS['minh'], context, 'direct', at=now)
try:
    verdict = AP.evaluate(pulse_store, KEYS['minh'], context, at=now - 3600)
    sane = verdict['tier'] in range(0, 10) and verdict['state'] in AP.STATES
except Exception as ex:  # noqa: BLE001
    sane, verdict = False, f'{type(ex).__name__}: {ex}'
check('đồng hồ lùi 1 giờ: đánh giá nhịp không lỗi, bậc và trạng thái hợp lệ', sane, verdict)
real_clock = runner.clock
runner.clock = lambda: now - 2 * DAY
try:
    prompt = runner._context(api.teams().get(TID), KEYS['minh'], 'member_reply', None, None)
finally:
    runner.clock = real_clock
feedback_heading = '## Phản hồi gần đây của chủ nhóm'
feedback = prompt.split(feedback_heading)[1].split('\n## ')[0] if feedback_heading in prompt else ''
check(
    'đồng hồ bộ chạy lùi 2 ngày: khối phản hồi vẫn có đúng dòng của tin đó (phản hồi không biến mất)',
    f'[#{MID}]' in feedback and 'cảm xúc:' in feedback,
    prompt[-1500:],
)

# ----- blocked teams and sleeping agents do not hold a slot -----
runner = api.runner()
runner.max_parallel_teams = 1
BLOCKED_A, BLOCKED_A_KEYS = new_team('Bị chặn A', members=('tuan',), leader='tuan')
BLOCKED_B, BLOCKED_B_KEYS = new_team('Bị chặn B', members=('tuan',), leader='tuan')
BUSY_C, BUSY_C_KEYS = new_team('Có việc C', members=('lan',), leader='lan')
# A and B get blocked INSIDE the runner's own turn (the scripted engine fails), one pool slot each
# time.
for team, team_keys in ((BLOCKED_A, BLOCKED_A_KEYS), (BLOCKED_B, BLOCKED_B_KEYS)):
    doomed = send(
        team['team_id'],
        'Việc sẽ bị chặn',
        mentions=[team_keys['tuan']],
        as_job=True,
        cm=f"blk-{team['team_id']}",
        run=False,
    )
    fakes.team_error = RuntimeError('engine giả lỗi giữa lượt')
    try:
        claimed = asyncio.run(runner.dispatch_once(wait=True))
        drain()
    finally:
        fakes.team_error = None
    doomed_status = task_db.get_task(doomed['task_id'])['status']
    check(
        f"{team['name']}: bộ chạy nhận việc, lượt lỗi giữa chừng thì việc bị chặn",
        doomed['task_id'] in claimed and doomed_status == 'team_blocked',
        (claimed, doomed_status),
    )
    check(f"{team['name']}: việc bị chặn trả chỗ pool ngay", not runner._pool, runner._pool)

# Team C's agent is hibernating in team C's context, yet the job it was given still runs: duties do
# not follow the proactive pulse.
toggle_auto('lan', True)
c_context = f"team:{BUSY_C['team_id']}"
AP.ensure_row(pulse_store, BUSY_C_KEYS['lan'], c_context)
with pulse_store._Tx(pulse_store) as conn:
    conn.execute(
        "UPDATE agent_pulse SET state='hibernating', tier=?, next_due_at=NULL WHERE agent_key=? AND context_ref=?",
        (AP.HIBERNATE, BUSY_C_KEYS['lan'], c_context),
    )
c_job = send(
    BUSY_C['team_id'],
    'Việc thật của nhóm C',
    mentions=[BUSY_C_KEYS['lan']],
    as_job=True,
    cm='c-job',
    run=False,
)
claimed = asyncio.run(runner.dispatch_once(wait=True))
drain()
check(
    'pool một chỗ, hai nhóm vừa bị chặn trong lượt: nhóm C có việc vẫn được nhận và chạy',
    c_job['task_id'] in claimed,
    claimed,
)
c_status = task_db.get_task(c_job['task_id'])['status']
check('việc của agent đang ngủ đông vẫn chạy xong (nghĩa vụ giữ)', c_status == 'done', c_status)
check('không nhóm bị chặn nào giữ chỗ trong pool sau lượt', not runner._pool, runner._pool)
check(
    'pulse ngủ đông không giữ khoá bận của agent', api.teams().busy_of(BUSY_C_KEYS['lan']) is None
)

# ----- the VPS measurement script: ready to use, never runs by itself -----
VPS_SCRIPT = Path(__file__).resolve().parents[2] / 'tools' / 'team_adaptive_vps_measure.py'


def run_vps_script(*args):
    return subprocess.run(
        [sys.executable, '-X', 'utf8', str(VPS_SCRIPT), *args],
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=60,
    )


unapproved = run_vps_script()
check(
    'kịch bản VPS không có duyệt của chủ: dừng mã 2, không đo gì',
    unapproved.returncode == 2 and 'duyệt' in unapproved.stderr,
    unapproved.stderr[-300:],
)
outside = run_vps_script('--owner-approved', 'x', '--base-url', 'https://vps.example')
check(
    'kịch bản VPS trỏ ra ngoài container: dừng mã 2 trước khi kết nối',
    outside.returncode == 2 and '127.0.0.1' in outside.stderr,
    outside.stderr[-300:],
)
script_text = VPS_SCRIPT.read_text(encoding='utf-8')
check(
    'kịch bản VPS ghi rõ CHƯA CHẠY và chỉ GET',
    script_text.startswith('"""CHƯA CHẠY') and re.search(r'method=["\']GET["\']', script_text) is not None,
)

finish()
