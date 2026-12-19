"""T3 review, part P: the cheap and safe P3 fixes for the agent pulse.

    python tests/run.py t3_fix_pulse_p3 -v

What is pinned here:
1. The owner's `max_tier` ceiling holds on wake, on a new row, on reset and on switching back on.
2. The 15 minute claim lease outlives one scan pass, and a scan ends before the ledger calls a
   reservation stale.
3. `ledger_busy` hands the slot back at once, and the "Chờ hạn mức" flag clears when budget is back.
4. A model that names a source it was never shown gets `none` (bad_source) and blocks nothing.
5. `record_contrib` never brings a voided row back to life.
6. The pulse route only accepts teams the agent belongs to (or already has a row for).
7. Layer 3 wake reasons are served by spending priority (`sort_by_priority`).
8. Cancelling or editing after a synthesised result splits the signal the 6.5 way.
Real stores, a frozen clock and a stand-in engine; no real model is called.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-fix-pp3-')
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
WORK_DIR = Path(tempfile.mkdtemp(prefix='naota-fix-pp3-w-'))

import agent_ledger  # noqa: E402
import agent_pulse  # noqa: E402
import agent_pulse_host as pulse_host  # noqa: E402
import feedback_projector  # noqa: E402
import resonance_store  # noqa: E402
import sessions  # noqa: E402
import task_store  # noqa: E402
import team_runner  # noqa: E402
import team_store  # noqa: E402

DAY = 86400.0
START = 2_000_000_000.0
failures = []


def check(label, passed, detail=''):
    tail = f'  {str(detail)[:400]}' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failures.append(label)


store_count = 0


def fresh_store():
    """A new resonance store in its own folder with agent a0 enabled and its pulse on."""
    global store_count
    store_count += 1
    folder = WORK_DIR / f'{store_count:02d}'
    folder.mkdir()
    goal_store = resonance_store.GoalStore(folder / 'resonance.sqlite3')
    owner = resonance_store.Principal('owner', 'owner', str(folder))
    agent = goal_store.agent_set_enabled(owner, 'a0', True)['agent_key']
    agent_pulse.set_state(goal_store, agent, '*', 'on', at=START)
    return goal_store, agent, folder


def write_pulse(goal_store, sql, params):
    with goal_store._Tx(goal_store) as cursor:
        cursor.execute(sql, params)


def tier_of(goal_store, agent, context):
    return agent_pulse.row(goal_store, agent, context)['tier']


# ---- 1. the max_tier ceiling ----
ceiling_store, ceiling_agent, _folder = fresh_store()
direct = f'dm:{ceiling_agent}'
agent_pulse.ensure_row(ceiling_store, ceiling_agent, direct, at=START)
agent_pulse.set_max_tier(ceiling_store, ceiling_agent, 5, at=START)
write_pulse(
    ceiling_store,
    "UPDATE agent_pulse SET tier=6, state='slowed' WHERE agent_key=? AND context_ref=?",
    (ceiling_agent, direct),
)
agent_pulse.wake(ceiling_store, ceiling_agent, direct, 'owner_message', at=START + 10)
check(
    'thức lại khi trần B5: về B5, không về B3',
    tier_of(ceiling_store, ceiling_agent, direct) == 5,
    agent_pulse.row(ceiling_store, ceiling_agent, direct),
)
agent_pulse.ensure_row(ceiling_store, ceiling_agent, 'team:new', at=START + 20)
check(
    'dòng mới khi trần B5: bắt đầu ở B5',
    tier_of(ceiling_store, ceiling_agent, 'team:new') == 5,
    agent_pulse.row(ceiling_store, ceiling_agent, 'team:new'),
)
agent_pulse.reset(ceiling_store, ceiling_agent, 'team:new', at=START + 30)
check('đặt lại khi trần B5: về B5', tier_of(ceiling_store, ceiling_agent, 'team:new') == 5)
agent_pulse.set_state(ceiling_store, ceiling_agent, '*', 'off', at=START + 40)
agent_pulse.set_state(ceiling_store, ceiling_agent, '*', 'on', at=START + 50)
check(
    'bật lại khi trần B5: mọi ngữ cảnh về B5',
    all(tier_of(ceiling_store, ceiling_agent, ctx) == 5 for ctx in (direct, 'team:new')),
)

# ---- 2. lease against the scan deadline ----
lease = agent_pulse.CLAIM_S
scan_limit = pulse_host.SCAN_TIMEOUT_S
check(
    'lease 15 phút; lượt quét kết thúc trước lease và trước mốc đối soát sổ lượt',
    lease >= 900 and scan_limit < lease and scan_limit < agent_ledger.STALE_RESERVED_S,
    (lease, scan_limit, agent_ledger.STALE_RESERVED_S),
)


# ---- 3, 4 and 7: the pulse host ----
def build_host(goal_store, agent, model_reply, opportunities):
    """A PulseHost whose engine always answers `model_reply`; returns host, calls, proposals."""
    engine_calls = []
    proposals = []

    def engine_for(_agent, _ctx, _purpose):
        async def answer(request):
            await request['engine_started']()
            engine_calls.append(request)
            return {'text': model_reply}

        return 'fake', 'fake-model', answer

    def propose(_agent, _ctx, _item, source):
        proposals.append(source)
        return 'msg:1'

    deps = pulse_host.PulseHostDeps(
        store=lambda: goal_store,
        agents=lambda: [{'agent_key': agent, 'brain_id': ''}],
        contexts=lambda key: [f'dm:{key}'],
        try_busy=lambda _key, _token: True,
        release_busy=lambda _key, _token: None,
        opportunities=lambda _key, _ctx, _interval: list(opportunities),
        persona=lambda _key: '',
        engine_for=engine_for,
        propose=propose,
        clock=lambda: START + DAY,
        spawn=asyncio.ensure_future,
    )
    host = pulse_host.PulseHost(deps, budget=lambda _key, _purpose, at=None: (True, ''))
    return host, engine_calls, proposals


ONE_TASK = [{'source_ref': 'task:t1', 'version': '1', 'kind': 'x', 'summary': 'y'}]

busy_store, busy_agent, _ = fresh_store()
busy_ctx = f'dm:{busy_agent}'
agent_pulse.ensure_row(busy_store, busy_agent, busy_ctx, at=START)
write_pulse(
    busy_store,
    'UPDATE agent_pulse SET next_due_at=?, quota_wait=1 WHERE agent_key=? AND context_ref=?',
    (START + 5, busy_agent, busy_ctx),
)
busy_host, _busy_calls, _busy_props = build_host(
    busy_store, busy_agent, '{"action": "none"}', ONE_TASK
)
busy_claims, _reasons = busy_host._code_pass(START + DAY)
agent_ledger.CallLedger(busy_store).reserve(
    purpose='scan',
    reason_ref=busy_host._due_ref(busy_claims[0]),
    agent_key=busy_agent,
    context_ref=busy_ctx,
    obligation=False,
)
busy_out = asyncio.run(busy_host.wake_step(busy_claims[0]))
busy_row = agent_pulse.row(busy_store, busy_agent, busy_ctx)
released = not busy_row.get('claim_token') and busy_row.get('claim_until') is None
check(
    'ledger_busy: nhả lịch ngay (không giữ claim tới khi lease hết)',
    busy_out.get('outcome') == 'ledger_busy' and released and busy_row['next_due_at'] is not None,
    (busy_out, busy_row),
)
check(
    "hạn mức đã đủ: nhãn 'Chờ hạn mức' gỡ (không đứng mãi tới lượt quét thành công)",
    busy_row['quota_wait'] == 0,
    busy_row,
)

made_up_store, made_up_agent, _ = fresh_store()
made_up_ctx = f'dm:{made_up_agent}'
agent_pulse.ensure_row(made_up_store, made_up_agent, made_up_ctx, at=START)
write_pulse(
    made_up_store,
    'UPDATE agent_pulse SET next_due_at=? WHERE agent_key=? AND context_ref=?',
    (START + 5, made_up_agent, made_up_ctx),
)
invented_source = '{"action": "propose", "source_ref": "task:BIA", "title": "Việc", "brief": "b"}'
made_up_host, _made_up_calls, made_up_props = build_host(
    made_up_store, made_up_agent, invented_source, ONE_TASK
)
made_up_claims, _reasons = made_up_host._code_pass(START + DAY)
made_up_out = asyncio.run(made_up_host.wake_step(made_up_claims[0]))
made_up_reason = (made_up_out.get('result') or {}).get('reason')
check(
    'nguồn bịa: không đề xuất, kết quả none/bad_source',
    made_up_props == [] and made_up_reason == 'bad_source',
    (made_up_out, made_up_props),
)
check(
    'nguồn bịa: cơ hội thật task:t1 không bị khoá bởi đề xuất sai nguồn',
    not agent_pulse.proposal_blocked(made_up_store, made_up_agent, made_up_ctx, 'task:t1', '1'),
)

order_store, order_agent, _ = fresh_store()
order_ctx = f'dm:{order_agent}'
agent_pulse.ensure_row(order_store, order_agent, order_ctx, at=START)
wake_reasons = agent_ledger.WakeReasons(order_store)
wait_id = wake_reasons.add_source(order_agent, order_ctx, 'wait_unblocked', 'wait:1', now=START)
reaction_id = wake_reasons.add_source(
    order_agent, order_ctx, 'reaction_review', 'rx:dm:1', now=START + 1
)
for reason_code in ('wait_unblocked', 'reaction_review'):
    pulse_host.register_reason_handler(reason_code, lambda _host, _reason: None)
order_host, _order_calls, _order_props = build_host(
    order_store, order_agent, '{"action": "none"}', []
)
_claims, served = order_host._code_pass(START + DAY)
check(
    'lý do lớp 3 theo ưu tiên: reaction_review trước wait_unblocked dù đến sau',
    [reason['id'] for reason in served] == [reaction_id, wait_id],
    [reason['code'] for reason in served],
)

# ---- 5. record_contrib leaves a voided source dead ----
void_store, synth_agent, _ = fresh_store()
helper_agent = void_store.agent_set_enabled(
    resonance_store.Principal('owner', 'owner', str(WORK_DIR)), 'a1', True
)['agent_key']


def contribute(result_ref, at):
    return agent_pulse.record_contrib(
        void_store,
        source_ref='rx:team:9',
        result_ref=result_ref,
        synth=synth_agent,
        inputs=[helper_agent],
        context_ref='team:x',
        value='love',
        at=at,
    )


contribute('msg:1', START)
agent_pulse.void_signal(void_store, 'rx:team:9')
second_try = contribute('msg:2', START + 1)
all_signals = agent_pulse.signals(void_store, synth_agent) + agent_pulse.signals(
    void_store, helper_agent
)
revived = [
    signal
    for signal in all_signals
    if signal['source_ref'] == 'rx:team:9' and signal['status'] == 'live'
]
check(
    'nguồn đã void: phân bổ lại không hồi sinh dòng nào',
    second_try == {} and revived == [],
    (second_try, revived),
)

# ---- 6. the route refuses teams the agent is not in ----
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

route_store, route_agent, _route_folder = fresh_store()
agent_pulse.ensure_row(route_store, route_agent, 'team:mine', at=START)
app = FastAPI()
route_deps = pulse_host.PulseRouteDeps(
    brain_key=lambda brain: brain,
    agent_exists=lambda _root, _slug: True,
    agent_key=lambda _root, _slug: route_agent,
    store=lambda: route_store,
    seen_resolve=lambda *_args: [],
    contexts=lambda key: [f'dm:{key}', 'team:mine'],
)
pulse_host.register(app, route_deps)
client = TestClient(app)
outsider = client.post('/agents/a0/pulse/wake', json={'context_ref': 'team:unrelated'})
check(
    'route: nhóm agent không tham gia bị từ chối (400), không tạo dòng có lịch',
    outsider.status_code == 400
    and agent_pulse.row(route_store, route_agent, 'team:unrelated') is None,
    (outsider.status_code, outsider.text[:200]),
)
member = client.post('/agents/a0/pulse/reset', json={'context_ref': 'team:mine'})
check('route: nhóm đang tham gia vẫn làm được', member.status_code == 200, member.text[:200])

# ---- 8. cancelling after a synthesis follows the 6.5 split ----
team_goals = resonance_store.GoalStore(WORK_DIR / 'team-resonance.sqlite3')
owner = resonance_store.Principal('owner', 'owner', str(WORK_DIR))
members = {}
for slug in ('lan', 'minh', 'hoa'):
    members[slug] = team_goals.agent_set_enabled(owner, slug, True)['agent_key']
chat_store = sessions.SessionStore(db_path=WORK_DIR / 'chat.db')
kanban = task_store.TaskStore(WORK_DIR / 'kanban.sqlite3')
teams = team_store.TeamStore(WORK_DIR / 'team.sqlite3')
runner_ref = {}
projector = feedback_projector.FeedbackProjector(
    resonance=lambda: team_goals,
    sessions=lambda: chat_store,
    teams=lambda: teams,
    team_view=lambda team, session, message: runner_ref['runner'].team_message_view(
        team, session, message
    ),
)
runner = team_runner.TeamRunner(
    teams=teams,
    tasks=kanban,
    sessions=chat_store,
    engine_for=lambda *_args: None,
    publish=lambda _event: None,
    agent_info=lambda _root, key: {'slug': key, 'name': key, 'system': ''},
    projector=projector,
)
runner_ref['runner'] = runner
team_id = team_store.new_team_id()
team_session = chat_store.create_session(brain=str(WORK_DIR), channel=f'team:{team_id}')
teams.create_team(str(WORK_DIR), 'Đội', '', team_session, team_id=team_id)
for slug, agent in members.items():
    teams.add_member(team_id, agent, slug)
teams.set_leader(team_id, members['lan'])
job = runner.submit(team_id, 'Báo cáo', as_job=True, client_msg_id='j1')['task_id']
revision = kanban.get_task(job)['team_rev']


def finish_step(kind, agent, inputs, text):
    """Add one step for `agent`, post its message, mark it done; return the message id."""
    step = teams.add_step(job, team_id, kind, agent, revision, '', inputs)
    message_id, _ = chat_store.append_team_message(
        team_session,
        'assistant',
        text,
        author_kind='agent',
        author_ref=agent,
        task_id=job,
        step_id=step['step_id'],
    )
    teams.finish_step(step['step_id'], 'done', message_id, True)
    return message_id


def near(value, target):
    return abs(value - target) < 1e-9


minh_part = finish_step('work', members['minh'], [], 'Phần Minh')
hoa_part = finish_step('work', members['hoa'], [], 'Phần Hoà')
finish_step('synthesize', members['lan'], [minh_part, hoa_part], 'Tổng hợp')
shares = runner.result_shares(kanban.get_task(job))
check(
    'phần chia khi có bản tổng hợp: 0.4 / 0.4 cho người làm, 0.2 cho người tổng hợp (6.5)',
    near(shares.get(members['minh'], 0), 0.4)
    and near(shares.get(members['hoa'], 0), 0.4)
    and near(shares.get(members['lan'], 0), 0.2),
    shares,
)
runner.cancel_job(job, owner_cancel=True)
cancel_shares = {}
for agent in members.values():
    for signal in agent_pulse.signals(team_goals, agent):
        if signal['source_ref'] == f'cancel:{job}':
            cancel_shares[signal['agent_key']] = signal['share']
check(
    'chủ huỷ sau bản tổng hợp: tín hiệu -0,4 chia theo 6.5, không chia đều',
    near(cancel_shares.get(members['lan'], 0), 0.2)
    and near(cancel_shares.get(members['minh'], 0), 0.4),
    cancel_shares,
)

if failures:
    print(f'\n{len(failures)} FAIL')
    raise SystemExit(1)
print('\nOK')
