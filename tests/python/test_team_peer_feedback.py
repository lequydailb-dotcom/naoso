"""T3 part L: feedback one teammate leaves on another's message (design 8.2; GOAL 8.2, 12 case 3, 27).

    python tests/run.py team_peer_feedback -v

Runs the real team runner on real throwaway stores, with a FAKE engine per assistant (no model).
What it pins down:
- the `{"op": "peer_feedback", "message_id", "note"}` command: the host decides from the turn
  whether it came from the leader or a teammate, and ties it to the message, the job and the
  revision;
- it shows once, in the receiver's NEXT turn in the SAME team, under the heading "Góp ý của đồng
  đội (không phải yêu cầu của chủ, không phải sự thật đã kiểm)", and never in another team;
- feedback on one's own message, on the owner's message or on a message outside the team is
  dropped with a note;
- late output (the author was removed from the team mid-turn) and feedback on a cancelled job or a
  replaced revision are kept only as evidence;
- it never becomes an owner rule, a lesson or a useful-signal, and several assistants agreeing is
  not independent evidence.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import itertools
import os
import tempfile
from contextlib import closing
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-peer-')
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
WORK_DIR = Path(tempfile.mkdtemp(prefix='naota-peer-w-')) / 'w'

import agent_lessons as ALS  # noqa: E402
import resonance_store as RS  # noqa: E402
import sessions  # noqa: E402
import task_store  # noqa: E402
import team_runner as TR  # noqa: E402
import team_store  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:600]}' if extra and not cond else ''
    print(f"{'ok   ' if cond else 'FAIL '}{name}{detail}")
    if not cond:
        failures.append(name)


WORK_DIR.mkdir()
goals = RS.GoalStore(WORK_DIR / 'resonance.sqlite3')
chat_store = sessions.SessionStore(db_path=WORK_DIR / 'chat.db')
task_db = task_store.TaskStore(WORK_DIR / 'kanban.sqlite3')
team_db = team_store.TeamStore(WORK_DIR / 'team.sqlite3')
as_owner = RS.Principal('owner', 'owner', str(WORK_DIR))
LEAD = goals.agent_register(as_owner, 'truong')['agent_key']
MEMBER = goals.agent_register(as_owner, 'thanh-vien')['agent_key']
PEER = goals.agent_register(as_owner, 'ban')['agent_key']
DISPLAY_NAMES = {LEAD: 'Trưởng', MEMBER: 'Thành viên', PEER: 'Bạn C'}
QUIET_REPLY = 'Đã rõ.'

# Job state (status, revision) the learning layer looks up when it builds a turn.
job_states = {}
learning = ALS.TeamLearning(lambda: goals, task_state=lambda tid: job_states.get(tid))
replies = {}
prompts_seen = {LEAD: [], MEMBER: [], PEER: []}
mid_turn_hook = None


def engine_for(team, key, role):
    async def reply(request):
        prompts_seen[key].append(request['prompt'])
        if mid_turn_hook:
            mid_turn_hook(key)
        text = replies.get(key, QUIET_REPLY)
        return {'text': text(request) if callable(text) else text}

    return 'fake', 'fake', reply


runner = TR.TeamRunner(
    teams=team_db,
    tasks=task_db,
    sessions=chat_store,
    engine_for=engine_for,
    publish=lambda e: None,
    agent_info=lambda root, k: {'slug': k, 'name': DISPLAY_NAMES[k], 'system': ''},
    learning=learning,
)


def new_team(name, members, leader):
    team_id = team_store.new_team_id()
    session_id = chat_store.create_session(brain=str(WORK_DIR), channel=f'team:{team_id}')
    team_db.create_team(str(WORK_DIR), name, '', session_id, team_id=team_id)
    for key in members:
        team_db.add_member(team_id, key, key)
    team_db.set_leader(team_id, leader)
    return team_db.get(team_id)


TEAM_ONE = new_team('Nhóm 1', [LEAD, MEMBER, PEER], LEAD)
TEAM_TWO = new_team('Nhóm 2', [LEAD, MEMBER], LEAD)
message_numbers = itertools.count(1)


def turn_for(team, key, text='Làm tiếp nhé'):
    """Owner mentions `key`; run its reply turn and return the id of the message it posted."""
    submitted = runner.submit(
        team['team_id'], text, mentions=[key], client_msg_id=f'c{next(message_numbers)}'
    )
    asyncio.run(runner.run_replies(submitted))
    return chat_store.last_message_id_by(team['session_id'], key)


def feedback_reply(message_id, note):
    op = f'{{"op": "peer_feedback", "message_id": {message_id}, "note": "{note}"}}'
    return f'Nhận xét xong.\n<!-- NAOTA_TEAM: {op} -->'


def feedback_rows(receiver=None):
    if receiver is None:
        return ALS.peer_feedback(goals, TEAM_ONE['team_id'])
    return ALS.peer_feedback(goals, TEAM_ONE['team_id'], receiver)


def rows_by(author):
    return [row for row in feedback_rows() if row['author_key'] == author]


def latest_prompt(key):
    return prompts_seen[key][-1]


def post_step_result(text, task_id, revision):
    return chat_store.append_team_message(
        TEAM_ONE['session_id'],
        'assistant',
        text,
        author_kind='agent',
        author_ref=MEMBER,
        task_id=task_id,
        meta={'revision': revision},
    )[0]


# The leader comments on the member's message.
member_msg = turn_for(TEAM_ONE, MEMBER)
check(
    'tin của B có trong nhóm',
    member_msg
    and chat_store.team_message(TEAM_ONE['session_id'], member_msg)['author_ref'] == MEMBER,
)
replies[LEAD] = feedback_reply(member_msg, 'Thiếu nguồn số liệu ở đoạn hai')
lead_msg = turn_for(TEAM_ONE, LEAD)
stored = feedback_rows(MEMBER)
check(
    'trưởng nhóm góp ý: host gán nguồn leader, gắn tin, lượt',
    len(stored) == 1
    and stored[0]['author_role'] == 'leader'
    and stored[0]['author_key'] == LEAD
    and stored[0]['message_id'] == member_msg
    and stored[0]['turn_ref'].startswith('turn:')
    and stored[0]['status'] == 'active',
    stored,
)
check(
    'lệnh bóc khỏi tin đăng (không hiện khối điều khiển)',
    'NAOTA_TEAM' not in chat_store.team_message(TEAM_ONE['session_id'], lead_msg)['content'],
)
replies[LEAD] = QUIET_REPLY
turn_for(TEAM_ONE, MEMBER)
prompt = latest_prompt(MEMBER)
check(
    'lượt kế tiếp của B trong nhóm 1 có mục góp ý đúng tiêu đề, người gửi, vai, mã tin',
    ALS.PEER_HEADER in prompt
    and 'Thiếu nguồn số liệu ở đoạn hai' in prompt
    and 'Trưởng' in prompt
    and 'trưởng nhóm' in prompt
    and f'#{member_msg}' in prompt,
    prompt[-1200:],
)
check(
    'khối nói rõ không phải yêu cầu của chủ, nhiều trợ lý đồng ý không là bằng chứng độc lập',
    'không phải yêu cầu của chủ' in prompt and 'không phải bằng chứng độc lập' in prompt,
)
turn_for(TEAM_ONE, MEMBER)
check('đã giao thì lượt sau không hiện lại', 'Thiếu nguồn số liệu' not in latest_prompt(MEMBER))
turn_for(TEAM_TWO, MEMBER)
check('góp ý ở nhóm 1 không hiện ở nhóm 2', 'Thiếu nguồn số liệu' not in latest_prompt(MEMBER))

# A teammate comments: the source is "teammate"; invalid targets are dropped with a note.
member_latest = chat_store.last_message_id_by(TEAM_ONE['session_id'], MEMBER)
owner_msg = chat_store.team_messages_after(TEAM_ONE['session_id'], 0, 200)[0]['id']
replies[PEER] = feedback_reply(member_latest, 'Nên thêm bảng')
peer_msg = turn_for(TEAM_ONE, PEER)
from_peer = rows_by(PEER)
check(
    'đồng đội góp ý: nguồn teammate',
    len(from_peer) == 1
    and from_peer[0]['author_role'] == 'teammate'
    and from_peer[0]['receiver_key'] == MEMBER,
)
replies[PEER] = '\n'.join(
    (
        feedback_reply(peer_msg, 'tự khen'),
        feedback_reply(owner_msg, 'góp ý chủ'),
        feedback_reply(999999, 'không có tin'),
    )
)
rejected_turn = turn_for(TEAM_ONE, PEER)
check('không ghi góp ý sai nào', len(rows_by(PEER)) == 1)
turn_meta = chat_store.team_message(TEAM_ONE['session_id'], rejected_turn).get('meta') or {}
notes = turn_meta.get('notes') or []
check(
    'góp ý lên tin của chính mình / tin của chủ / tin không có: bỏ kèm ghi chú',
    sum('peer_feedback' in note for note in notes) == 3,
    notes,
)
replies[PEER] = QUIET_REPLY

# The cap on how many a single turn may leave.
replies[LEAD] = '\n'.join(feedback_reply(member_latest, f'Góp ý {n}') for n in range(5))
turn_for(TEAM_ONE, LEAD)
capped = [row for row in feedback_rows() if row['note'].startswith('Góp ý ')]
check(f'tối đa {TR.PEERS_PER_TURN} góp ý mỗi lượt', len(capped) == TR.PEERS_PER_TURN)
replies[LEAD] = QUIET_REPLY
turn_for(TEAM_ONE, MEMBER)  # hands over everything still waiting

# Late output: the author leaves the team during the turn, so the note is evidence only.
replies[PEER] = feedback_reply(member_latest, 'Góp ý đến muộn')


def drop_peer_mid_turn(key):
    if key == PEER:
        team_db.remove_member(TEAM_ONE['team_id'], PEER)


mid_turn_hook = drop_peer_mid_turn
turn_for(TEAM_ONE, PEER)
mid_turn_hook = None
late = [row for row in feedback_rows() if row['note'] == 'Góp ý đến muộn']
check(
    'đầu ra đến muộn (bỏ thành viên giữa lượt): góp ý chỉ là bằng chứng',
    len(late) == 1
    and late[0]['status'] == 'evidence'
    and late[0]['evidence_reason'] == 'member_left',
    late,
)
turn_for(TEAM_ONE, MEMBER)
check('bằng chứng không vào lượt của người nhận', 'Góp ý đến muộn' not in latest_prompt(MEMBER))

# Feedback on a cancelled job or a replaced revision is downgraded when the turn is built.
running_result = post_step_result('Kết quả bước', 't_x', 1)
cancelled_result = post_step_result('Kết quả bước 2', 't_y', 1)
outdated_result = post_step_result('Kết quả bước 3', 't_z', 2)
job_states.update({'t_x': ('team_running', 1), 't_y': ('cancelled', 1), 't_z': ('team_running', 3)})
replies[LEAD] = '\n'.join(
    [
        feedback_reply(running_result, 'Bước ổn, thêm nguồn'),
        feedback_reply(cancelled_result, 'Việc đã huỷ'),
        feedback_reply(outdated_result, 'Bản cũ'),
    ]
)
turn_for(TEAM_ONE, LEAD)
replies[LEAD] = QUIET_REPLY
by_note = {row['note']: row for row in feedback_rows()}
check(
    'góp ý gắn việc và bản của tin',
    by_note['Bước ổn, thêm nguồn']['task_id'] == 't_x'
    and by_note['Bước ổn, thêm nguồn']['revision'] == 1
    and by_note['Bản cũ']['revision'] == 2,
)
turn_for(TEAM_ONE, MEMBER)
prompt = latest_prompt(MEMBER)
by_note = {row['note']: row for row in feedback_rows()}
check(
    'việc còn chạy đúng bản: góp ý hiện kèm bản',
    'Bước ổn, thêm nguồn' in prompt and 'bản 1' in prompt,
)
check(
    'việc đã huỷ / bản đã đổi: không hiện, hạ thành bằng chứng',
    'Việc đã huỷ' not in prompt
    and 'Bản cũ' not in prompt
    and by_note['Việc đã huỷ']['status'] == 'evidence'
    and by_note['Việc đã huỷ']['evidence_reason'] == 'late_cancelled'
    and by_note['Bản cũ']['evidence_reason'] == 'old_revision',
    by_note,
)

# It never turns into an owner rule, a lesson or a useful-signal.
check('góp ý không tạo bài học nào', ALS.lessons(goals, MEMBER, status=None) == [])
with closing(goals._conn()) as conn:
    has_table = conn.execute("SELECT name FROM sqlite_master WHERE name='pulse_signals'").fetchone()
    signal_count = (
        conn.execute('SELECT COUNT(*) FROM pulse_signals').fetchone()[0] if has_table else 0
    )
check('góp ý không tạo tín hiệu hữu ích (không vào ước lượng, không tự thưởng)', signal_count == 0)
check('lời nhắc có hướng dẫn lệnh góp ý', TR.PEER_HINT.split(':')[0] in latest_prompt(MEMBER))

print(f"\n{'ĐỎ' if failures else 'XANH'}: {len(failures)} lỗi")
raise SystemExit(1 if failures else 0)
