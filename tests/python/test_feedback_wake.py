"""T2: phản hồi sinh lý do thức theo đúng luật Cộng hưởng (GOAL 12 ca 5, 25; thiết kế mục 2, 3.3, 4.3).

Chạy: python tests/run.py feedback_wake -v

Dùng kho thật trên SQLite tạm và bộ chạy nhóm thật, nhưng engine là đồ GIẢ: nó đếm lượt gọi model,
và số đó phải luôn bằng 0 vì reaction không bao giờ gọi model.
- Cộng hưởng tắt: `stored_only`, không có lý do nào (cả chat riêng lẫn nhóm).
- Cộng hưởng bật: N lần bấm gom thành MỘT lý do, 0 lượt model; ba lần đổi trên một tin vẫn là một
  lý do một nguồn.
- Bật lại không phát lại phản hồi cũ (kể cả dòng còn chờ chiếu từ lúc tắt); phản hồi mới sau mốc
  bật lại thì có lý do.
- Tin gắn goal: chỉ có lý do `feedback` của goal ở A2, không có lý do lớp 3 (một sự kiện không
  sinh ba lượt).
- Emoji không đổi trạng thái việc hay goal, không đổi ưu tiên, không cấp quyền gì (cả chat riêng).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import itertools
import os
import time
from contextlib import closing
from pathlib import Path
from tempfile import mkdtemp
from types import SimpleNamespace

os.environ['NAOTA_STATE_DIR'] = mkdtemp(prefix='naota-fb-wake-')
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
SCRATCH = Path(mkdtemp(prefix='naota-fb-wake-w-'))

import agent_ledger  # noqa: E402
import sessions  # noqa: E402
import task_store  # noqa: E402
import team_store  # noqa: E402
from feedback_projector import FeedbackProjector  # noqa: E402
from resonance_store import GoalStore, Principal  # noqa: E402
from team_runner import TeamRunner  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(f"{'ok  ' if cond else 'FAIL'} {name}{detail}")
    if not cond:
        failures.append(name)


class CountingEngine:
    """Stands in for every model; each request it receives is one model call."""

    def __init__(self):
        self.calls = []

    def engine_for(self, team, key, role):
        async def answer(request):
            self.calls.append(request)
            return {'text': 'ok'}

        return 'fake', 'fake', answer


_world_numbers = itertools.count(1)


def world(label, enabled):
    """Fresh stores in their own folder, one agent "viet" (Resonance on or off), a team it leads
    and its private chat, all wired to a real projector and team runner over a counting engine."""
    folder = SCRATCH / f'{next(_world_numbers):02d}-{label}'
    folder.mkdir()
    w = SimpleNamespace(folder=folder, engine=CountingEngine())
    w.goals = GoalStore(folder / 'resonance.sqlite3')
    w.chats = sessions.SessionStore(db_path=folder / 'chat.db')
    w.tasks = task_store.TaskStore(folder / 'kanban.sqlite3')
    w.teams = team_store.TeamStore(folder / 'team.sqlite3')
    w.owner = Principal('owner', 'owner', str(folder))
    w.agent = w.goals.agent_register(w.owner, 'viet')
    if enabled:
        w.agent = w.goals.agent_set_enabled(w.owner, 'viet', True)
    w.key = w.agent['agent_key']
    w.projector = FeedbackProjector(
        resonance=lambda: w.goals,
        sessions=lambda: w.chats,
        teams=lambda: w.teams,
        team_view=lambda t, s, m: w.runner.team_message_view(t, s, m),
    )
    w.runner = TeamRunner(
        teams=w.teams,
        tasks=w.tasks,
        sessions=w.chats,
        engine_for=w.engine.engine_for,
        publish=lambda event: None,
        agent_info=lambda root, key: {'slug': key, 'name': key, 'system': ''},
        projector=w.projector,
    )
    team_id = team_store.new_team_id()
    team_sid = w.chats.create_session(brain=str(folder), channel=f'team:{team_id}')
    w.teams.create_team(str(folder), 'Đội', '', team_sid, team_id=team_id)
    w.teams.add_member(team_id, w.key, 'viet')
    w.teams.set_leader(team_id, w.key)
    w.team = w.teams.get(team_id)
    w.dm_sid = w.chats.create_session(brain=str(folder), channel='agent:viet')
    w.wake = agent_ledger.WakeReasons(w.goals)
    return w


def dm_react(w, mid, nonce, value='like', goal_id=''):
    """The owner reacts in the agent's private chat, then the projector handles that row."""
    row = w.chats.set_dm_reaction(
        w.dm_sid, mid, value=value, nonce=nonce, agent_key=w.key, goal_id=goal_id
    )
    w.projector.project('dm', row['log_id'])
    return row


