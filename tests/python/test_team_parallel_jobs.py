"""A team runs its jobs side by side and only waits where one needs another's result (2026-11-12, 17/11/2026).

    python tests/run.py team_parallel_jobs

A customer (12/11): "việc nó chạy tuần tự trong khi 2 agent 2 việc khác nhau có thể chạy song
song, chỉ tuần tự khi thằng này làm xong có kết quả rồi mới tới thằng kia". The owner (17/11):
"anh muốn chạy song song và chỉ đợi nhau khi việc của người này cần đợi kết quả của người kia
... giống như mỗi người đi làm việc của họ khi được giao", "anh không muốn giới hạn team làm
việc luôn".

- Every waiting job starts at once; neither a team's jobs nor the number of working teams is
  capped (NAOTA_TEAM_JOBS and NAOTA_TEAM_PARALLEL can still set a cap).
- Jobs for the whole team no longer queue behind the deputy lead.
- Two jobs of one assistant both start; the assistant takes its turns one at a time in the
  order given, and a step waiting on a teammate busy in the same team is never stopped as
  "busy too long".
- A job phrased as a sequence ("sau khi ... xong") waits for everything before it, and nothing
  overtakes it.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import itertools
import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

WORKDIR = Path(tempfile.mkdtemp(prefix='naota-team-parallel-jobs-'))
os.environ.setdefault('NAOTA_STATE_DIR', str(WORKDIR / 'state'))
(WORKDIR / 'state').mkdir(exist_ok=True)

import sessions  # noqa: E402
import task_store  # noqa: E402
import team_runner as TR  # noqa: E402
import team_store  # noqa: E402

fails = []
OVERLAP_TIMEOUT = 10.0
ASSISTANTS = ('lan', 'minh', 'hoa', 'tu', 'an')
_world_numbers = itertools.count(1)


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:500]}' if extra != '' and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        fails.append(name)


class ScriptedEngine:
    """Fake engine with a queue of answers per (assistant, role).

    An answer may be an async function, awaited with the request. `peak[agent]` records the most
    turns of that assistant ever in flight at once; `order` records every turn as it starts.
    """

    def __init__(self):
        self.script = {}
        self.order = []
        self.in_flight = {}
        self.peak = {}

    def say(self, agent, role, *answers):
        self.script.setdefault((agent, role), []).extend(answers)

    def engine_for(self, team, agent_key, role):
        async def take_turn(request):
            self.order.append((agent_key, role))
            self.in_flight[agent_key] = self.in_flight.get(agent_key, 0) + 1
            self.peak[agent_key] = max(self.peak.get(agent_key, 0), self.in_flight[agent_key])
            try:
                queued = self.script.get((agent_key, role)) or []
                answer = queued.pop(0) if queued else f'{agent_key} {role} xong'
                if callable(answer):
                    answer = await answer(request)
                return {'text': answer}
            finally:
                self.in_flight[agent_key] -= 1

        return 'aux', 'fake-model', take_turn


@dataclass
class World:
    runner: object
    teams: object
    tasks: object
    engine: ScriptedEngine
    team: dict
    new_team: object

    def job(self, text, assignee=None, client_id=None, team=None):
        """Queue a job for `assignee` (an agent key), or for the lead to plan when None."""
        target = team or self.team
        submitted = self.runner.submit(
            target['team_id'],
            text,
            mentions=[assignee] if assignee else [],
            as_job=True,
            client_msg_id=client_id or text,
        )
        return submitted['task_id']

    def running(self, team=None):
        return [
            row['id'] for row in self.tasks.team_queue((team or self.team)['team_id'])['running']
        ]

    def waiting(self, team=None):
        return [
            row['id'] for row in self.tasks.team_queue((team or self.team)['team_id'])['waiting']
        ]

    def status(self, task_id):
        return self.tasks.get_task(task_id)['status']

    def all_done(self, task_ids):
        return all(self.status(task_id) == 'done' for task_id in task_ids)

    def status_report(self, task_ids):
        return [
            (self.status(task_id), self.tasks.get_task(task_id).get('block_kind'))
            for task_id in task_ids
        ]


def agent_profile(root, key):
    slug = key[3:]
    if slug not in ASSISTANTS:
        return None
    return {
        'slug': slug,
        'name': slug.capitalize(),
        'system': slug,
        'model': '',
        'model_provider': '',
    }


def build_world(label, members=ASSISTANTS, **runner_options):
    folder = WORKDIR / f'{next(_world_numbers):02d}-{label}'
    folder.mkdir()
    chats = sessions.SessionStore(db_path=folder / 'chat.db')
    tasks = task_store.TaskStore(folder / 'kanban.sqlite3')
    teams = team_store.TeamStore(folder / 'team.sqlite3')
    engine = ScriptedEngine()
    runner = TR.TeamRunner(
        teams=teams,
        tasks=tasks,
        sessions=chats,
        engine_for=engine.engine_for,
        agent_info=agent_profile,
        **runner_options,
    )

    def new_team(name, team_members=members, leader='ag_lan'):
        team_id = team_store.new_team_id()
        chat_id = chats.create_session(brain=str(folder), channel=f'team:{team_id}')
        teams.create_team(str(folder), name, '', chat_id, team_id=team_id)
        for slug in team_members:
            teams.add_member(team_id, f'ag_{slug}', slug)
        if leader:
            teams.set_leader(team_id, leader)
        return teams.get(team_id)

    return World(runner, teams, tasks, engine, new_team(label), new_team)


def require_overlap(engine, first, second):
    """Make the work turns of two assistants finish only if both are in flight together."""
    started = {first: asyncio.Event(), second: asyncio.Event()}

    def meet(me, other):
        async def answer(request):
            started[me].set()
            await asyncio.wait_for(started[other].wait(), OVERLAP_TIMEOUT)
            return f'{me} xong'

        return answer

    engine.say(first, 'work', meet(first, second))
    engine.say(second, 'work', meet(second, first))


async def one_pass(world, snapshot):
    """One dispatcher pass; returns (claimed ids, snapshot(world) taken right after it)."""
    claimed = await world.runner.dispatch_once(wait=False)
    seen = snapshot(world)
    await world.runner.wait_jobs()
    return claimed, seen


# ---- Two assistants, two jobs: at the same time ----
pair = build_world('hai-nguoi')
ad_copy = pair.job('Viết bài quảng cáo', 'ag_minh')
banner = pair.job('Thiết kế banner', 'ag_hoa')


async def run_overlapping_pair():
    require_overlap(pair.engine, 'ag_minh', 'ag_hoa')
    return await one_pass(pair, World.running)


claimed, running_now = asyncio.run(run_overlapping_pair())
check(
    'two jobs of two assistants are both taken by one pass of the dispatcher',
    sorted(claimed) == sorted([ad_copy, banner]),
    claimed,
)
check(
    'and both are running at that moment',
    sorted(running_now) == sorted([ad_copy, banner]),
    running_now,
)
check(
    'each finished (each waited for the other to be in flight, so they did overlap)',
    pair.all_done([ad_copy, banner]),
    (pair.status(ad_copy), pair.status(banner), pair.tasks.get_task(ad_copy).get('block_reason')),
)

# ---- Two jobs of one assistant: both start, Minh takes one turn at a time, in order ----
same_agent = build_world('cung-nguoi')
minh_first = same_agent.job('Minh việc 1', 'ag_minh')
minh_second = same_agent.job('Minh việc 2', 'ag_minh')
hoa_job = same_agent.job('Hoa việc 1', 'ag_hoa')
same_agent.teams.set_caps(same_agent.team['team_id'], {'busy_wait_s': 0.05})


async def slow_minh_turn(request):
    # Far longer than busy_wait_s, so the other job's step really has to wait for Minh.
    await asyncio.sleep(0.4)
    return 'Minh xong'


async def run_same_agent():
    same_agent.engine.say('ag_minh', 'work', slow_minh_turn, slow_minh_turn)
    return await one_pass(same_agent, lambda w: (w.running(), w.waiting()))


_, (running_now, waiting_now) = asyncio.run(run_same_agent())
same_agent_jobs = (minh_first, minh_second, hoa_job)
check(
    "Minh's two jobs and Hoa's job all start in one pass",
    sorted(running_now) == sorted(same_agent_jobs) and waiting_now == [],
    (running_now, waiting_now),
)
engine = same_agent.engine
check('Minh still works one turn at a time', engine.peak.get('ag_minh') == 1, engine.peak)
minh_work = ('ag_minh', 'work')
check(
    'in the order the jobs were given',
    [turn for turn in engine.order if turn == minh_work] == [minh_work] * 2
    and engine.order.index(minh_work) < len(engine.order),
)
check(
    "the step that waited for Minh, busy in the same team, is not stopped as 'busy too long'",
    same_agent.all_done(same_agent_jobs),
    same_agent.status_report(same_agent_jobs),
)

# ---- A job phrased as a sequence waits for everything before it; nothing overtakes it ----
sequence = build_world('thu-tu')
research = sequence.job('Nghiên cứu đối thủ', 'ag_minh')
write_up = sequence.job('Sau khi nghiên cứu xong thì viết bài theo kết quả đó', 'ag_hoa')
photos = sequence.job('Chụp ảnh sản phẩm', 'ag_tu')


async def run_three_passes():
    _, first_wave = await one_pass(sequence, World.running)
    _, second_wave = await one_pass(sequence, World.running)
    await one_pass(sequence, World.running)
    return first_wave, second_wave


first_wave, second_wave = asyncio.run(run_three_passes())
check(
    'the job that asks to come after waits, and the job behind it does not start ahead of it',
    first_wave == [research],
    first_wave,
)
check(
    'once the first is over, the ordered job runs, with the next one beside it',
    sorted(second_wave) == sorted([write_up, photos]),
    second_wave,
)
check('all three end', sequence.all_done((research, write_up, photos)))

# ---- No cap: every job runs at once ----
uncapped = build_world('khong-gioi-han')
eight_jobs = [
    uncapped.job(f'Việc {i} của {slug}', f'ag_{slug}')
    for i in range(2)
    for slug in ('minh', 'hoa', 'tu', 'an')
]
claimed, running_now = asyncio.run(one_pass(uncapped, World.running))
check(
    'eight jobs of four assistants all run at once',
    sorted(running_now) == sorted(eight_jobs) and sorted(claimed) == sorted(eight_jobs),
    (len(running_now), len(claimed)),
)
check('and all end', uncapped.all_done(eight_jobs))
limits = {
    row['key']: row['value']
    for row in uncapped.runner.authority_view(uncapped.team['team_id']).get('limits') or []
}
check(
    'the limits table says no cap for the jobs of a team and the teams at work (None = Không giới hạn)',
    'running_jobs' in limits
    and limits['running_jobs'] is None
    and 'max_parallel_teams' in limits
    and limits['max_parallel_teams'] is None,
    limits,
)
runner = uncapped.runner
check(
    'by default the runner caps neither',
    runner.team_jobs is None and runner.max_parallel_teams is None,
    (runner.team_jobs, runner.max_parallel_teams),
)

# ---- Jobs for the whole team no longer wait behind the deputy lead ----
whole_team = build_world('pho-nhom')
weekly_plan = whole_team.job('Lên kế hoạch tuần')
monthly_plan = whole_team.job('Lên kế hoạch tháng')
file_cleanup = whole_team.job('Dọn file', 'ag_tu')
_, running_now = asyncio.run(one_pass(whole_team, World.running))
team_jobs = (weekly_plan, monthly_plan, file_cleanup)
check(
    "two jobs for the whole team and a member's job all run together",
    sorted(running_now) == sorted(team_jobs),
    running_now,
)
check('all three end', whole_team.all_done(team_jobs), whole_team.status_report(team_jobs))

# ---- NAOTA_TEAM_JOBS=1 brings back one job at a time ----
os.environ['NAOTA_TEAM_JOBS'] = '1'
try:
    single = build_world('mot-viec')
finally:
    os.environ.pop('NAOTA_TEAM_JOBS', None)
job_a = single.job('Việc A', 'ag_minh')
single.job('Việc B', 'ag_hoa')
_, running_now = asyncio.run(one_pass(single, World.running))
check('NAOTA_TEAM_JOBS=1 gives one job at a time back', running_now == [job_a])

# ---- NAOTA_TEAM_PARALLEL / max_parallel_teams still caps working teams when set ----
pooled = build_world('hai-team', max_parallel_teams=2)
second_team = pooled.new_team('team-hai')
first_team_jobs = [pooled.job(f'A {slug}', f'ag_{slug}') for slug in ('minh', 'hoa', 'tu')]
second_team_job = pooled.job('B minh', 'ag_minh', client_id='b-minh', team=second_team)
_, running_now = asyncio.run(one_pass(pooled, lambda w: (w.running(), w.running(second_team))))
check(
    'a team with three running jobs leaves the second team its place (pool of 2 teams)',
    sorted(running_now[0]) == sorted(first_team_jobs) and running_now[1] == [second_team_job],
    running_now,
)

# ---- The store: a named job is claimed only while waiting, in its own team, under the limit ----
claims = build_world('kho')
other_team = claims.new_team('kho-hai')
k1 = claims.job('K1', 'ag_minh')
k2 = claims.job('K2', 'ag_hoa')
k3 = claims.job('K3', 'ag_tu')
team_id = claims.team['team_id']


def claim(team, **kwargs):
    return claims.tasks.claim_team_next(team, 'w', **kwargs)


check(
    'the named job is taken, not the head',
    (claim(team_id, max_running=2, task_id=k2) or {}).get('id') == k2,
)
check(
    'a job that already runs is not taken twice',
    claim(team_id, max_running=2, task_id=k2) is None,
)
check(
    'a job of another team is not taken',
    claim(other_team['team_id'], max_running=2, task_id=k1) is None,
)
check(
    'without a name: the head, as before',
    (claim(team_id, max_running=2) or {}).get('id') == k1,
)
check(
    'at the limit nothing more is taken',
    claim(team_id, max_running=2, task_id=k3) is None,
)
check(
    'max_running=None: no limit in the store either',
    (claim(team_id, max_running=None, task_id=k3) or {}).get('id') == k3,
)

print('')
if fails:
    print(f'RED: {len(fails)}')
    sys.exit(1)
print('All green.')
