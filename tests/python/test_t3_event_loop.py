"""T3, hiệu năng sau bench T4: việc học, phán xử và nhịp pulse không được chặn event loop
(GOAL mục 10, quy ước R5 của T1).

    python tests/run.py t3_event_loop -v

Cách đo giống R5 (tests/python/test_team_t1_review.py) và test_resonance_perf.py: dùng kho thật
nhưng cố ý làm chậm (time.sleep mỗi lần kho phán xử hay kho resonance mở kết nối SQLite, và trong
các hàm kho chính), đồng thời cho một nhịp hẹn giờ 5 ms chạy liên tục. Chỉ cần một thao tác I/O
lọt lên luồng event loop là khoảng nghỉ dài nhất vượt 100 ms. Engine là bản giả, không gọi model.

Các phần:
1. Lô phán xử nhóm (tin chủ, lô, lượt tự lên tiếng) và tin chủ động ở chat riêng (chờ, gỡ chờ,
   xét lại): loop không bị chặn quá 100 ms, kết quả vẫn đúng (quyết định, dòng sổ `judge_batch`
   chốt `ok`, người gửi được gọi).
2. Huỷ lô ngay sau bước giữ chỗ: dòng sổ được hoàn, engine không chạy.
3. Nhịp pulse (chiếu outbox, bước code, lần thức, lượt quét, đề xuất) khi mọi hàm host đều chậm.
4. Bộ chiếu: hai nhịp liền nhau không chiếu lại dòng `done`, không ghi trạng thái không đổi, không
   đọc từng dòng; khi một lý do đổi trạng thái thì chỉ dòng của lý do đó được ghi.
5. Đi qua main.py (review T3 P P2-3): route `POST /sessions/{id}/messages/{mid}/reaction` của chat
   riêng và lần thức nhịp chat riêng cuối lượt (`_pulse_wake_dm`) với kho chậm.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile
import threading
import time
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-t3-loop-'))
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)

from _judge_world import World, batch, check, finish  # noqa: E402
import agent_ledger as AL  # noqa: E402
import agent_pulse as AP  # noqa: E402
import agent_pulse_host as H  # noqa: E402
import resonance_store as RS  # noqa: E402

STORE_DELAY = 0.25  # độ trễ thêm vào các hàm kho chính
CONNECT_DELAY = 0.11  # mỗi lần mở SQLite: một lần trên luồng loop đã đủ vượt 100 ms
MAX_GAP_MS = 100.0
loop_thread = {'id': None}
calls_on_loop: list = []


def on_loop_thread():
    return threading.get_ident() == loop_thread['id']


def delayed(fn, delay=STORE_DELAY, name=''):
    """Bọc fn: ngủ trước khi chạy, và ghi tên lại nếu bị gọi ngay trên luồng event loop."""
    label = name or getattr(fn, '__name__', '?')

    def slowed(*args, **kwargs):
        if on_loop_thread():
            calls_on_loop.append(label)
        time.sleep(delay)
        return fn(*args, **kwargs)

    return slowed


def slow_patch(owner, attr, delay=STORE_DELAY, name=''):
    return patch.object(owner, attr, side_effect=delayed(getattr(owner, attr), delay, name))


async def measure_gap(flow):
    """Chạy flow() cạnh một nhịp 5 ms; trả (khoảng nghỉ dài nhất tính bằng ms, kết quả flow)."""
    loop_thread['id'] = threading.get_ident()
    intervals = []
    done = asyncio.Event()

    async def heartbeat():
        while not done.is_set():
            started = time.perf_counter()
            await asyncio.sleep(0.005)
            intervals.append(time.perf_counter() - started)

    ticker = asyncio.create_task(heartbeat())
    await asyncio.sleep(0.02)
    try:
        result = await flow()
    finally:
        done.set()
        await ticker
    return round(max(intervals) * 1000, 1), result


def slow_world_stores(world):
    """Làm chậm kết nối của kho phán xử và kho resonance, cùng các hàm kho hay dùng."""
    judge_store, goal_store, ledger = world.js, world.gs, world.ledger
    return [
        slow_patch(judge_store, '_conn', CONNECT_DELAY, 'judge._conn'),
        slow_patch(goal_store, '_conn', CONNECT_DELAY, 'resonance._conn'),
        slow_patch(judge_store, 'add_decision', name='add_decision'),
        slow_patch(judge_store, 'cases', name='cases'),
        slow_patch(goal_store, 'agent_any', name='agent_any'),
        slow_patch(ledger, 'reserve', name='ledger.reserve'),
        slow_patch(ledger, 'mark_engine', name='ledger.mark_engine'),
        slow_patch(ledger, 'settle', name='ledger.settle'),
        slow_patch(ledger, 'refund', name='ledger.refund'),
    ]


def run_patched(patches, flow):
    """Áp mọi patch (gỡ theo thứ tự ngược) rồi đo flow."""
    with ExitStack() as stack:
        for item in patches:
            stack.enter_context(item)
        return asyncio.run(measure_gap(flow))


def judge_batch_rows(world):
    return [row for row in world.ledger.rows() if row['purpose'] == 'judge_batch']


TEAM_QUESTION = 'Cả nhóm ơi, ai biết cách xử lý doanh thu tháng này không?'
REVENUE_ROLES = {'minh': 'doanh thu', 'hoa': 'doanh thu'}


# ---- 1a. Lô phán xử nhóm khi kho chậm ----

team_world = World('loop-team', enabled=('lan', 'minh', 'hoa'), roles=REVENUE_ROLES)
team_world.jeng.decide = lambda prompt: batch(
    **{team_world.k('minh'): ('speak', 0.95), team_world.k('hoa'): ('silent', 0.1)}
)
team_world.runner._bind_loop()
team_submit = team_world.runner.submit(team_world.team_id, TEAM_QUESTION, client_msg_id='loop-1')
calls_on_loop.clear()


async def team_flow():
    await team_world.runner.run_message(team_submit)
    await team_world.runner.wait_background()


gap, _ = run_patched(slow_world_stores(team_world), team_flow)
check('lô phán xử nhóm, kho chậm: loop không bị chặn quá 100 ms', gap < MAX_GAP_MS, gap)
check(
    'lô phán xử nhóm: không có hàm kho nào chạy trên luồng loop',
    not calls_on_loop,
    calls_on_loop[:8],
)

source_event = f"msg:{team_submit['message_id']}"
message_decisions = [
    d
    for d in team_world.decisions()
    if d['source_event'] == source_event and d['kind'] == 'message'
]
volunteers = [d for d in message_decisions if d['verdict'] == 'speak' and d['volunteer']]
hoa_silent = any(
    team_world.slug_of[d['agent_key']] == 'hoa' and d['verdict'] == 'silent'
    for d in message_decisions
)
check(
    'lô phán xử nhóm cho kết quả đúng: minh tự lên tiếng, hoa im lặng có lý do',
    [team_world.slug_of[d['agent_key']] for d in volunteers] == ['minh'] and hoa_silent,
    message_decisions,
)
judge_calls = team_world.judge_calls()
check(
    'lô phán xử nhóm: một dòng judge_batch duy nhất, đã qua mốc engine, chốt ok',
    len(judge_calls) == 1 and judge_calls[0]['status'] == 'ok' and judge_calls[0].get('engine'),
    judge_calls,
)
volunteer_turns = [c['agent'] for c in team_world.eng.roles('member_volunteer')]
check(
    'lượt tự lên tiếng của minh đã chạy trên engine nhóm giả',
    volunteer_turns == [team_world.k('minh')],
    team_world.eng.calls,
)


# ---- 1b. Tin chủ động ở chat riêng: chờ, gỡ chờ, xét lại, gửi ----

dm_world = World('loop-dm', enabled=('lan',))
dm_agent = dm_world.k('lan')
dm_context = f'dm:{dm_agent}'
DM_DRAFT = 'Em nhắc lịch họp chiều nay'
scripted_verdicts = [
    '{"verdict":"wait","score":0.5,"reason":"đợi chủ","wait_for":["owner_message"]}',
    '{"verdict":"speak","score":0.95,"reason":"đúng lúc"}',
]
dm_world.jeng.decide = lambda prompt: scripted_verdicts.pop(0)
delivered = []


def slow_sender(decision, payload, mode):
    if on_loop_thread():
        calls_on_loop.append('sender')
    time.sleep(STORE_DELAY)
    delivered.append((decision['verdict'], payload.get('draft'), mode))


dm_world.judge.register_sender(slow_sender)
dm_world.judge.try_spend = delayed(lambda k, p: (True, ''), name='try_spend')
calls_on_loop.clear()


async def dm_flow():
    first = await dm_world.judge.judge_proactive(
        agent_key=dm_agent,
        context_ref=dm_context,
        draft=DM_DRAFT,
        source_event='pulse:test:1',
        origin='pulse',
    )
    dm_world.now[0] += 5
    released = await asyncio.to_thread(
        dm_world.judge.release_waits, dm_context, {'kind': 'owner_message'}
    )
    rejudged = await dm_world.judge.process_released(released)
    return first, released, rejudged


gap, (first_verdict, released, rejudged) = run_patched(slow_world_stores(dm_world), dm_flow)
check(
    'chat riêng (chủ động, gỡ chờ, xét lại) với kho chậm: loop không bị chặn quá 100 ms',
    gap < MAX_GAP_MS,
    gap,
)
check(
    'chat riêng: không có hàm kho hay người gửi nào chạy trên luồng loop',
    not calls_on_loop,
    calls_on_loop[:8],
)
check(
    'chat riêng: lần đầu chờ, tin của chủ gỡ chờ, xét lại thành nói, người gửi được gọi đúng một lần',
    first_verdict['verdict'] == 'wait'
    and len(released) == 1
    and [r['verdict'] for r in rejudged] == ['speak']
    and delivered == [('speak', DM_DRAFT, 'send')],
    (first_verdict, released, rejudged, delivered),
)
dm_waits = dm_world.js.waits_of(dm_agent)
check(
    "chat riêng: lần chờ khép lại ở 'rejudged'",
    [w['status'] for w in dm_waits] == ['rejudged'],
    dm_waits,
)
dm_rows = judge_batch_rows(dm_world)
check(
    'chat riêng: hai dòng judge_batch (lần đầu và lần xét lại), cả hai chốt ok',
    len(dm_rows) == 2 and all(r['status'] == 'ok' for r in dm_rows),
    dm_rows,
)


# ---- 2. Huỷ ngay sau khi giữ chỗ: dòng sổ được hoàn, không gọi engine ----

cancel_world = World('loop-cancel', enabled=('lan', 'minh', 'hoa'), roles=REVENUE_ROLES)
cancel_world.runner._bind_loop()
cancel_submit = cancel_world.runner.submit(
    cancel_world.team_id, TEAM_QUESTION, client_msg_id='loop-3'
)
cancel_ctx = cancel_world.runner._judge_message_ctx(
    cancel_world.team_id, int(cancel_submit['message_id']), TEAM_QUESTION, []
)
slot_reserved = threading.Event()
real_reserve = cancel_world.ledger.reserve


def reserve_and_signal(*args, **kwargs):
    result = real_reserve(*args, **kwargs)
    slot_reserved.set()
    return result


async def cancel_flow():
    judging = asyncio.ensure_future(cancel_world.judge.judge_team_message(cancel_ctx))
    while not slot_reserved.is_set():
        await asyncio.sleep(0.005)
    await asyncio.sleep(0.05)  # lúc này lô đang đọc ca (bị làm chậm), chỗ đã được giữ
    judging.cancel()
    try:
        await judging
    except asyncio.CancelledError:
        return 'cancelled'
    return 'finished'


cancel_patches = [
    patch.object(cancel_world.ledger, 'reserve', side_effect=reserve_and_signal),
    slow_patch(cancel_world.js, 'cases', 0.4),
]
gap, outcome = run_patched(cancel_patches, cancel_flow)
cancel_rows = judge_batch_rows(cancel_world)
check(
    'huỷ lô sau khi giữ chỗ: lô dừng, dòng judge_batch được hoàn, engine không chạy',
    outcome == 'cancelled'
    and len(cancel_rows) == 1
    and cancel_rows[0]['status'] == 'refunded'
    and not cancel_world.jeng.prompts,
    (outcome, cancel_rows, len(cancel_world.jeng.prompts)),
)
check('huỷ lô: loop vẫn không bị chặn', gap < MAX_GAP_MS, gap)


# ---- 3. Nhịp pulse khi mọi hàm của host đều chậm ----

PULSE_DIR = Path(tempfile.mkdtemp(prefix='naota-t3-loop-pulse-'))
pulse_store = RS.GoalStore(PULSE_DIR / 'resonance.sqlite3')
pulse_owner = RS.Principal('owner', 'owner', str(PULSE_DIR))
pulse_agent = pulse_store.agent_set_enabled(pulse_owner, 'a0', True)['agent_key']
START = time.time()
AP.set_state(pulse_store, pulse_agent, '*', 'on', at=START)
pulse_context = f'dm:{pulse_agent}'
AP.ensure_row(pulse_store, pulse_agent, pulse_context, at=START)
with pulse_store._Tx(pulse_store) as tx:
    tx.execute(
        'UPDATE agent_pulse SET next_due_at=? WHERE agent_key=? AND context_ref=?',
        (START - 1, pulse_agent, pulse_context),
    )
tally = {'proposed': [], 'engine': 0, 'projected': 0, 'snapshots': 0}
PROPOSAL = {
    'action': 'propose',
    'source_ref': 'task:t1',
    'title': 'Cập nhật việc cũ',
    'brief': 'Việc cũ chưa cập nhật',
}
STALE_JOB = {'source_ref': 'task:t1', 'version': '1', 'kind': 'stale_job', 'summary': 'Việc cũ'}


def fake_engine_for(key, ctx, purpose):
    async def fake_run(request):
        await request['engine_started']()
        tally['engine'] += 1
        return {'text': json.dumps(PROPOSAL), 'tokens_in': 1, 'tokens_out': 1}

    return 'fake', 'fake-model', fake_run


def count_projection():
    tally['projected'] += 1


def take_busy_snapshot():
    tally['snapshots'] += 1
    return lambda key: False


def record_proposal(key, ctx, item, src):
    tally['proposed'].append((key, ctx, item, src))
    return 'msg:9'


deps = H.PulseHostDeps(
    store=delayed(lambda: pulse_store, CONNECT_DELAY, 'store'),
    agents=delayed(lambda: [{'agent_key': pulse_agent, 'brain_id': str(PULSE_DIR)}], name='agents'),
    contexts=delayed(lambda key: [f'dm:{key}'], name='contexts'),
    busy=delayed(lambda key: False, name='busy'),
    busy_snapshot=delayed(take_busy_snapshot, name='busy_snapshot'),
    try_busy=delayed(lambda key, tok: True, name='try_busy'),
    release_busy=delayed(lambda key, tok: None, name='release_busy'),
    opportunities=delayed(lambda key, ctx, iv: [STALE_JOB], name='opportunities'),
    persona=delayed(lambda key: 'Bạn là trợ lý.', name='persona'),
    engine_for=delayed(fake_engine_for, name='engine_for'),
    can_enqueue=delayed(lambda key, ctx: False, name='can_enqueue'),
    propose=delayed(record_proposal, name='propose'),
    interacted=delayed(lambda p: False, name='interacted'),
    project_pending=delayed(count_projection, name='project_pending'),
    clock=lambda: START + 1,
    spawn=asyncio.ensure_future,
)
host = H.PulseHost(deps, budget=delayed(lambda key, purpose, at=None: (True, ''), name='budget'))
calls_on_loop.clear()


async def pulse_flow():
    summary = await host.tick()
    await host.wait_idle(60)
    return summary


gap, tick_summary = run_patched(
    [slow_patch(pulse_store, '_conn', CONNECT_DELAY, 'resonance._conn')], pulse_flow
)
check('nhịp pulse, kho và host chậm: loop không bị chặn quá 100 ms', gap < MAX_GAP_MS, gap)
check(
    'nhịp pulse: không có hàm kho hay hàm host nào chạy trên luồng loop',
    not calls_on_loop,
    calls_on_loop[:8],
)
with closing(pulse_store._conn()) as conn:
    scan_rows = conn.execute("SELECT status FROM agent_calls WHERE purpose='scan'").fetchall()
    scans = [dict(r) for r in scan_rows]
check(
    'nhịp pulse vẫn đúng: chiếu outbox một lần, thức một lần, một lượt quét chốt ok, một đề xuất',
    tally['projected'] == 1
    and tick_summary.get('claims') == 1
    and tally['engine'] == 1
    and scans == [{'status': 'ok'}]
    and len(tally['proposed']) == 1,
    (tally, tick_summary, scans),
)
check(
    'nhịp pulse: trạng thái bận đọc một lần cho cả nhịp (busy_snapshot), không hỏi busy từng agent',
    tally['snapshots'] == 1,
    tally,
)


# ---- 4. Bộ chiếu: không chiếu lại dòng done, chỉ ghi trạng thái thật sự đổi ----

projector_world = World('loop-projector', enabled=('lan', 'minh', 'hoa'))
team_session = projector_world.team['session_id']
reaction_log_ids = []
for index, slug in enumerate(('lan', 'minh', 'hoa') * 2):
    agent_key = projector_world.k(slug)
    message_id, _ = projector_world.ss.append_team_message(
        team_session, 'assistant', f'Trả lời {index}', author_kind='agent', author_ref=agent_key
    )
    saved = projector_world.tm.set_reaction_ex(
        team_id=projector_world.team_id,
        session_id=team_session,
        message_id=message_id,
        agent_key=agent_key,
        task_id=None,
        content_sha='x',
        value='like',
        reasons=[],
        comment='',
        nonce=f'n{index}',
    )
    reaction_log_ids.append(saved['log_id'])
projector_world.pj.project_pending()


def first_column(conn, sql):
    return [row[0] for row in conn.execute(sql).fetchall()]


with closing(projector_world.tm._conn()) as conn:
    effect_states = first_column(conn, 'SELECT effect_state FROM team_reaction_log')
    reaction_statuses = first_column(conn, 'SELECT status FROM team_reactions')
check(
    'bộ chiếu: nhịp đầu chiếu cả sáu dòng (done), reaction ở trạng thái chờ xem xét',
    effect_states == ['done'] * 6 and reaction_statuses == ['pending_review'] * 6,
    (effect_states, reaction_statuses),
)

call_counts = {}


def counting_patch(owner, attr):
    original = getattr(owner, attr)

    def counted(*args, **kwargs):
        call_counts[attr] = call_counts.get(attr, 0) + 1
        return original(*args, **kwargs)

    return patch.object(owner, attr, side_effect=counted)


projector, team_store = projector_world.pj, projector_world.tm
watched = [counting_patch(projector, name) for name in ('_apply', 'project')]
watched += [
    counting_patch(team_store, name)
    for name in (
        'set_reaction_status',
        'reaction_log_row',
        'reaction_of',
        'open_reaction_rows',
        'reaction_log_rows',
        'mark_reaction_effects',
    )
]
with ExitStack() as stack:
    for item in watched:
        stack.enter_context(item)
    second_events = projector.project_pending()
    third_events = projector.project_pending()
check(
    'bộ chiếu: hai nhịp liền nhau không chiếu lại dòng done (không _apply, project, mark)',
    not call_counts.get('_apply')
    and not call_counts.get('project')
    and not call_counts.get('mark_reaction_effects'),
    call_counts,
)
check(
    'bộ chiếu: không ghi lại trạng thái giữ nguyên, không có gói WS thừa',
    not call_counts.get('set_reaction_status') and second_events == [] and third_events == [],
    (call_counts, second_events, third_events),
)
check(
    'bộ chiếu: đối soát đọc theo lô (mỗi nhịp một câu reaction, một câu nhật ký), không đọc lẻ từng dòng',
    call_counts.get('open_reaction_rows') == 2
    and call_counts.get('reaction_log_rows') == 2
    and not call_counts.get('reaction_log_row')
    and not call_counts.get('reaction_of'),
    call_counts,
)


# Nhận một lý do (sang trạng thái xem xét): chỉ reaction gắn với lý do đó được ghi lại.
def reason_of(log_id):
    refs = team_store.reaction_log_row(log_id)['effect_refs'] or {}
    return int(refs.get('reason_id') or 0)


claimed_reason = int(team_store.reaction_log_row(reaction_log_ids[0])['effect_refs']['reason_id'])
claim = AL.WakeReasons(projector_world.gs).claim(
    claimed_reason, purpose='reaction_review', obligation=False
)
call_counts.clear()
with counting_patch(team_store, 'set_reaction_status'):
    review_events = projector.project_pending()
with closing(team_store._conn()) as conn:
    status_by_log = {
        int(row[0]): row[1]
        for row in conn.execute('SELECT log_id, status FROM team_reactions').fetchall()
    }
affected = [log_id for log_id in reaction_log_ids if reason_of(log_id) == claimed_reason]


def expected_status(log_id):
    return 'reviewing' if log_id in affected else 'pending_review'


check(
    "bộ chiếu: lý do đổi trạng thái thì chỉ reaction của lý do đó chuyển 'reviewing'",
    claim['outcome'] == 'claimed'
    and call_counts.get('set_reaction_status') == len(affected)
    and all(status_by_log[log_id] == expected_status(log_id) for log_id in reaction_log_ids)
    and len(review_events) == len(affected),
    (claim['outcome'], call_counts, status_by_log, affected, len(review_events)),
)


# ---- 5. Qua main.py: route reaction chat riêng và lần thức nhịp cuối lượt (review T3 P P2-3) ----
import httpx  # noqa: E402
import main  # noqa: E402


def refuse_real_engine(*args, **kwargs):
    raise AssertionError('test không được dựng engine thật')


main.team_engine.build = refuse_real_engine
main._team_engine_for = refuse_real_engine
main._pulse_engine_for = refuse_real_engine
session_store = main.get_store()
dm_session = session_store.create_session(brain='brain', channel='web')
dm_message = session_store.append_message(dm_session, 'assistant', 'Câu trả lời để thả cảm xúc')
SLOWED_SESSION_METHODS = (
    'get_session',
    'message_row',
    'dm_nonce_owner',
    'set_dm_reaction',
    'dm_reaction_of',
    'report_receipt_by_message',
)
REACTION_URL = f'/sessions/{dm_session}/messages/{dm_message}/reaction'


async def post_reaction(body):
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url='http://127.0.0.1:8080') as client:
        return await client.post(REACTION_URL, json=body)


# FastAPI dựng bảng route lười ở request đầu (khoảng 270 ms trên luồng loop, không thuộc mã T3;
# review T3 vòng 2 P2-3). Gửi trước một request hỏng (400, không ghi gì) rồi mới đo, ngưỡng không đổi.
warmup = asyncio.run(post_reaction({'value': 'khong-co'}))
check(
    'làm nóng route trước khi đo: request hỏng bị từ chối, không có reaction nào được ghi',
    warmup.status_code == 400 and session_store.dm_reaction_of(dm_session, dm_message) is None,
    (warmup.status_code, warmup.text[:200]),
)
calls_on_loop.clear()


async def reaction_flow():
    return await post_reaction({'value': 'like', 'reasons': [], 'nonce': 'loop-react-1'})


gap, response = run_patched(
    [slow_patch(session_store, name, name=name) for name in SLOWED_SESSION_METHODS], reaction_flow
)
check(
    'route reaction chat riêng: trả 200 và đã ghi reaction',
    response.status_code == 200 and response.json().get('ok'),
    response.text[:300],
)
check('route reaction chat riêng, kho chậm: loop không bị chặn quá 100 ms', gap < MAX_GAP_MS, gap)
check(
    'route reaction chat riêng: không có hàm kho nào chạy trên luồng loop',
    not calls_on_loop,
    calls_on_loop[:8],
)

calls_on_loop.clear()


async def wake_flow():
    # Gọi đồng bộ y như cuối lượt chat trong websocket_endpoint.
    main._pulse_wake_dm('brain', 'khong-co')
    await asyncio.sleep(0.4)
    return True


gap, _ = run_patched([slow_patch(main, '_pulse_store', name='pulse_store')], wake_flow)
check(
    'thức nhịp chat riêng cuối lượt chat: kho chạy ở luồng phụ, loop không bị chặn',
    gap < MAX_GAP_MS and not calls_on_loop,
    (gap, calls_on_loop[:4]),
)

finish()