def post_in_team(w, author, text):
    message_id, _ = w.chats.append_team_message(
        w.team['session_id'], 'assistant', text, author_kind='agent', author_ref=author
    )
    return message_id


def dm_status(w, mid):
    return w.chats.dm_reaction_of(w.dm_sid, mid)['status']


def team_reaction(w, mid, *reactor):
    return w.teams.reaction_of(w.team['session_id'], mid, *reactor)


def no_model_calls(w):
    return w.engine.calls == [] and agent_ledger.CallLedger(w.goals).rows() == []


# Cộng hưởng đang tắt.
w = world('off', enabled=False)
replies = [w.chats.append_message(w.dm_sid, 'assistant', f'Câu {n}') for n in range(3)]
for n, mid in enumerate(replies):
    dm_react(w, mid, f'off{n}', 'love')
team_post = post_in_team(w, w.key, 'Tin nhóm')
w.runner.react(w.team['team_id'], team_post, 'angry', reasons=['wrong_facts'], nonce='toff')
check(
    "Cộng hưởng tắt (chat riêng): 'Đã nhận, chỉ lưu'",
    {dm_status(w, mid) for mid in replies} == {'stored_only'},
)
check('Cộng hưởng tắt (nhóm): stored_only', team_reaction(w, team_post)['status'] == 'stored_only')
check(
    'Cộng hưởng tắt: KHÔNG lý do thức nào, không lượt model',
    w.wake.reasons() == [] and no_model_calls(w),
)

# Còn một dòng chờ chiếu từ lúc tắt (bộ chiếu chưa chạy tới), rồi bật lại Cộng hưởng.
waiting_mid = w.chats.append_message(w.dm_sid, 'assistant', 'Câu chờ chiếu')
waiting = w.chats.set_dm_reaction(
    w.dm_sid, waiting_mid, value='sad', nonce='off-pending', agent_key=w.key
)
time.sleep(0.01)
w.goals.agent_set_enabled(w.owner, 'viet', True)
check('bật lại: ghi resumed_at vào agent_pulse', (w.goals.resumed_at(w.key) or 0) > 0)
w.projector.project_pending()
check(
    'bật lại KHÔNG phát lại: phản hồi trước mốc (kể cả dòng còn chờ chiếu) không tạo lý do',
    w.wake.reasons() == []
    and dm_status(w, waiting_mid) == 'stored_only'
    and w.chats.dm_reaction_log_row(waiting['log_id'])['effect_state'] == 'done',
)
why = w.chats.dm_reaction_of(w.dm_sid, waiting_mid)['status_reason']
check(
    'smoke T2: phản hồi có trước lúc bật lại ghi đúng lý do (không nói Cộng hưởng đang tắt)',
    any(phrase in why for phrase in ('trước lúc bật lại', 'before Resonance'))
    and 'đang tắt' not in why,
    why,
)
fresh_mid = w.chats.append_message(w.dm_sid, 'assistant', 'Câu sau khi bật')
dm_react(w, fresh_mid, 'on-new', 'love')
reasons = w.wake.reasons()
check(
    'phản hồi mới sau mốc bật lại: đúng một lý do một nguồn',
    len(reasons) == 1 and len(w.wake.sources(reasons[0]['id'])) == 1,
    reasons,
)
w.goals.agent_set_enabled(w.owner, 'viet', False)
check(
    'tắt Cộng hưởng: nhịp về off',
    'off' in [pulse['state'] for pulse in w.goals.pulse_rows(w.key)],
)

# Cộng hưởng bật: phản hồi được gom lại, không gọi model.
w = world('on', enabled=True)
EMOJIS = ('like', 'love', 'haha', 'wow', 'sad', 'angry')
replies = [w.chats.append_message(w.dm_sid, 'assistant', f'Đoạn {n}') for n in range(6)]
for n, (mid, emoji) in enumerate(zip(replies, EMOJIS)):
    dm_react(w, mid, f'on{n}', emoji)
