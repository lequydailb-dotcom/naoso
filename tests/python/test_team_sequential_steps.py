"""A Team job whose steps depend on one another runs them in order.

    python tests/python/test_team_sequential_steps.py        (fake engines, scratch stores)

The report: a three-step job (1: member A writes a proposal; 2: member B quotes it and names two
gaps "only after step 1 is done"; 3: A answers) ran step 2 in the same wave as step 1, so B saw
nothing. The leader's summary, posted a second after B's corrected answer, still said step 2 was
unfinished; step 3 never ran, yet the card read Done. What is pinned:
  1. `asks_sequential` picks up ordering words in Vietnamese (with or without diacritics) and in
     English, and ignores ordinary requests.
  2. A sequential request: every part after the first is held and runs only once everything
     before it is done, one at a time, with the earlier results as input; the summary comes last
     and sees every result.
  3. `"wait": true` on a single assign holds that part even without ordering words, while parts
     without it still run side by side.
  4. A member posting again after the results the summary read: the summary becomes evidence and
     the leader summarises again with the newer message.
  5. A job that still has a step to run is never marked done: it stops with the reason, and
     resuming runs what is left.
"""

from _paths import SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-seq-')
STATE = Path(os.environ['NAOTA_STATE_DIR'])

import sessions  # noqa: E402
import task_store  # noqa: E402
import team_store  # noqa: E402
import team_runner as TR  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  {extra!r}' if not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failures.append(name)


def team_op(**op):
    """The hidden directive a leader writes to hand out work."""
    return f'\n<!-- NAOTA_TEAM: {json.dumps(op, ensure_ascii=False)} -->'


MEMBERS = {'ag_lan': ('lan', 'Lan'), 'ag_minh': ('minh', 'Minh'), 'ag_hoa': ('hoa', 'Hoa')}


class ScriptedEngines:
    """Hands every (agent, role) its next scripted answer and tracks how many turns overlap.

    An answer may be a coroutine function taking the request, for answers that depend on what
    the prompt contained.
    """

    def __init__(self):
        self.script = {}
        self.calls = []
        self.running = 0
        self.most_at_once = 0
        self.must_overlap = set()
        self.overlap_started = set()
        self.all_overlapping = None

    def expect_parallel(self, *agents):
        self.must_overlap = set(agents)
        self.all_overlapping = asyncio.Event()

    def say(self, agent, role, *answers):
        self.script.setdefault((agent, role), []).extend(answers)

    async def _wait_for_partners(self, agent_key):
        self.overlap_started.add(agent_key)
        if self.overlap_started == self.must_overlap:
            self.all_overlapping.set()
        # A timeout reports broken concurrency instead of hanging the suite.
        await asyncio.wait_for(self.all_overlapping.wait(), timeout=5)

    def engine_for(self, team, agent_key, role):
        async def run(req):
            self.calls.append(req)
            self.running += 1
            self.most_at_once = max(self.most_at_once, self.running)
            try:
                if role == 'work' and agent_key in self.must_overlap:
                    await self._wait_for_partners(agent_key)
                else:
                    await asyncio.sleep(0)
                pending = self.script.get((agent_key, role)) or []
                answer = pending.pop(0) if pending else f'{agent_key} {role} xong'
                if callable(answer):
                    answer = await answer(req)
            finally:
                self.running -= 1
            return {'text': answer, 'tokens_in': 1, 'tokens_out': 1}

        return 'fake', 'fake-model', run

    def order(self):
        return [(c['agent_key'], c['role']) for c in self.calls]

    def prompt(self, index):
        return self.calls[index]['prompt'] if len(self.calls) > index else ''


def build_team(name, leader='ag_hoa'):
    """Fresh stores in their own folder, a team with all three members, and its runner."""
    folder = STATE / name
    folder.mkdir()
    chat_store = sessions.SessionStore(db_path=folder / 'sessions.db')
    job_store = task_store.TaskStore(folder / 'kanban.sqlite3')
    teams = team_store.TeamStore(folder / 'team.sqlite3')
    engines = ScriptedEngines()

    def agent_info(brain, key):
        slug, display = MEMBERS[key]
        return {'slug': slug, 'name': display, 'system': f'Bạn là {display}.'}

    runner = TR.TeamRunner(
        teams=teams,
        tasks=job_store,
        sessions=chat_store,
        engine_for=engines.engine_for,
        agent_info=agent_info,
        publish=lambda e: None,
        notify=lambda team_id, text: None,
    )
    team_id = team_store.new_team_id()
    session_id = chat_store.create_session(brain='B', channel=f'team:{team_id}', title=name)
    teams.create_team('B', name, 'mô tả', session_id, team_id=team_id)
    for key, (slug, _display) in MEMBERS.items():
        teams.add_member(team_id, key, slug)
    teams.set_leader(team_id, leader)
    return chat_store, job_store, teams, engines, runner, teams.get(team_id)


