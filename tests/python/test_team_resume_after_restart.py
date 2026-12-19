"""After a restart, Team work picks itself up again (owner request, 16/11/2026).

    python tests/python/test_team_resume_after_restart.py

The owner asked: "sau mỗi lần cập nhật thì các team tự khởi động lại để tiếp tục công việc".
It used to be that a job whose step was mid-conversation with the model when the server went
down sat blocked as `interrupted` until someone pressed Continue, and a chat reply cut the same
way offered "Retry". Both now restart on their own. Only two situations still stop and ask: an
outside action of the step may already have been sent (once_ledger), or the same step has been
cut by restarts RESTART_RESUME_MAX times. Real stores on temporary SQLite, a fake engine, no
model call.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-resume-')
os.environ.pop('NAOTA_RESUME_AFTER_RESTART', None)
STATE_DIR = Path(os.environ['NAOTA_STATE_DIR'])

import once_ledger  # noqa: E402
import sessions  # noqa: E402
import task_store  # noqa: E402
import team_store  # noqa: E402
import team_runner as TR  # noqa: E402
import turn_context  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:500]}' if extra and not cond else ''
    print(f"{'ok   ' if cond else 'FAIL '}{name}{detail}")
    if not cond:
        failures.append(name)


MEMBERS = {'ag_lan': ('lan', 'Lan'), 'ag_minh': ('minh', 'Minh'), 'ag_hoa': ('hoa', 'Hoa')}


class RecordingEngine:
    def __init__(self):
        self.calls = []

    def engine_for(self, team, agent_key, role):
        async def reply(request):
            self.calls.append(request)
            return {'text': f'{agent_key} {role} xong', 'tokens_in': 11, 'tokens_out': 7}

        return 'fake', 'fake-model', reply


def member_info(brain, key):
    slug, name = MEMBERS[key]
    return {'slug': slug, 'name': name, 'system': ''}


def build_world(name):
    """Fresh stores and a runner for one team of three led by Lan."""
    folder = STATE_DIR / name
    folder.mkdir()
    w = SimpleNamespace(
        chats=sessions.SessionStore(db_path=folder / 'sessions.db'),
        tasks=task_store.TaskStore(folder / 'kanban.sqlite3'),
        teams=team_store.TeamStore(folder / 'team.sqlite3'),
        engine=RecordingEngine(),
    )
    w.runner = TR.TeamRunner(
        teams=w.teams,
        tasks=w.tasks,
        sessions=w.chats,
        engine_for=w.engine.engine_for,
        agent_info=member_info,
    )
    team_id = team_store.new_team_id()
    session_id = w.chats.create_session(brain='B', channel=f'team:{team_id}', title=name)
    w.teams.create_team('B', name, '', session_id, team_id=team_id)
    for key, (slug, _) in MEMBERS.items():
        w.teams.add_member(team_id, key, slug)
    w.teams.set_leader(team_id, 'ag_lan')
    w.team = w.teams.get(team_id)
    w.team_id = team_id
    return w


def open_turn_on(w, task_id, step_id, agent_key):
    """Reserve a Work turn and mark it as having reached the engine."""
    turn_id = w.teams.reserve_turn(w.team_id, task_id, step_id, agent_key, 'work')
    w.teams.mark_engine(turn_id, 'fake', 'fake-model')
    return turn_id


def job_cut_mid_turn(w, text, number, member='ag_minh'):
    """A job whose Work step had reached the model when the server died: its turn is still open."""
    submitted = w.runner.submit(
        w.team_id, text, mentions=[member], as_job=True, client_msg_id=f'cut-{number}'
    )
    task_id = submitted['task_id']
    w.tasks.claim_team_next(w.team_id, 'old-worker')
    w.runner.start_job_steps(task_id)
    step = w.teams.next_queued_step(task_id)
    w.teams.claim_step(step['step_id'])
    return task_id, step, open_turn_on(w, task_id, step['step_id'], member)


def system_lines(w):
    page = w.chats.get_team_messages_page(w.team['session_id'], limit=200)['messages']
    return [m['content'] for m in page if m['author_kind'] == 'system']


def queued_steps(w, task_id):
    return [s for s in w.teams.steps(task_id) if s['status'] == 'queued']


def status_of(w, task_id):
    return w.tasks.get_task(task_id)['status']


# A step cut by the restart runs again by itself.
w = build_world('resume')
task_id, step, turn_id = job_cut_mid_turn(w, 'Viết bài', 1)
report = w.runner.recover()
steps = w.teams.steps(task_id)
check(
    'the cut turn is settled once and its step is marked interrupted',
    w.teams.turn(turn_id)['status'] == 'interrupted'
    and w.teams.step(step['step_id'])['status'] == 'interrupted',
)
check(
    'the job is not blocked: it is handed back to run on',
    task_id in report['resumed']
    and task_id not in report['blocked']
    and status_of(w, task_id) == 'team_running',
    (report, status_of(w, task_id)),
)
rerun = [s for s in steps if s['status'] == 'queued']
check(
    'a new step waits for the same member with the same brief',
    len(rerun) == 1
    and rerun[0]['agent_key'] == step['agent_key']
    and rerun[0]['kind'] == step['kind']
    and rerun[0]['brief'] == step['brief'],
    steps,
)
check(
    'the team chat says in one line that the job carries on',
    any('khởi động lại' in line and 'tự làm tiếp' in line for line in system_lines(w)),
    system_lines(w),
)
asyncio.run(w.runner.resume_jobs(report['resumed']))
check(
    'and the job runs to its end with no press from the owner',
    status_of(w, task_id) == 'done'
    and any(
        call['agent_key'] == step['agent_key'] and call['role'] == 'work' for call in w.engine.calls
    ),
    status_of(w, task_id),
)

# A clean stop: the turn was settled, but the step was left saying "running".
w = build_world('clean')
task_id, step, turn_id = job_cut_mid_turn(w, 'Dịch bài', 2)
w.runner._settle_turn(turn_id, 'interrupted')
w.teams.release_busy(step['agent_key'], turn_id)
check(
    'setup: no open turn, the step still says running',
    not w.teams.open_turns() and w.teams.step(step['step_id'])['status'] == 'running',
)
report = w.runner.recover()
check(
    'a step left running by a clean stop is picked up the same way',
    task_id in report['resumed']
    and w.teams.step(step['step_id'])['status'] == 'interrupted'
    and [s['status'] for s in w.teams.steps(task_id)].count('queued') == 1,
    w.teams.steps(task_id),
)

# An outside action that may or may not have gone out: stop and ask.
w = build_world('outside')
task_id, step, turn_id = job_cut_mid_turn(w, 'Gửi báo giá', 3)
once_key = TR.once_key(task_id, w.teams.step(step['step_id']))


async def never_returns(args):
    raise asyncio.CancelledError()


async def send_and_die_midway():
    token = turn_context.bind(turn_context.make('team', chat_id=w.team_id, job=once_key))
    try:
        await once_ledger.run(
            'zalo_send_message', {'threadId': '42', 'message': 'Báo giá'}, never_returns
        )
    except asyncio.CancelledError:
        pass
    finally:
        turn_context.reset(token)


asyncio.run(send_and_die_midway())
check(
    'setup: the ledger holds one uncertain outside action for this step',
    len(once_ledger.unknowns(once_key)) == 1,
    once_ledger.unknowns(once_key),
)
w.engine.calls.clear()
report = w.runner.recover()
task = w.tasks.get_task(task_id)
check(
    'the job stops and asks instead of risking a second send',
    task_id in report['blocked']
    and task['status'] == 'team_blocked'
    and task['block_kind'] == 'interrupted'
    and 'ra ngoài' in task['block_reason']
    and w.engine.calls == [],
    task,
)
check(
    "no new step was queued behind the owner's back",
    not queued_steps(w, task_id),
    w.teams.steps(task_id),
)
stored_step = w.teams.step(step['step_id'])
check(
    'the once key is the same for a retry of the step and different for another step',
    TR.once_key(task_id, dict(stored_step, step_id='other')) == once_key
    and TR.once_key(task_id, dict(stored_step, brief='việc khác')) != once_key
    and once_key.startswith(f'team:{task_id}:'),
)

# A restart loop: one cut past the limit stops and asks.
w = build_world('loop')
task_id, step, turn_id = job_cut_mid_turn(w, 'Tổng hợp số liệu', 4)
for n in range(TR.RESTART_RESUME_MAX):
    report = w.runner.recover()
    next_step = w.teams.next_queued_step(task_id)
    check(
        f'cut {n + 1}: carries on by itself',
        task_id in report['resumed'] and next_step is not None,
        report,
    )
    w.teams.claim_step(next_step['step_id'])
    turn_id = open_turn_on(w, task_id, next_step['step_id'], next_step['agent_key'])
report = w.runner.recover()
task = w.tasks.get_task(task_id)
check(
    'one cut more than the limit stops the job with the reason',
    task_id in report['blocked']
    and task['block_kind'] == 'interrupted'
    and str(TR.RESTART_RESUME_MAX + 1) in task['block_reason'],
    task,
)
check(
    'Continue still works on such a job',
    w.runner.unblock(task_id, 'retry') and status_of(w, task_id) != 'team_blocked',
)

# Switched off: the behaviour from before this change.
w = build_world('off')
task_id, step, turn_id = job_cut_mid_turn(w, 'Soạn email', 5)
os.environ['NAOTA_RESUME_AFTER_RESTART'] = '0'
try:
    report = w.runner.recover()
finally:
    os.environ.pop('NAOTA_RESUME_AFTER_RESTART', None)
check(
    'NAOTA_RESUME_AFTER_RESTART=0: the job waits for the owner as before',
    task_id in report['blocked']
    and report['replies'] == []
    and w.tasks.get_task(task_id)['block_kind'] == 'interrupted'
    and not queued_steps(w, task_id),
    report,
)

# A chat reply cut by the restart is answered again.
w = build_world('reply')
message_id = w.runner.submit(w.team_id, 'Chào cả nhóm', client_msg_id='hello')['message_id']
w.runner.started_at = w.runner.started_at + 5  # makes the reply above look like the old process
report = w.runner.recover()
check(
    'the cut reply is handed back to be answered again',
    report['replies'] == [{'team_id': w.team_id, 'message_id': message_id, 'agent_key': 'ag_lan'}],
    report,
)
check(
    'until then its line says the restart cut it',
    [row['reason'] for row in w.teams.replies_of(w.team_id, message_id)] == ['restart'],
)
asyncio.run(w.runner.retry_cut_replies(report['replies']))
reply_row = w.teams.replies_of(w.team_id, message_id)[0]
check(
    'the leader answers without the owner pressing Retry',
    reply_row['status'] == 'done'
    and any(
        call['agent_key'] == 'ag_lan' and call['role'] == 'leader_reply' for call in w.engine.calls
    ),
    reply_row,
)
vanished = [{'team_id': 'tm_none', 'message_id': 1, 'agent_key': 'ag_lan'}]
check(
    'a reply that is gone meanwhile is skipped, not raised',
    asyncio.run(w.runner.retry_cut_replies(vanished)) is None,
)

if failures:
    print('\nFAILED ' + str(len(failures)))
    raise SystemExit(1)
print('\nALL OK')
