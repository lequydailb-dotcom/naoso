"""When a team job step fails for a passing reason, team_retry schedules it to run again by itself.

    python tests/run.py team_auto_retry

Engines are scripted; no model is called.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-retry-')
os.environ.pop('NAOTA_TEAM_AUTO_RETRIES', None)
STATE = Path(os.environ['NAOTA_STATE_DIR'])

import sessions  # noqa: E402
import task_store  # noqa: E402
import team_dispatch  # noqa: E402
import team_retry  # noqa: E402
import team_runner as TR  # noqa: E402
import team_store  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  {extra}' if extra and not cond else ''
    print(f"{'ok   ' if cond else 'FAIL '}{name}{detail}")
    if not cond:
        failures.append(name)


def engine_error(text, tool_calls=None):
    """An engine failure; tool_calls, when given, says how many tools the step had already used."""
    error = RuntimeError(text)
    if tool_calls is not None:
        error.team_tool_calls = tool_calls
    return error


# Part 1: the pure decision function team_retry.plan, against a fixed clock.
NOW = 1_800_000_000.0
TOOL_STEP_ROLES = TR.TOOL_ROLES


def retry_plan(error, role='plan', failures=1, **extra):
    """Ask team_retry what to do after `failures` failed tries of a step that ended with `error`."""
    outcome = {'status': 'error', 'error': error, 'detail': error, 'reason': '', **extra}
    return team_retry.plan(
        outcome,
        role=role,
        tool_roles=TOOL_STEP_ROLES,
        failures=failures,
        provider=extra.get('provider', ''),
        now=NOW,
    )


overload_plan = retry_plan('Error 529: Overloaded')
check(
    'overload on a text step: retry in 60 s',
    overload_plan
    and overload_plan['kind'] == 'transient'
    and overload_plan['at'] == NOW + 60
    and overload_plan['attempt'] == 2
    and overload_plan['of'] == 4,
    overload_plan,
)
check(
    'backoff grows: 300 s, then 900 s',
    retry_plan('rate limit', failures=2)['at'] == NOW + 300
    and retry_plan('rate limit', failures=3)['at'] == NOW + 900,
)
check('circuit breaker: no 4th automatic retry', retry_plan('rate limit', failures=4) is None)
for message in (
    "dial tcp 1.2.3.4:443: connect: can't assign requested address",
    "OSError: [Errno 49] Can't assign requested address",
    'getaddrinfo ENOTFOUND api.openai.com',
    'nodename nor servname provided, or not known',
):
    blip_plan = retry_plan(message)
    check(
        f'a network blink on this machine retries: {message[:40]}',
        blip_plan and blip_plan['kind'] == 'transient',
        blip_plan,
    )
check(
    'an error that is not temporary blocks as before',
    retry_plan('engine hỏng') is None and retry_plan('provider unavailable') is None,
)
check(
    'a step timeout never retries (it already cost up to an hour)',
    retry_plan('quá 60 phút', reason='timeout') is None,
)
check('a login error never retries', retry_plan('429 auth', reason='auth') is None)
check(
    'an error before the model was called never retries',
    retry_plan('connection reset', before_engine=True) is None,
)
check(
    'tool step with an unknown tool count does not retry',
    retry_plan('Overloaded', role='work') is None,
)
check(
    'tool step that already called a tool does not retry',
    retry_plan('Overloaded', role='work', tool_calls=2) is None,
)
check(
    'tool step with zero tool calls retries',
    (retry_plan('Overloaded', role='help', tool_calls=0) or {}).get('kind') == 'transient',
)
reset_at = NOW + 3600
limit_plan = retry_plan(f'Claude AI usage limit reached|{int(reset_at)}', provider='anthropic-cli')
check(
    'plan out of quota: wait for the reset time the CLI gave',
    limit_plan
    and limit_plan['kind'] == 'limit'
    and limit_plan['at'] == reset_at + team_retry.LIMIT_GRACE_S,
    limit_plan,
)
check(
    'plan reset too far away: block as before',
    retry_plan(f'Claude AI usage limit reached|{int(NOW + 3 * 86400)}', provider='anthropic-cli')
    is None,
)
os.environ['NAOTA_TEAM_AUTO_RETRIES'] = '0'
check('NAOTA_TEAM_AUTO_RETRIES=0 switches it off', retry_plan('Overloaded') is None)
os.environ.pop('NAOTA_TEAM_AUTO_RETRIES')
chain_steps = [
    {'kind': 'work', 'agent_key': 'a', 'brief': 'x', 'job_revision': 1, 'status': 'failed'},
    {'kind': 'work', 'agent_key': 'a', 'brief': 'x', 'job_revision': 1, 'status': 'failed'},
    {'kind': 'work', 'agent_key': 'a', 'brief': 'y', 'job_revision': 1, 'status': 'failed'},
    {'kind': 'work', 'agent_key': 'a', 'brief': 'x', 'job_revision': 2, 'status': 'failed'},
    {'kind': 'work', 'agent_key': 'a', 'brief': 'x', 'job_revision': 1, 'status': 'done'},
]
check(
    'a chain is the same kind, member, brief and revision',
    team_retry.chain_failures(chain_steps, chain_steps[0]) == 2,
)
check(
    'Core is not pinged while a job waits for its retry',
    team_dispatch.phase(
        {'status': 'team_blocked', 'block_kind': 'auto_retry', 'block_reason': 'x'}, None
    )[2]
    is False,
)

# Part 2: the runner parks, releases and finally gives up on a failing step.
MEMBERS = {'ag_lan': ('lan', 'Lan'), 'ag_minh': ('minh', 'Minh')}


class ScriptedEngines:
    """Queued answers per (agent, role); a queued exception is raised instead of answered."""

    def __init__(self):
        self.script = {}
        self.calls = []

    def say(self, agent, role, *answers):
        self.script.setdefault((agent, role), []).extend(answers)

    def engine_for(self, team, agent_key, role):
        async def answer_turn(req):
            self.calls.append(req)
            waiting = self.script.get((agent_key, role)) or []
            answer = waiting.pop(0) if waiting else f'{agent_key} {role} xong'
            if isinstance(answer, Exception):
                raise answer
            return {'text': answer, 'tokens_in': 1, 'tokens_out': 1}

        return 'fake', 'fake-model', answer_turn


def describe_member(brain, key):
    slug, display_name = MEMBERS[key]
    return {'slug': slug, 'name': display_name, 'system': f'Bạn là {display_name}.'}


def build_world(name):
    """A two-member team (Lan leads) with fresh stores; owner pings are collected in `inbox`."""
    folder = STATE / name
    folder.mkdir()
    chats = sessions.SessionStore(db_path=folder / 'sessions.db')
    tasks = task_store.TaskStore(folder / 'kanban.sqlite3')
    teams = team_store.TeamStore(folder / 'team.sqlite3')
    engines = ScriptedEngines()
    inbox = []
    runner = TR.TeamRunner(
        teams=teams,
        tasks=tasks,
        sessions=chats,
        engine_for=engines.engine_for,
        agent_info=describe_member,
        publish=lambda event: None,
        notify=lambda team_id, text: inbox.append((team_id, text)),
    )
    team_id = team_store.new_team_id()
    session_id = chats.create_session(brain='B', channel=f'team:{team_id}', title=name)
    teams.create_team('B', name, 'mô tả', session_id, team_id=team_id)
    for agent_key, (slug, _) in MEMBERS.items():
        teams.add_member(team_id, agent_key, slug)
    teams.set_leader(team_id, 'ag_lan')
    return chats, tasks, teams, engines, runner, inbox, teams.get(team_id)


def run(coro):
    return asyncio.run(coro)


def dispatch(runner):
    run(runner.dispatch_once(wait=True))


chats, tasks, teams, engines, runner, inbox, team = build_world('retry')
engines.say(
    'ag_minh', 'work', engine_error('Error 529: Overloaded', tool_calls=0), 'Phần của Minh xong'
)
job = runner.submit(
    team['team_id'], 'Minh viết bài', mentions=['ag_minh'], as_job=True, client_msg_id='r1'
)
dispatch(runner)
task = tasks.get_task(job['task_id'])
check(
    'temporary error: the job waits for its retry, it is not a plain failure',
    task['status'] == 'team_blocked' and task['block_kind'] == team_retry.BLOCK_KIND,
    (task['status'], task['block_kind']),
)
check(
    'the retry time is stored',
    0 < float(task['not_before']) <= time.time() + 61,
    task['not_before'],
)
check('no inbox ping while it waits', inbox == [], inbox)
last_line = chats.get_team_messages_page(team['session_id'], limit=50)['messages'][-1]
check(
    'a calm line in the team chat says when it runs again',
    (last_line.get('meta') or {}).get('kind') == 'job_retry_wait' and '2/4' in last_line['content'],
    last_line['content'],
)
check('not due yet: nothing runs', runner.retry_due(now=time.time()) == [])
released = runner.retry_due(now=time.time() + 120)
check(
    'due: the job goes back to the queue',
    released == [job['task_id']]
    and tasks.get_task(job['task_id'])['status'] == 'team_queued'
    and float(tasks.get_task(job['task_id'])['not_before']) == 0,
)
dispatch(runner)
check('the retried step finishes the job', tasks.get_task(job['task_id'])['status'] == 'done')

# Breaker: four failures in a row. Three get an automatic retry, the fourth goes to the owner.
engines.say(
    'ag_minh', 'work', *[engine_error('503 Service Unavailable', tool_calls=0) for _ in range(4)]
)
second_job = runner.submit(
    team['team_id'], 'Minh làm lại', mentions=['ag_minh'], as_job=True, client_msg_id='r2'
)
dispatch(runner)
for attempt in range(3):
    check(
        f'breaker: retry {attempt + 1} scheduled',
        tasks.get_task(second_job['task_id'])['block_kind'] == team_retry.BLOCK_KIND,
    )
    runner.retry_due(now=time.time() + 3600)
    dispatch(runner)
breaker_task = tasks.get_task(second_job['task_id'])
check(
    'breaker: after 3 automatic retries the job blocks for the owner',
    breaker_task['status'] == 'team_blocked' and breaker_task['block_kind'] == 'failed',
    (breaker_task['status'], breaker_task['block_kind']),
)
check('breaker: the owner is told once it really needs them', len(inbox) == 1, inbox)
runner.unblock(second_job['task_id'], 'retry')
engines.say('ag_minh', 'work', 'Được rồi')
dispatch(runner)
check(
    "the owner's Retry still works after the breaker",
    tasks.get_task(second_job['task_id'])['status'] == 'done',
)

# Once a tool step has used a tool it is never rerun by itself: it may already have sent or posted.
engines.say('ag_minh', 'work', engine_error('Error 529: Overloaded', tool_calls=1))
third_job = runner.submit(
    team['team_id'], 'Minh gửi tin', mentions=['ag_minh'], as_job=True, client_msg_id='r3'
)
dispatch(runner)
check(
    'a step that acted blocks for the owner',
    tasks.get_task(third_job['task_id'])['block_kind'] == 'failed',
)

# Part 3: the report a member files at the end of its step (team_step_report).
import json  # noqa: E402
import team_step_report as SR  # noqa: E402


def team_directive(**op):
    """The hidden NAOTA_TEAM comment a member appends to its answer."""
    payload = json.dumps(op, ensure_ascii=False)
    return f'\n<!-- NAOTA_TEAM: {payload} -->'


check(
    'report: outcome defaults to succeeded, files deduplicated',
    SR.parse({'op': 'done', 'summary': 'ok', 'files': ['a.md', 'a.md', 'b.md']})
    == {'outcome': 'succeeded', 'summary': 'ok', 'files': ['a.md', 'b.md']},
)
check('report: an empty block is dropped', SR.parse({'op': 'done'}) is None)
check(
    'report: a short result is read in full',
    SR.input_text('ngắn', {'summary': 's'}, 100, 7) == 'ngắn',
)
long_text = 'x' * 5000 + ' KẾT LUẬN CUỐI'
report_text = SR.input_text(
    long_text, {'summary': 'Đã viết bài, 3 ý chính', 'files': ['out/bai.md']}, 4000, 9
)
check(
    'report: a long result is read as its summary and files',
    report_text.startswith('Đã viết bài')
    and 'out/bai.md' in report_text
    and '#9' in report_text
    and 'xxxx' not in report_text,
    report_text,
)
check(
    'report: no report, long result is cut as before',
    SR.input_text(long_text, None, 4000, 9) == long_text[:4000],
)
check(
    'the Work/Help note asks for the report',
    SR.HINT in TR.WORK_TOOLS_NOTE and 'done' in TR.OPS_BY_ROLE['work'],
)

chats, tasks, teams, engines, runner, inbox, team = build_world('report')
engines.say(
    'ag_lan', 'plan', 'Chia.' + team_directive(op='assign', agent='ag_minh', brief='Lấy số liệu')
)
engines.say(
    'ag_minh',
    'work',
    'Không vào được POS.'
    + team_directive(op='done', outcome='failed', summary='Chưa nối POS nên không lấy được số'),
)
job = runner.submit(team['team_id'], 'Báo cáo doanh thu', as_job=True, client_msg_id='p1')
dispatch(runner)
task = tasks.get_task(job['task_id'])
check(
    'a step reporting failed stops the job for the owner',
    task['status'] == 'team_blocked'
    and task['block_kind'] == 'failed'
    and 'Chưa nối POS' in task['block_reason'],
    (task['status'], task['block_kind'], task['block_reason']),
)
check(
    'no synthesis turn is spent on a failed step',
    not [c for c in engines.calls if c['role'] == 'synthesize'],
)
last_agent = [
    m
    for m in chats.get_team_messages_page(team['session_id'], limit=50)['messages']
    if m['author_kind'] == 'agent'
][-1]
check(
    'the report block is not shown in the chat',
    'NAOTA_TEAM' not in last_agent['content']
    and (last_agent.get('meta') or {}).get('report', {}).get('outcome') == 'failed',
)

engines.calls.clear()
engines.say(
    'ag_lan',
    'plan',
    'Chia.'
    + team_directive(op='assign', agent='ag_minh', brief='Viết bài dài')
    + team_directive(op='assign', agent='ag_lan', brief='Viết phần mở'),
)
engines.say(
    'ag_minh',
    'work',
    'y' * 6000
    + team_directive(op='done', summary='Bài 2.000 chữ đã ghi file', files=['out/bai.md']),
)
second_job = runner.submit(team['team_id'], 'Viết bài', as_job=True, client_msg_id='p2')
dispatch(runner)
synthesis_calls = [c for c in engines.calls if c['role'] == 'synthesize']
check(
    'a long result reaches the synthesis as its summary',
    synthesis_calls
    and 'Bài 2.000 chữ đã ghi file' in synthesis_calls[-1]['prompt']
    and 'yyyyyyyyyy' not in synthesis_calls[-1]['prompt'],
    [c['role'] for c in engines.calls],
)
check(
    'an input is written once: the history points to the Inputs part',
    synthesis_calls
    and synthesis_calls[-1]['prompt'].count('ag_lan work xong') == 1
    and '(nội dung ở phần Đầu vào' in synthesis_calls[-1]['prompt'],
)
check('the job still finishes', tasks.get_task(second_job['task_id'])['status'] == 'done')

# Two siblings in one wave, one failed and one fine: the good result stays done, not queued again.
engines.calls.clear()
engines.say(
    'ag_lan',
    'plan',
    'Chia.'
    + team_directive(op='assign', agent='ag_minh', brief='Phần A')
    + team_directive(op='assign', agent='ag_lan', brief='Phần B'),
)
engines.say(
    'ag_minh',
    'work',
    'Hỏng.' + team_directive(op='done', outcome='failed', summary='Thiếu dữ liệu'),
)
engines.say('ag_lan', 'work', 'Phần B xong.' + team_directive(op='done', summary='B xong'))
third_job = runner.submit(team['team_id'], 'Hai phần', as_job=True, client_msg_id='p3')
dispatch(runner)
work_status = {
    step['brief']: step['status']
    for step in teams.steps(third_job['task_id'])
    if step['kind'] == 'work'
}
check(
    'wave: the good sibling stays done when the other reports failed',
    work_status == {'Phần A': 'failed', 'Phần B': 'done'},
    work_status,
)

raise SystemExit(1 if failures else 0)
