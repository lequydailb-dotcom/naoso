"""The owner can answer a team job that stopped on a step, not just press Retry (19/11/2026).

    python tests/run.py team_job_answer

Owner feedback that started this: "một số việc chờ như này không hỏi lại được cũng không tương
tác được để làm rõ yêu cầu" and "thử lại không được thì chỉ có ấn X để tắt thôi". Retry only
replayed the same brief, which stopped in the same place. Now the owner's answer is handed to the
member. The engines are fakes; no model is called.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-answer-')
STATE_DIR = Path(os.environ['NAOTA_STATE_DIR'])

import sessions  # noqa: E402
import task_store  # noqa: E402
import team_runner as TR  # noqa: E402
import team_store  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  {extra}' if extra and not cond else ''
    print(f"{'ok   ' if cond else 'FAIL '}{name}{detail}")
    if not cond:
        failures.append(name)


def team_op(**fields):
    """The hidden NAOTA_TEAM comment a member appends to steer the job."""
    return f'\n<!-- NAOTA_TEAM: {json.dumps(fields, ensure_ascii=False)} -->'


MEMBERS = {'ag_lan': ('lan', 'Lan'), 'ag_vy': ('vy', 'Vy')}
OWNER_ANSWER = 'Dùng bản v1, bỏ qua kiểm chứng v2'


class ScriptedEngine:
    """Replies from a per-(agent, role) script, then with a default line; logs each request."""

    def __init__(self):
        self.lines = {}
        self.calls = []

    def say(self, agent, role, *replies):
        self.lines.setdefault((agent, role), []).extend(replies)

    def engine_for(self, team, agent_key, role):
        async def reply(request):
            self.calls.append(dict(request, agent=agent_key))
            pending = self.lines.get((agent_key, role)) or []
            text = pending.pop(0) if pending else f'{agent_key} {role} xong'
            return {'text': text, 'tokens_in': 1, 'tokens_out': 1}

        return 'fake', 'fake-model', reply


def member_info(brain, key):
    slug, name = MEMBERS[key]
    return {'slug': slug, 'name': name, 'system': f'Bạn là {name}.'}


def build_world(name):
    """Fresh stores, a runner on a scripted engine and one team led by Lan with Vy as member."""
    folder = STATE_DIR / name
    folder.mkdir()
    world = SimpleNamespace(
        chats=sessions.SessionStore(db_path=folder / 'sessions.db'),
        tasks=task_store.TaskStore(folder / 'kanban.sqlite3'),
        teams=team_store.TeamStore(folder / 'team.sqlite3'),
        engine=ScriptedEngine(),
    )
    world.runner = TR.TeamRunner(
        teams=world.teams,
        tasks=world.tasks,
        sessions=world.chats,
        engine_for=world.engine.engine_for,
        agent_info=member_info,
        publish=lambda ev: None,
        notify=lambda team_id, text: None,
    )
    team_id = team_store.new_team_id()
    session_id = world.chats.create_session(brain='B', channel=f'team:{team_id}', title=name)
    world.teams.create_team('B', name, 'mô tả', session_id, team_id=team_id)
    for key, (slug, _) in MEMBERS.items():
        world.teams.add_member(team_id, key, slug)
    world.teams.set_leader(team_id, 'ag_lan')
    world.team = world.teams.get(team_id)
    return world


def chat_messages(world):
    return world.chats.get_team_messages_page(world.team['session_id'], limit=100)['messages']


def start_job(world, text, msg_id):
    """Submit a job and let one dispatch run it until the scripted failure stops it."""
    job = world.runner.submit(world.team['team_id'], text, as_job=True, client_msg_id=msg_id)
    asyncio.run(world.runner.dispatch_once(wait=True))
    return job['task_id']


# A job stopped by a failed step, answered by the owner.
w = build_world('answer')
w.engine.say(
    'ag_lan', 'plan', 'Chia.' + team_op(op='assign', agent='ag_vy', brief='Kiểm chứng bài v2')
)
w.engine.say(
    'ag_vy',
    'work',
    'Chưa có v2.' + team_op(op='done', outcome='failed', summary='V1 chưa đạt, chưa có v2'),
)
job_id = start_job(w, 'Viết 2 bài', 'p1')
task = w.tasks.get_task(job_id)
check(
    "setup: the member's report stops the job for the owner",
    task['status'] == 'team_blocked' and task['block_kind'] == 'failed',
    (task['status'], task['block_kind']),
)

check(
    'an empty answer changes nothing',
    w.runner.answer_blocked(job_id, '   ') is None
    and w.tasks.get_task(job_id)['status'] == 'team_blocked',
)

steps_before = len(w.teams.steps(job_id))
answered = w.runner.answer_blocked(
    job_id,
    OWNER_ANSWER,
    text='> Việc dừng: V1 chưa đạt\n\nDùng bản v1, bỏ qua kiểm chứng v2',
    client_msg_id='ans1',
)
check('the answer is taken', answered and answered['created'] is True, answered)
task = w.tasks.get_task(job_id)
check('the job goes back to the queue', task['status'] == 'team_queued', task['status'])
posted = chat_messages(w)[-1]
posted_meta = posted.get('meta') or {}
check(
    "the answer is the owner's message in the chat, linked to the job",
    posted['author_kind'] == 'owner'
    and posted['task_id'] == job_id
    and posted['id'] == answered['message_id']
    and posted['content'].startswith('> Việc dừng')
    and posted_meta.get('kind') == 'job_answer'
    and posted_meta.get('agent_key') == 'ag_vy',
    posted,
)
steps = w.teams.steps(job_id)
retry_step = steps[-1]
check(
    'one new step, same member and kind as the stopped one',
    len(steps) == steps_before + 1
    and retry_step['agent_key'] == 'ag_vy'
    and retry_step['kind'] == 'work'
    and retry_step['status'] == 'queued',
    [(s['agent_key'], s['kind'], s['status']) for s in steps],
)
check(
    'its brief carries the old brief, why it stopped and the answer',
    retry_step['brief'].startswith('Kiểm chứng bài v2')
    and 'V1 chưa đạt, chưa có v2' in retry_step['brief']
    and OWNER_ANSWER in retry_step['brief'],
    retry_step['brief'],
)

resent = w.runner.answer_blocked(job_id, OWNER_ANSWER, client_msg_id='ans1')
check(
    'the same answer sent twice (lost connection) returns the first message, no second step',
    resent == {'message_id': answered['message_id'], 'created': False}
    and len(w.teams.steps(job_id)) == steps_before + 1,
    resent,
)
check(
    'a new answer once the job runs again is refused',
    w.runner.answer_blocked(job_id, 'khác', client_msg_id='ans2') is None,
)

w.engine.calls.clear()
w.engine.say('ag_vy', 'work', 'Đã kiểm chứng trên v1.' + team_op(op='done', summary='Đạt trên v1'))
asyncio.run(w.runner.dispatch_once(wait=True))
vy_turns = [call for call in w.engine.calls if call['agent'] == 'ag_vy']
check(
    "the member's next turn reads the owner's answer",
    vy_turns and OWNER_ANSWER in vy_turns[0]['prompt'],
    [call.get('role') for call in w.engine.calls],
)
final_status = w.tasks.get_task(job_id)['status']
check('the job finishes', final_status == 'done', final_status)

# A stop that is waiting on a different button never takes an answer here.
w = build_world('cap')
w.engine.say('ag_lan', 'plan', 'Chia.' + team_op(op='assign', agent='ag_vy', brief='Phần A'))
w.engine.say(
    'ag_vy', 'work', 'Hỏng.' + team_op(op='done', outcome='failed', summary='Thiếu dữ liệu')
)
capped_id = start_job(w, 'Một việc', 'q1')
w.tasks.team_reblock(capped_id, 'cap_reached', 'Hết lượt')
message_count = len(chat_messages(w))
check(
    'cap_reached: no answer, nothing posted',
    w.runner.answer_blocked(capped_id, 'làm tiếp', client_msg_id='x1') is None
    and len(chat_messages(w)) == message_count
    and w.tasks.get_task(capped_id)['status'] == 'team_blocked',
)
check('an unknown job: no answer', w.runner.answer_blocked('t_nope', 'x') is None)

# The HTTP route wired to it.
team_api_source = (Path(SERVER) / 'team_api.py').read_text(encoding='utf-8')


def answer_route_body():
    return team_api_source.split("tasks/{task_id}/answer')", 1)[1].split('@app.', 1)[0]


check(
    'route POST /teams/{team_id}/tasks/{task_id}/answer calls answer_blocked and wakes the runner',
    "@app.post('/teams/{team_id}/tasks/{task_id}/answer')" in team_api_source
    and 'runner.answer_blocked(task_id, answer, text=text, client_msg_id=client_msg_id)'
    in team_api_source
    and 'api.kick()' in answer_route_body(),
)

raise SystemExit(1 if failures else 0)