reasons = w.wake.reasons(agent_key=w.key)
check(
    '6 lần bấm trên 6 tin: MỘT lý do chờ gom 6 nguồn',
    len(reasons) == 1
    and reasons[0]['status'] == 'pending'
    and len(w.wake.sources(reasons[0]['id'])) == 6,
    reasons,
)
check('không lượt model nào, không dòng sổ lượt nào', no_model_calls(w))
check(
    "mọi reaction: 'Chờ xem xét'",
    {dm_status(w, mid) for mid in replies} == {'pending_review'},
)
flipped = w.chats.append_message(w.dm_sid, 'assistant', 'Một tin đổi nhiều lần')
for n, emoji in enumerate(('like', 'sad', 'angry')):
    dm_react(w, flipped, f'chg{n}', emoji)
live_for_flipped = [
    src
    for src in w.wake.sources(reasons[0]['id'], live_only=True)
    if src['group_ref'].endswith(f':{flipped}:owner')
]
check(
    'ba lần đổi trên MỘT tin: vẫn một lý do, đúng một nguồn sống cho tin đó',
    len(w.wake.reasons(status='pending')) == 1 and len(live_for_flipped) == 1,
)
# Trong nhóm: một lý do riêng theo ngữ cảnh team:<id>.
team_a = post_in_team(w, w.key, 'Tin nhóm A')
team_b = post_in_team(w, w.key, 'Tin nhóm B')
w.runner.react(w.team['team_id'], team_a, 'love', nonce='t1')
w.runner.react(w.team['team_id'], team_b, 'like', axis='should_silent', nonce='t2')
team_reasons = w.wake.reasons(context_ref=f"team:{w.team['team_id']}")
check(
    'nhóm: một lý do gom hai tin ở ngữ cảnh team:<id>, tách khỏi chat riêng',
    len(team_reasons) == 1
    and len(w.wake.sources(team_reasons[0]['id'])) == 2
    and len(w.wake.reasons(status='pending')) == 2,
    team_reasons,
)
silent_axis = team_reaction(w, team_b)
check(
    'trục nói/im lưu riêng khỏi lý do chất lượng',
    (silent_axis['axis'], silent_axis['reasons']) == ('should_silent', []),
)
check(
    'nhóm: không lượt model, không lượt nhóm nào',
    w.engine.calls == [] and w.teams.turns(w.team['team_id']) == [],
)
# Agent thả reaction lên tin của đồng đội: không sinh lý do, không vào ước lượng.
teammate = w.goals.agent_register(w.owner, 'minh')
w.teams.add_member(w.team['team_id'], teammate['agent_key'], 'minh')
teammate_post = post_in_team(w, teammate['agent_key'], 'Tin của Minh')
count_before = len(w.wake.reasons())
w.runner._agent_react(
    w.team['team_id'],
    w.key,
    {'op': 'react', 'message_id': teammate_post, 'value': 'love'},
    [],
    'turnX#rx0',
)
check(
    'reaction của trưởng nhóm agent: không tạo lý do thức nào',
    len(w.wake.reasons()) == count_before
    and team_reaction(w, teammate_post, f'agent:{w.key}')['source_kind'] == 'leader',
)

# Tin gắn goal: chỉ đi đường A2.
w = world('goal', enabled=True)
with w.goals._Tx(w.goals) as tx:
    tx.execute(
        'INSERT INTO goals(id,brain_id,owner,revision,status,idempotency_key,output_root,budget_calls,calls_used,'
        "created_at,updated_at) VALUES('g1',?,'o',1,'active','k','x',10,0,0,0)",
        (str(w.folder),),
    )
    tx.execute(
        "INSERT INTO goal_agents(goal_id,brain_id,agent_key,created_at) VALUES('g1',?,?,0)",
        (str(w.folder), w.key),
    )


def goal_query(sql, *args):
    with closing(w.goals._conn()) as conn:
        return [dict(row) for row in conn.execute(sql, args)]


