"""Kiểm lại trước khi phát hành (team-chat-0142, phần "Rà soát trước khi phát hành").

- Tab Công việc và huy hiệu việc lấy ghim của mọi phiên bằng MỘT lần đọc. Bản cũ mở một kết
  nối cho từng phiên: 20 trợ lý nhân 150 phiên mất 15 giây trên Windows.
- Việc giao qua nút Giao việc báo về một phiên chưa lưu trữ, phiên đã có tin được ưu tiên,
  và phải đúng mã trợ lý.
- Trần 10 phút chỉ áp cho lượt trả lời chat; bước của việc nhóm có trần riêng, rộng hơn.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sqlite3
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-prerelease-0142-')
WORK = Path(tempfile.mkdtemp(prefix='naota-prerelease-0142-w-'))

import agent_jobs  # noqa: E402
import resonance_store as RS  # noqa: E402
import sessions  # noqa: E402
import task_store  # noqa: E402
import team_runner as TR  # noqa: E402
import team_store  # noqa: E402

failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += f'  {str(detail)[:300]}'
    print(line)
    if not passed:
        failures.append(label)


BRAIN = str(WORK / 'brain')
CHANNEL = 'agent:lan'


def new_session_store(name):
    return sessions.SessionStore(WORK / name)


def open_session(store, *messages, archived=False):
    """Create a Lan chat in `store`, add user messages, and optionally archive it."""
    session = store.create_session(brain=BRAIN, engine='cli', channel=CHANNEL)
    for text in messages:
        store.append_message(session, 'user', text)
    if archived:
        store.archive(session, True)
    return session


# ---- ghim phiên: đọc một lần cho tất cả ----------------------------------------------------
chats = new_session_store('chat.db')
goals = RS.GoalStore(WORK / 'resonance.sqlite3')
owner = RS.Principal('owner', 'owner', BRAIN)
agents_dir = Path(BRAIN) / 'agents'
agents_dir.mkdir(parents=True)
(agents_dir / 'lan.md').write_text('---\nname: Lan\n---\nBạn là Lan.\n', encoding='utf-8')
lan_key = goals.agent_register(owner, 'lan')['agent_key']
lan_sessions = [open_session(chats) for _ in range(30)]
foreign = lan_sessions[3]
# Phiên đầu được ghim đúng mã của Lan.
goals.session_agent(BRAIN, lan_sessions[0], 'lan', 0)
# Phiên `foreign` thuộc một trợ lý cũ trùng slug nhưng khác mã.
with sqlite3.connect(goals.path) as connection:
    connection.execute(
        'INSERT INTO session_agents(session_id,brain_id,agent_key,by,created_at) VALUES(?,?,?,?,?)',
        (foreign, BRAIN, 'ag_khac', 'host', 1.0),
    )
pins = goals.session_pins(lan_sessions)
check(
    'session_pins đọc một lượt mà vẫn ra đúng ghim của từng phiên',
    pins.get(lan_sessions[0]) == lan_key and pins.get(foreign) == 'ag_khac' and len(pins) == 2,
    pins,
)

single_reads = {'n': 0}
real_session_pin = goals.session_pin


def counting_session_pin(session_id):
    single_reads['n'] += 1
    return real_session_pin(session_id)


goals.session_pin = counting_session_pin
listed = agent_jobs._chat_sessions(lan_key, 'lan', [BRAIN], chats, goals)
check(
    'tab Công việc không đọc ghim lẻ từng phiên, nhưng vẫn bỏ phiên của mã khác',
    single_reads['n'] == 0
    and len(listed) == 29
    and foreign not in listed
    and lan_sessions[0] in listed,
    (single_reads, len(listed)),
)
goals.session_pin = real_session_pin


# ---- chọn phiên nhận báo cáo ---------------------------------------------------------------
def report_target(store):
    return agent_jobs.report_session(lan_key, 'lan', [BRAIN], store, goals)


mixed = new_session_store('chat2.db')
open_session(mixed)
with_messages = open_session(mixed, 'chào')
open_session(mixed, 'cũ', archived=True)
picked = report_target(mixed)
check(
    'báo cáo việc về phiên chưa lưu trữ đã có tin (bỏ qua phiên trống và phiên lưu trữ)',
    picked == with_messages,
    picked,
)
empty_only = new_session_store('chat3.db')
lone_empty = open_session(empty_only)
check('khi chỉ có phiên trống thì dùng chính phiên đó', report_target(empty_only) == lone_empty)
check(
    'khi chưa có phiên nào thì trả None (bên gọi tự mở phiên mới)',
    report_target(new_session_store('chat4.db')) is None,
)

# ---- trần thời gian: lượt chat ngắn, bước việc nhóm rộng hơn --------------------------------
# Mặc định không có trần nào (0 là không giới hạn); biến môi trường vẫn đặt được trần.
check(
    'mặc định cả lượt chat lẫn bước việc nhóm đều không có trần (0)',
    TR.TURN_TIMEOUT_S == 0.0 and TR.STEP_TIMEOUT_S == 0.0,
)
os.environ['NAOTA_TEAM_TURN_TIMEOUT'] = '10'
os.environ['NAOTA_TEAM_STEP_TIMEOUT'] = '5000'
check(
    'trần đặt qua biến môi trường vẫn giữ mức sàn',
    TR._team_cap('NAOTA_TEAM_TURN_TIMEOUT', 30.0) == 30.0
    and TR._team_cap('NAOTA_TEAM_STEP_TIMEOUT', 60.0) == 5000.0,
)
for variable in ('NAOTA_TEAM_TURN_TIMEOUT', 'NAOTA_TEAM_STEP_TIMEOUT'):
    os.environ.pop(variable)

team_dir = WORK / 'team'
team_dir.mkdir()
teams = team_store.TeamStore(team_dir / 'team.sqlite3')
team_chats = sessions.SessionStore(db_path=team_dir / 'chat.db')
team_id = team_store.new_team_id()
team_session = team_chats.create_session(brain=str(team_dir), channel=f'team:{team_id}')
teams.create_team(str(team_dir), 'T', '', team_session, team_id=team_id)
teams.add_member(team_id, 'ag_a', 'a')
teams.set_leader(team_id, 'ag_a')


def slow_engine(team, agent_key, role):
    """An engine that takes 0.6 s: longer than the chat cap below, well under the step cap."""

    async def answer(request):
        await request['engine_started']()
        await asyncio.sleep(0.6)
        return {'text': 'xong'}

    answer.marks_engine = True
    return 'anthropic-cli', 'haiku', answer


runner = TR.TeamRunner(
    teams=teams,
    tasks=task_store.TaskStore(team_dir / 'kanban.sqlite3'),
    sessions=team_chats,
    engine_for=slow_engine,
    agent_info=lambda root, key: {'slug': 'a', 'name': 'A', 'system': 'S'},
    publish=lambda event: None,
)
runner.turn_timeout = 0.2
runner.step_timeout = 5


def take_turn(kind, text):
    return asyncio.run(runner._turn(teams.get(team_id), 'ag_a', kind, text))


reply = take_turn('leader_reply', 'chào')
check(
    'lượt trả lời chat bị trần ngắn cắt và báo lỗi timeout',
    reply.get('status') == 'error' and reply.get('reason') == 'timeout',
    reply,
)
step = take_turn('work', 'làm việc')
check(
    'bước việc nhóm theo trần riêng nên không bị trần chat cắt',
    step.get('status') != 'error' or step.get('reason') != 'timeout',
    step,
)

print()
if failures:
    print(f'ĐỎ {len(failures)} mục')
    raise SystemExit(1)
print('XANH')