def submit_and_run(runner, team, request):
    job = runner.submit(team['team_id'], request, as_job=True, client_msg_id='j1')
    asyncio.run(runner.dispatch_once(wait=True))
    return job


# ------------------------------------------------------------------
# 1. Ordering words
# ------------------------------------------------------------------
SEQUENTIAL_REQUESTS = (
    'Bước 2 chỉ làm sau khi bước 1 xong',
    'buoc 2 chi lam sau khi buoc 1 hoan thanh',
    'Làm lần lượt từng người',
    'Làm TUẦN TỰ nhé',
    'Step 2 only after step 1 is done',
    'Run the parts one after another',
    'Do them sequentially',
)
ORDINARY_REQUESTS = (
    'Soạn kế hoạch ra mắt',
    'Viết bài và làm ảnh',
    'In order to launch, write a post',
    'Sau khi đọc, tóm tắt',
)
for text in SEQUENTIAL_REQUESTS:
    check(f'sequential: {text}', TR.asks_sequential(text))
for text in ORDINARY_REQUESTS:
    check(f'not sequential: {text}', not TR.asks_sequential(text))

# ------------------------------------------------------------------
# 2. The reported job: three steps in order
# ------------------------------------------------------------------
chat_store, job_store, teams, engines, runner, team = build_team('report')
REPORTED_REQUEST = (
    'Bước 1: Lan viết một đề xuất ngắn. Bước 2: chỉ sau khi bước 1 xong, Minh trích đề xuất của Lan và nêu 2 chỗ '
    'hở. Bước 3: Lan trả lời 2 chỗ hở đó.'
)
engines.say(
    'ag_hoa',
    'plan',
    'Chia ba bước.'
    + team_op(op='assign', agent='ag_lan', brief='Viết đề xuất')
    + team_op(op='assign', agent='ag_minh', brief='Trích đề xuất của Lan, nêu 2 chỗ hở')
    + team_op(op='assign', agent='ag_lan', brief='Trả lời 2 chỗ hở của Minh'),
)
engines.say('ag_lan', 'work', 'ĐỀ XUẤT: mở quầy thứ hai')


async def minh_quotes_proposal(req):
    if 'ĐỀ XUẤT: mở quầy thứ hai' in req['prompt']:
        return "Trích: 'mở quầy thứ hai'. Hở 1: chi phí. Hở 2: nhân sự."
    return 'Chưa thấy đề xuất nào của Lan'


async def lan_answers_gaps(req):
    if 'Hở 2: nhân sự' in req['prompt']:
        return 'TRẢ LỜI: chi phí và nhân sự đã có'
    return 'Chưa thấy chỗ hở nào'


engines.say('ag_minh', 'work', minh_quotes_proposal)
engines.say('ag_lan', 'work', lan_answers_gaps)
engines.say('ag_hoa', 'synthesize', 'TỔNG HỢP: đủ ba bước')
job = submit_and_run(runner, team, REPORTED_REQUEST)

EXPECTED_ORDER = [
    ('ag_hoa', 'plan'),
    ('ag_lan', 'work'),
    ('ag_minh', 'work'),
    ('ag_lan', 'work'),
    ('ag_hoa', 'synthesize'),
]
check(
    'report: plan, step 1, step 2, step 3, then the summary, in that order',
    engines.order() == EXPECTED_ORDER,
    engines.order(),
)
check('report: never two turns at once', engines.most_at_once == 1, engines.most_at_once)
check(
    "report: step 2 receives step 1's result as input",
    'ĐỀ XUẤT: mở quầy thứ hai' in engines.prompt(2),
    engines.prompt(2)[-600:],
)
check("report: step 3 receives step 2's result as input", 'Hở 2: nhân sự' in engines.prompt(3))
check(
    'report: the summary sees all three results',
    all(
        part in engines.prompt(4)
        for part in ('ĐỀ XUẤT: mở quầy', 'Hở 2: nhân sự', 'TRẢ LỜI: chi phí')
    ),
)
finished = job_store.get_task(job['task_id'])
check(
    'report: the job is done with the summary',
    finished['status'] == 'done' and 'TỔNG HỢP' in finished['result'],
    finished['status'],
)
check(
    'report: no step left held or queued',
    not [s for s in teams.steps(job['task_id']) if s['status'] in team_store.STEP_OPEN],
)
plan_prompt = engines.calls[0]['prompt']
check(
    'report: the plan prompt explains wait and one block per step',
    '"wait": true' in plan_prompt and 'kể cả khi cùng một người làm hai bước' in plan_prompt,
)