report_mid = w.chats.append_message(
    w.dm_sid, 'assistant', 'Báo cáo mục tiêu', report={'key': 'outbox:1', 'goal_id': 'g1'}
)
first = dm_react(w, report_mid, 'g-1', 'love', goal_id='g1')
a2 = goal_query("SELECT * FROM wake_reasons WHERE goal_id='g1' AND code='feedback'")
check(
    'tin gắn goal: một lý do feedback của goal ở A2 (source_ref rx:dm:<id>)',
    len(a2) == 1
    and (a2[0]['source_ref'], a2[0]['state']) == (f"rx:dm:{first['log_id']}", 'pending'),
    a2,
)
check('tin gắn goal: KHÔNG lý do lớp 3 (một lý do, không ba)', w.wake.reasons() == [])
check("tin gắn goal: reaction 'Chờ xem xét'", dm_status(w, report_mid) == 'pending_review')
second = dm_react(w, report_mid, 'g-2', 'sad', goal_id='g1')
states = {
    row['source_ref']: row['state']
    for row in goal_query("SELECT * FROM wake_reasons WHERE goal_id='g1'")
}
check(
    'đổi reaction trên tin gắn goal: nguồn cũ superseded, nguồn mới chờ',
    (states.get(f"rx:dm:{first['log_id']}"), states.get(f"rx:dm:{second['log_id']}"))
    == ('superseded', 'pending'),
    states,
)
goal_row = goal_query("SELECT status, paused, calls_used, run_state FROM goals WHERE id='g1'")[0]
check(
    'emoji không đổi trạng thái goal, không tính lượt, không tạm dừng/chốt',
    goal_row == {'status': 'active', 'paused': 0, 'calls_used': 0, 'run_state': 'ready'},
    goal_row,
)

# Review T2 vòng 2 (cùng lỗi P2-1 ở A2): một nguồn đang thuộc lượt goal chưa chốt thì bị đổi, rồi
# lượt đó bị huỷ: nguồn cũ không được quay về chờ bên cạnh nguồn mới. Lượt goal "đang chạy" được
# giả lập đúng như A2 ghi: `served` kèm `settled_by = <mã lượt>`.
with w.goals._Tx(w.goals) as tx:
    tx.execute(
        "UPDATE wake_reasons SET state='served', settled_by='act_run' WHERE goal_id='g1' AND source_ref=?",
        (f"rx:dm:{second['log_id']}",),
    )
third = dm_react(w, report_mid, 'g-3', 'wow', goal_id='g1')
# Đúng câu lệnh mà đường huỷ lượt goal (_refund_not_run) dùng để trả lý do về chờ.
with w.goals._Tx(w.goals) as tx:
    tx.execute(
        "UPDATE wake_reasons SET state='pending', settled_at=NULL, settled_by='' WHERE goal_id=? AND "
        "state='served' AND settled_by=?",
        ('g1', 'act_run'),
    )
still_pending = sorted(
    row['source_ref']
    for row in goal_query("SELECT * FROM wake_reasons WHERE goal_id='g1' AND state='pending'")
)
check(
    'review T2 vòng 2: đổi reaction khi lượt goal đang chạy rồi lượt đó huỷ: chỉ nguồn mới chờ, nguồn cũ không sống lại',
    still_pending == [f"rx:dm:{third['log_id']}"],
    still_pending,
)

# Emoji không đổi việc, ưu tiên hay quyền (trong nhóm).
w = world('effects', enabled=True)
job = w.runner.submit(w.team['team_id'], 'Việc', as_job=True, client_msg_id='j')['task_id']
result_post = post_in_team(w, w.key, 'Kết quả')


def side_effects():
    task = w.tasks.get_task(job)
    return (
        task['status'],
        task.get('priority'),
        w.tasks.team_queue(w.team['team_id'])['version'],
        w.teams.active_authority(w.team['team_id']),
        w.goals.agent_any(w.key)['config_version'],
    )


snapshot = side_effects()
for n, emoji in enumerate((*EMOJIS, 'none')):
    w.runner.react(
        w.team['team_id'], result_post, emoji, reasons=['on_point'], comment='tốt', nonce=f'e{n}'
    )
afterwards = side_effects()
check(
    'emoji không đổi trạng thái việc, ưu tiên, hàng đợi, quyền, cấu hình agent',
    snapshot == afterwards,
    (snapshot, afterwards),
)
check(
    'emoji không mở lượt, không gọi model',
    w.engine.calls == [] and w.teams.turns(w.team['team_id']) == [],
)

print(f"\n{'FAIL' if failures else 'PASS'} - test_feedback_wake: {len(failures)} lỗi")
raise SystemExit(1 if failures else 0)
