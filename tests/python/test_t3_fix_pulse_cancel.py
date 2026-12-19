"""T3 review, part P, P2-2: the -0.4 "cancelled" signal comes only from the OWNER's cancel route.

    python tests/run.py t3_fix_pulse_cancel -v

Before the fix `cancel_job` always wrote -0.4 against whoever had delivered a result, even when
the call came from a team lead's `interrupt` order (an agent raising a signal on an agent, which
6.1 forbids), from archiving a team, or from `cancel_idle_running`. Real team runner, real
projector, real pulse store; no engine is ever called.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import tempfile
from pathlib import Path

TEMP = Path(tempfile.mkdtemp(prefix='naota-fix-cancel-'))

import agent_pulse as AP  # noqa: E402
import feedback_projector as FP  # noqa: E402
import resonance_store as RS  # noqa: E402
import sessions  # noqa: E402
import task_store  # noqa: E402
import team_runner as TR  # noqa: E402
import team_store  # noqa: E402

fails = []


def check(name, cond, extra=''):
    tail = ''
    if not cond:
        fails.append(name)
        if extra:
            tail = '  ' + str(extra)[:400]
    print(('ok   ' if cond else 'FAIL ') + name + tail)


goals = RS.GoalStore(TEMP / 'resonance.sqlite3')
owner = RS.Principal('owner', 'owner', str(TEMP))
K = {slug: goals.agent_set_enabled(owner, slug, True)['agent_key'] for slug in ('lan', 'minh')}
chats = sessions.SessionStore(db_path=TEMP / 'chat.db')
board = task_store.TaskStore(TEMP / 'kanban.sqlite3')
teams = team_store.TeamStore(TEMP / 'team.sqlite3')
_holder = []  # the runner, once built: the projector needs it and it needs the projector

projector = FP.FeedbackProjector(
    resonance=lambda: goals,
    sessions=lambda: chats,
    teams=lambda: teams,
    team_view=lambda t, s, m: _holder[0].team_message_view(t, s, m),
)
runner = TR.TeamRunner(
    teams=teams,
    tasks=board,
    sessions=chats,
    engine_for=lambda *a: None,
    publish=lambda e: None,
    agent_info=lambda root, key: {'slug': key, 'name': key, 'system': ''},
    projector=projector,
)
_holder.append(runner)

team_id = team_store.new_team_id()
team_sid = chats.create_session(brain=str(TEMP), channel=f'team:{team_id}')
teams.create_team(str(TEMP), 'Đội', '', team_sid, team_id=team_id)
for slug, key in K.items():
    teams.add_member(team_id, key, slug)
teams.set_leader(team_id, K['lan'])


def job_with_result(n):
    """Queue job n and have minh deliver one finished step for it."""
    task = runner.submit(team_id, f'Việc {n}', as_job=True, client_msg_id=f'j{n}')['task_id']
    step = teams.add_step(
        task, team_id, 'work', K['minh'], board.get_task(task)['team_rev'], '', []
    )
    msg_id = chats.append_team_message(
        team_sid,
        'assistant',
        f'Kết quả {n}',
        author_kind='agent',
        author_ref=K['minh'],
        task_id=task,
        step_id=step['step_id'],
    )[0]
    teams.finish_step(step['step_id'], 'done', msg_id, True)
    return task


def cancel_signals(task):
    ref = f'cancel:{task}'
    return [sig for key in K.values() for sig in AP.signals(goals, key) if sig['source_ref'] == ref]


# A lead's interrupt cancels the job but raises no signal against the agent who delivered.
first = job_with_result(1)
check(
    'trưởng nhóm ngắt việc đã có kết quả (cancel_job từ lệnh interrupt): việc huỷ',
    runner.cancel_job(first, 'người điều phối ngắt: đổi hướng') is not None,
)
found = cancel_signals(first)
check('trưởng nhóm ngắt: KHÔNG có tín hiệu -0,4 cho người nộp kết quả', found == [], found)

# Archiving the team (cancel_idle_running) is not the owner speaking either.
second = job_with_result(2)
claimed = board.claim_team_next(team_id, 'w-test')
state = board.get_task(second)['status']
check('chuẩn bị: việc 2 đang team_running', claimed and state == 'team_running', state)
check(
    'lưu trữ nhóm / huỷ việc treo (cancel_idle_running): huỷ một việc',
    runner.cancel_idle_running(team_id, 'nhóm đã lưu trữ') == 1,
)
found = cancel_signals(second)
check('lưu trữ nhóm: KHÔNG phạt người đã nộp kết quả', found == [], found)

# Only the owner's own cancel writes exactly one -0.4 row against the deliverer.
third = job_with_result(3)
runner.cancel_job(third, owner_cancel=True)
found = cancel_signals(third)
check(
    'chủ huỷ qua route: -0,4 cho người nộp kết quả, đúng một dòng',
    len(found) == 1 and (found[0]['value'], found[0]['agent_key']) == (-0.4, K['minh']),
    found,
)


def server_source(name):
    return (ROOT / 'server' / name).read_text(encoding='utf-8')


api = server_source('team_api.py')
check(
    'route chủ huỷ việc (team_api) là đường duy nhất truyền owner_cancel=True',
    api.count('owner_cancel=True') == 1 and 'cancel_job(task_id, owner_cancel=True)' in api,
)
runner_code = server_source('team_runner.py').replace('owner_cancel: bool = False', '')
check(
    'bộ chạy nhóm không tự truyền owner_cancel=True ở đâu', 'owner_cancel=True)' not in runner_code
)

if fails:
    print(f'\n{len(fails)} FAIL')
    raise SystemExit(1)
print('\nOK')
