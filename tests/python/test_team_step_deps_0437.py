"""Dependencies between the parts of a team plan: each part may carry an `id` and list the parts it
waits for in `after`.

Run with `python tests/run.py team_step_deps`.

Scripted engines only, no model is called. Parts with nothing in common run in the same wave; a
part waits only for the parts it names and receives only their results as inputs; a retry or a
help continuation keeps the part's label; and a store created before this change gains the new
columns.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import json
import os
import sqlite3
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-deps-')
# Automatic retries would hide the failed step the retry case looks for.
os.environ.pop('NAOTA_TEAM_AUTO_RETRIES', None)
STATE = Path(os.environ['NAOTA_STATE_DIR'])

import sessions  # noqa: E402
import task_store  # noqa: E402
import team_runner as TR  # noqa: E402
import team_store  # noqa: E402

fails = []

# agent key -> (slug, display name); Lan leads every team built here.
MEMBERS = {
    'ag_lan': ('lan', 'Lan'),
    'ag_minh': ('minh', 'Minh'),
    'ag_hoa': ('hoa', 'Hoa'),
    'ag_tu': ('tu', 'Tú'),
}


def check(name, cond, extra=''):
    print(('ok   ' if cond else 'FAIL ') + name + (f'  {extra!r}' if not cond else ''))
    if not cond:
        fails.append(name)


def directive(**op):
    return f'\n<!-- NAOTA_TEAM: {json.dumps(op, ensure_ascii=False)} -->'


def part(label, agent, brief, after=None):
    """One assign block of a plan, labelled, optionally waiting for other labels."""
    fields = {'op': 'assign', 'id': label, 'agent': agent, 'brief': brief}
    if after is not None:
        fields['after'] = after
    return directive(**fields)


def plan(*parts):
    return 'Chia.' + ''.join(parts)


def run(coro):
    return asyncio.run(coro)


class WaveEngine:
    """Scripted engine that also measures overlap. Agents named in expect_together() hold their
    next Work turn until all of them have started, which only happens if they share a wave."""

    def __init__(self):
        self.answers = {}
        self.calls = []
        self.live = 0
        self.peak = 0
        self.together = set()
        self.started = set()
        self.ready = None

    def expect_together(self, *agents):
        self.together = set(agents)
        self.started = set()
        self.ready = asyncio.Event()

    def say(self, agent, role, *answers):
        self.answers.setdefault((agent, role), []).extend(answers)

    async def _meet_partners(self, agent_key):
        self.started.add(agent_key)
        if self.started == self.together:
            self.ready.set()
        # A timeout means the parts did not overlap; the peak check then fails instead of hanging.
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self.ready.wait(), timeout=5)
        self.together.discard(agent_key)

    def engine_for(self, team, agent_key, role):
        async def answer(req):
            self.calls.append(req)
            self.live += 1
            self.peak = max(self.peak, self.live)
            try:
                if role == 'work' and agent_key in self.together:
                    await self._meet_partners(agent_key)
                else:
                    await asyncio.sleep(0)
                pending = self.answers.get((agent_key, role)) or []
                text = pending.pop(0) if pending else f'{agent_key} {role} xong'
                if isinstance(text, Exception):
                    raise text
            finally:
                self.live -= 1
            return {'text': text, 'tokens_in': 1, 'tokens_out': 1}

        return 'fake', 'fake-model', answer

    def order(self):
        return [(c['agent_key'], c['role']) for c in self.calls]

    def call(self, agent, role='work', n=0):
        matching = [c for c in self.calls if c['agent_key'] == agent and c['role'] == role]
        return matching[n] if len(matching) > n else {'prompt': ''}


def inputs_of(req):
    """Only the Inputs block of a step prompt; the history window above it may mention anything."""
    prompt = req.get('prompt') or ''
    start = prompt.find('Đầu vào:')
    return prompt[start:] if start >= 0 else ''


class World:
    """Fresh stores in their own folder, a runner on a WaveEngine and one four-member team."""

    def __init__(self, name, leader='ag_lan'):
        folder = STATE / name
        folder.mkdir()
        self.ss = sessions.SessionStore(db_path=folder / 'sessions.db')
        self.ts = task_store.TaskStore(folder / 'kanban.sqlite3')
        self.tm = team_store.TeamStore(folder / 'team.sqlite3')
        self.engine = WaveEngine()
        self.inbox = []
        self.runner = TR.TeamRunner(
            teams=self.tm,
            tasks=self.ts,
            sessions=self.ss,
            engine_for=self.engine.engine_for,
            agent_info=self._agent_info,
            publish=lambda e: None,
            notify=lambda team_id, text: self.inbox.append(text),
        )
        team_id = team_store.new_team_id()
        session_id = self.ss.create_session(brain='B', channel=f'team:{team_id}', title=name)
        self.tm.create_team('B', name, 'mô tả', session_id, team_id=team_id)
        for key, (slug, _display) in MEMBERS.items():
            self.tm.add_member(team_id, key, slug)
        self.tm.set_leader(team_id, leader)
        self.team = self.tm.get(team_id)

    @staticmethod
    def _agent_info(brain, key):
        slug, display = MEMBERS[key]
        return {'slug': slug, 'name': display, 'system': f'Bạn là {display}.'}

    def run_job(self, text, key):
        """Queue a job, let the dispatcher run it to the end, and return the submitted job."""
        job = self.runner.submit(self.team['team_id'], text, as_job=True, client_msg_id=key)
        run(self.runner.dispatch_once(wait=True))
        return job

    def status(self, job):
        return self.ts.get_task(job['task_id'])['status']

    def steps_of(self, job, agent):
        return [s for s in self.tm.steps(job['task_id']) if s['agent_key'] == agent]


def parsing_cases():
    notes = []
    parsed = []
    for op in (
        {'id': 'a'},
        {'id': 'b', 'after': ['a']},
        {'after': [1, 'b', 'zz', 9, True]},
        {'id': 'a', 'after': 'c'},
    ):
        label, after = TR.TeamRunner._plan_part(op, parsed, notes)
        parsed.append({'part': label, 'after': after})
    check(
        'labels: given id, then position for a missing one, a duplicate id gets its position',
        [entry['part'] for entry in parsed] == ['a', 'b', 'p3', 'p4'],
        parsed,
    )
    check(
        'after: a label above, a 1-based position above',
        parsed[1]['after'] == ['a'] and parsed[2]['after'] == ['a', 'b'],
        parsed,
    )
    check(
        'after: unknown, out of range, forward and boolean refs are dropped with a note',
        parsed[3]['after'] == [] and len(notes) == 4,
        notes,
    )


def join_cases():
    """A and B have no link and run together; C waits for both."""
    w = World('join')
    engine = w.engine
    engine.expect_together('ag_minh', 'ag_hoa')
    engine.say(
        'ag_lan',
        'plan',
        plan(
            part('a', 'ag_minh', 'Nghiên cứu đối thủ'),
            part('b', 'ag_hoa', 'Lấy số liệu bán hàng'),
            part('c', 'ag_tu', 'Viết kế hoạch', after=['a', 'b']),
        ),
    )
    engine.say('ag_minh', 'work', 'ĐỐI THỦ: X giảm giá')
    engine.say('ag_hoa', 'work', 'SỐ LIỆU: 120 đơn')
    job = w.run_job('Kế hoạch tháng', 'j1')
    order = engine.order()
    check(
        'join: the two independent parts run in one wave',
        engine.peak == 2 and sorted(order[1:3]) == [('ag_hoa', 'work'), ('ag_minh', 'work')],
        (engine.peak, order),
    )
    c_inputs = inputs_of(engine.call('ag_tu'))
    check(
        'join: C runs after both, with both results as inputs',
        order[3:4] == [('ag_tu', 'work')] and 'ĐỐI THỦ' in c_inputs and 'SỐ LIỆU' in c_inputs,
        (order, c_inputs[-400:]),
    )
    check(
        'join: the summary comes last and the job is done',
        order[-1] == ('ag_lan', 'synthesize') and w.status(job) == 'done',
        order,
    )
    held = [s for s in w.tm.steps(job['task_id']) if s['status'] == 'held']
    check('join: no step left held', not held)


def fan_out_cases():
    """B and C both wait only for A: they start together, each fed with A alone."""
    w = World('fan')
    engine = w.engine
    engine.say(
        'ag_lan',
        'plan',
        plan(
            part('a', 'ag_minh', 'Lấy số liệu'),
            part('b', 'ag_hoa', 'Viết bài từ số liệu', after=['a']),
            part('c', 'ag_tu', 'Làm ảnh từ số liệu', after=['a']),
        ),
    )
    engine.say('ag_minh', 'work', 'SỐ LIỆU A')
    engine.say('ag_hoa', 'work', 'BÀI B')
    engine.expect_together('ag_hoa', 'ag_tu')
    job = w.run_job('Bài và ảnh', 'j2')
    order = engine.order()
    check('fan: A first, alone', order[1:2] == [('ag_minh', 'work')], order)
    check(
        'fan: B and C start together once A is done (a `wait` plan would run them one by one)',
        engine.peak == 2 and sorted(order[2:4]) == [('ag_hoa', 'work'), ('ag_tu', 'work')],
        (engine.peak, order),
    )
    hoa_inputs = inputs_of(engine.call('ag_hoa'))
    tu_inputs = inputs_of(engine.call('ag_tu'))
    check("fan: each gets A's result", 'SỐ LIỆU A' in hoa_inputs and 'SỐ LIỆU A' in tu_inputs)
    check(
        "fan: a part's inputs hold only what it waited for (C does not read B)",
        'BÀI B' not in tu_inputs,
    )
    check('fan: done', w.status(job) == 'done')


def retry_cases():
    """A retried part keeps its label, so whatever waits on it still starts."""
    w = World('retry')
    engine = w.engine
    engine.say(
        'ag_lan',
        'plan',
        plan(part('a', 'ag_minh', 'Lấy số liệu'), part('b', 'ag_hoa', 'Viết báo cáo', after=['a'])),
    )
    engine.say('ag_minh', 'work', RuntimeError('engine hỏng'), 'SỐ LIỆU sau khi sửa')
    job = w.run_job('Báo cáo', 'j3')
    check(
        'retry: A fails, the job stops for the owner and B is still held',
        w.ts.get_task(job['task_id'])['block_kind'] == 'failed'
        and [s['status'] for s in w.steps_of(job, 'ag_hoa')] == ['held'],
    )
    w.runner.unblock(job['task_id'], 'retry')
    run(w.runner.dispatch_once(wait=True))
    check(
        "retry: the new A step keeps label 'a'",
        [s['part'] for s in w.steps_of(job, 'ag_minh')] == ['a', 'a'],
    )
    check(
        'retry: B runs with the retried result and the job finishes',
        'SỐ LIỆU sau khi sửa' in inputs_of(engine.call('ag_hoa')) and w.status(job) == 'done',
    )


def help_cases():
    """A part that asks a teammate keeps its label through the continuation."""
    w = World('help')
    engine = w.engine
    engine.say(
        'ag_lan',
        'plan',
        plan(part('a', 'ag_minh', 'Tính giá vốn'), part('b', 'ag_hoa', 'Đặt giá bán', after=['a'])),
    )
    ask_tu = directive(op='request_help', agent='ag_tu', question='Giá nhập?')
    engine.say('ag_minh', 'work', 'Cần số nhập hàng.' + ask_tu, 'GIÁ VỐN 50k')
    engine.say('ag_tu', 'help', 'Nhập 40k')
    job = w.run_job('Định giá', 'j4')
    order = engine.order()
    check(
        'help: A asks Tú, A continues, then B',
        order[1:5]
        == [('ag_minh', 'work'), ('ag_tu', 'help'), ('ag_minh', 'work'), ('ag_hoa', 'work')],
        order,
    )
    check("help: B reads A's final result", 'GIÁ VỐN 50k' in inputs_of(engine.call('ag_hoa')))
    check('help: done', w.status(job) == 'done')


def store_cases():
    """Release rules in the store, and the safety net for a dependency that never resolves."""
    w = World('store')
    tm = w.tm
    team_id = w.team['team_id']
    job_id = 't_store'

    def add(agent, brief, **extra):
        return tm.add_step(job_id, team_id, 'work', agent, 1, brief, [], **extra)

    step_a = add('ag_minh', 'A', part='a')
    step_b = add('ag_hoa', 'B', part='b', after=['a'])
    legacy = add('ag_tu', 'old held', held=True)
    check(
        'store: a step with `after` is held and keeps its label',
        tm.step(step_b['step_id'])['status'] == 'held'
        and tm.step(step_b['step_id'])['after'] == ['a']
        and tm.step(legacy['step_id'])['after'] is None,
    )
    check('store: nothing released while A is not done', tm.release_ready_steps(job_id, 1) == [])
    tm.finish_step(step_a['step_id'], 'done', 77, True)
    check("store: other revision's result does not count", tm.release_ready_steps(job_id, 2) == [])
    released = tm.release_ready_steps(job_id, 1)
    released_b = tm.step(step_b['step_id'])
    check(
        "store: B released with A's result as input",
        [s['step_id'] for s in released] == [step_b['step_id']]
        and 77 in released_b['input_refs']
        and released_b['status'] == 'queued',
    )
    check(
        'store: the old held step is left to the old rule',
        tm.step(legacy['step_id'])['status'] == 'held',
    )
    orphan = add('ag_lan', 'C', part='c', after=['zz'])
    check(
        'store: legacy_only skips a dependency step',
        tm.release_held_step(job_id, [], legacy_only=True)['step_id'] == legacy['step_id'],
    )
    check(
        'store: the safety net still releases it',
        tm.release_held_step(job_id, [])['step_id'] == orphan['step_id'],
    )
    return w.runner


def migration_cases():
    """A team store from before this change: drop the two columns, then reopen it."""
    db_path = STATE / 'old' / 'team.sqlite3'
    db_path.parent.mkdir()
    team_store.TeamStore(db_path)
    with sqlite3.connect(db_path) as con:
        con.execute('ALTER TABLE team_steps DROP COLUMN after_json')
        con.execute('ALTER TABLE team_steps DROP COLUMN part')
        con.execute(
            'INSERT INTO team_steps(step_id,task_id,team_id,seq,kind,agent_key,job_revision,brief,input_refs_json,'
            "status,created_at,updated_at) VALUES('st_old','t1','tm',1,'work','ag_minh',1,'x','[]','held',0,0)"
        )
    reopened = team_store.TeamStore(db_path)
    old_row = reopened.step('st_old')
    check(
        'migration: an old held row reads with no label and the old meaning',
        old_row['part'] == '' and old_row['after'] is None and old_row['status'] == 'held',
    )
    added = reopened.add_step('t1', 'tm', 'work', 'ag_hoa', 1, 'y', [], part='a', after=['b'])
    check('migration: new steps can be added', added['after'] == ['b'])


parsing_cases()
join_cases()
fan_out_cases()
retry_cases()
help_cases()
leader_runner = store_cases()
migration_cases()

# The plan prompt has to teach the leader the new fields.
plan_prompt = TR.TeamRunner._body_core(leader_runner, {'kind': 'plan'}, {})
check(
    'prompt: the leader is told about id, after and wait',
    '"after"' in plan_prompt and '"id"' in plan_prompt and '"wait": true' in plan_prompt,
)

raise SystemExit(1 if fails else 0)