# ------------------------------------------------------------------
# 3. `wait` on a single assign
# ------------------------------------------------------------------
chat_store, job_store, teams, engines, runner, team = build_team('wait', leader='ag_lan')
engines.expect_parallel('ag_minh', 'ag_hoa')
engines.say(
    'ag_lan',
    'plan',
    'Chia.'
    + team_op(op='assign', agent='ag_minh', brief='Viết nội dung')
    + team_op(op='assign', agent='ag_hoa', brief='Làm ảnh')
    + team_op(op='assign', agent='ag_lan', brief='Duyệt nội dung và ảnh', wait=True),
)
engines.say('ag_minh', 'work', 'NỘI DUNG xong')
engines.say('ag_hoa', 'work', 'ẢNH xong')
job = submit_and_run(runner, team, 'Soạn bài ra mắt')
order = engines.order()
check(
    'wait: the two free parts still run in one wave',
    engines.most_at_once == 2 and sorted(order[1:3]) == [('ag_hoa', 'work'), ('ag_minh', 'work')],
    (engines.most_at_once, order),
)
check(
    'wait: the waiting part runs after both, with both results',
    order[3:4] == [('ag_lan', 'work')]
    and 'NỘI DUNG xong' in engines.prompt(3)
    and 'ẢNH xong' in engines.prompt(3),
    order,
)
check(
    'wait: then the summary, and the job is done',
    order[-1] == ('ag_lan', 'synthesize')
    and job_store.get_task(job['task_id'])['status'] == 'done',
    order,
)

# ------------------------------------------------------------------
# 4. A member posts again after the results the summary read
# ------------------------------------------------------------------
chat_store, job_store, teams, engines, runner, team = build_team('stale', leader='ag_lan')
engines.say(
    'ag_lan',
    'plan',
    'Chia.'
    + team_op(op='assign', agent='ag_minh', brief='phần A')
    + team_op(op='assign', agent='ag_hoa', brief='phần B'),
)
engines.say('ag_minh', 'work', 'Minh: phần A chưa đủ dữ liệu')
engines.say('ag_hoa', 'work', 'Hoa: phần B xong')


async def summary_overtaken(req):
    # While the leader writes, Minh corrects himself in the team chat (as a volunteer turn would).
    runner._post(
        team, 'Minh sửa: phần A đã xong với số liệu mới', author_kind='agent', author_ref='ag_minh'
    )
    return 'TỔNG HỢP CŨ: phần A chưa xong'


async def summary_with_correction(req):
    if 'Minh sửa: phần A đã xong' in req['prompt']:
        return 'TỔNG HỢP MỚI: cả hai phần xong'
    return 'TỔNG HỢP SAI'


engines.say('ag_lan', 'synthesize', summary_overtaken, summary_with_correction)
job = submit_and_run(runner, team, 'Hai phần')
finished = job_store.get_task(job['task_id'])
check(
    'stale: the leader summarises again with the newer message',
    [c for c in engines.order() if c[1] == 'synthesize'] == [('ag_lan', 'synthesize')] * 2,
    engines.order(),
)
check(
    'stale: the job result is the new summary',
    finished['status'] == 'done' and 'TỔNG HỢP MỚI' in finished['result'],
    (finished['status'], finished.get('result')),
)
team_messages = chat_store.get_team_messages_page(team['session_id'], limit=200)['messages']
old_summary_meta = (
    next((m for m in team_messages if 'TỔNG HỢP CŨ' in m['content']), {}).get('meta') or {}
)
check(
    'stale: the old summary stays as evidence, not the job result',
    old_summary_meta.get('superseded') is True and not old_summary_meta.get('job_result'),
    old_summary_meta or None,
)

# ------------------------------------------------------------------
# 5. Never done while a step is left
# ------------------------------------------------------------------
chat_store, job_store, teams, engines, runner, team = build_team('guard', leader='ag_lan')


async def plan_leaving_a_step(req):
    # A step shows up while the leader plans (standing in for any path that leaves one behind).
    teams.add_step(
        req['task_id'], team['team_id'], 'work', 'ag_minh', 1, 'phần còn lại', [], held=True
    )
    return 'Việc nhỏ, em làm luôn: xong'


engines.say('ag_lan', 'plan', plan_leaving_a_step)
engines.say('ag_minh', 'work', 'Minh: phần còn lại xong')
job = submit_and_run(runner, team, 'Việc nhỏ')
stopped = job_store.get_task(job['task_id'])
check(
    'guard: a job with a step left is not done',
    stopped['status'] == 'team_blocked' and stopped['block_kind'] == 'failed',
    (stopped['status'], stopped.get('block_kind')),
)
check(
    'guard: the reason says steps have not run',
    any(
        words in (stopped.get('block_reason') or '') for words in ('bước chưa chạy', 'have not run')
    ),
    stopped.get('block_reason'),
)
resumed = runner.unblock(job['task_id'], 'resume')
asyncio.run(runner.dispatch_once(wait=True))
check(
    'guard: resuming runs what is left, then the job closes',
    resumed
    and job_store.get_task(job['task_id'])['status'] == 'done'
    and ('ag_minh', 'work') in engines.order(),
    (job_store.get_task(job['task_id'])['status'], engines.order()),
)

print()
if failures:
    print(f'{len(failures)} FAIL')
    raise SystemExit(1)
print('ALL PASS')
