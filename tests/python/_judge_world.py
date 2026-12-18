"""Builds a real "world" for the per-agent judge tests (T3 part J): a temporary SQLite store (team,
tasks, judge), the real team runner, a FAKE team-turn engine and a FAKE judge engine. The fake
engine raises if it is called with an unknown role, and `real_engine_guard` blocks every route to
a real engine.

Not a test file (the name starts with `_`), so `tests/run.py` does not run it directly."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import re
import tempfile
import time
from pathlib import Path

import agent_judge as judge_mod  # noqa: E402
import agent_judge_store as judge_store_mod  # noqa: E402
import agent_ledger as ledger_mod  # noqa: E402
import feedback_projector as projector_mod  # noqa: E402
import resonance_store as resonance_store_mod  # noqa: E402
import sessions  # noqa: E402
import task_store  # noqa: E402
import team_runner as team_runner_mod  # noqa: E402
import team_store  # noqa: E402

TEMP = Path(tempfile.mkdtemp(prefix='naota-judge-world-'))
_counter = [0]

fails: list = []


def check(name, cond, extra=''):
    print(
        ('ok   ' if cond else 'FAIL ')
        + name
        + (f'  {str(extra)[:500]}' if extra and not cond else '')
    )
    if not cond:
        fails.append(name)


def finish():
    if fails:
        print(f'\n{len(fails)} FAIL')
        raise SystemExit(1)
    print('\nOK')
    raise SystemExit(0)


# Fake team-turn engine: records every call (role, agent) and answers from a script.
class FakeTeamEngine:
    def __init__(self):
        self.calls = []
        self.script = {}

    def engine_for(self, team, key, role):
        async def run(req):
            self.calls.append({'agent': key, 'role': role, 'prompt': req['prompt']})
            queued = self.script.get((key, role)) or []
            return {
                'text': queued.pop(0) if queued else f'{key} {role} trả lời',
                'tokens_in': 1,
                'tokens_out': 1,
            }

        return 'fake', 'fake-model', run

    def roles(self, role):
        return [call for call in self.calls if call['role'] == role]


# Fake judge engine. `decide(prompt)` returns raw JSON or raises; by default every person is `silent`.
class FakeJudgeEngine:
    def __init__(self):
        self.prompts = []
        self.decide = None
        self.delay = 0.0
        self.raise_exc = None
        self.unavailable = False

    async def ask(self, prompt, purpose, started):
        if self.unavailable:
            raise judge_mod.EngineUnavailable('fake engine unavailable')
        started()
        self.prompts.append(prompt)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.raise_exc is not None:
            raise self.raise_exc
        if self.decide is None:
            agent_keys = re.findall(r'^- \[([^\]]+)\]', prompt, re.M)
            return json.dumps(
                {
                    'decisions': [
                        {'agent_key': k, 'verdict': 'silent', 'score': 0.1, 'reason': 'không'}
                        for k in agent_keys
                    ]
                }
            )
        return self.decide(prompt)


# Builds batch JSON: by_key maps agent_key to (verdict, score[, wait_for, ask_clarify]).
def batch(**by_key):
    entries = []
    for k, outcome in by_key.items():
        d = {
            'agent_key': k,
            'verdict': outcome[0],
            'score': outcome[1],
            'reason': f'lý do {outcome[0]}',
        }
        if len(outcome) > 2:
            d['wait_for'] = outcome[2]
        if len(outcome) > 3:
            d['ask_clarify'] = outcome[3]
        entries.append(d)
    return json.dumps({'decisions': entries}, ensure_ascii=False)


def keys_in(prompt):
    return re.findall(r'^- \[([^\]]+)\]', prompt, re.M)


class World:
    def __init__(
        self,
        label,
        members=('lan', 'minh', 'hoa'),
        roles=None,
        enabled=(),
        lead_agent='lan',
        clock=None,
    ):
        _counter[0] += 1
        d = TEMP / f'{_counter[0]:02d}-{label}'
        d.mkdir()
        self.dir = d
        self.gs = resonance_store_mod.GoalStore(d / 'resonance.sqlite3')
        self.ss = sessions.SessionStore(db_path=d / 'chat.db')
        self.ts = task_store.TaskStore(d / 'kanban.sqlite3')
        self.tm = team_store.TeamStore(d / 'team.sqlite3')
        self.js = judge_store_mod.JudgeStore(d / 'agent_judge.sqlite3')
        self.owner = resonance_store_mod.Principal('owner', 'owner', str(d))
        self.roles = dict(roles or {})
        self.keys = {}
        for agent_slug in members:
            agent = self.gs.agent_register(self.owner, agent_slug)
            if agent_slug in enabled:
                agent = self.gs.agent_set_enabled(self.owner, agent_slug, True)
            self.keys[agent_slug] = agent['agent_key']
        self.slug_of = {outcome: k for k, outcome in self.keys.items()}
        self.eng = FakeTeamEngine()
        self.jeng = FakeJudgeEngine()
        self.now = [time.time()]
        self.clock = clock or (lambda: self.now[0])
        self.ledger = ledger_mod.CallLedger(self.gs)
        self.wake = ledger_mod.WakeReasons(self.gs)
        self.judge = judge_mod.Judge(
            store=self.js,
            ledger=lambda: self.ledger,
            wake=lambda: self.wake,
            ask=judge_mod.mark_test_fake(self.jeng.ask),
            engine_label=lambda: ('fake-aux', 'fake-judge-model'),
            resonance_on=lambda key: bool((self.gs.agent_any(key) or {}).get('enabled')),
            resumed_at=lambda key, ctx: self.gs.resumed_at(key, ctx),
            clock=self.clock,
            timeout_s=2.0,
        )
        holder = {}
        self.pj = projector_mod.FeedbackProjector(
            resonance=lambda: self.gs,
            sessions=lambda: self.ss,
            teams=lambda: self.tm,
            team_view=lambda t, s, m: holder['r'].team_message_view(t, s, m),
            judge_label=self.judge.label,
        )
        self.runner = team_runner_mod.TeamRunner(
            teams=self.tm,
            tasks=self.ts,
            sessions=self.ss,
            engine_for=self.eng.engine_for,
            publish=lambda e: None,
            agent_info=self.agent_info,
            projector=self.pj,
            ceiling=ledger_mod.TeamCeiling(self.gs),
            judge=self.judge,
        )
        holder['r'] = self.runner
        team_id = team_store.new_team_id()
        team_session_id = self.ss.create_session(brain=str(d), channel=f'team:{team_id}')
        self.tm.create_team(str(d), 'Đội vận hành', '', team_session_id, team_id=team_id)
        for agent_slug in members:
            self.tm.add_member(team_id, self.keys[agent_slug], agent_slug)
        if lead_agent:
            self.tm.set_leader(team_id, self.keys[lead_agent])
        self.team_id = team_id
        self.ctx = f'team:{team_id}'
        self._cm = 0

    def agent_info(self, root, key):
        agent_slug = self.slug_of.get(key)
        if agent_slug is None:
            return None
        return {
            'slug': agent_slug,
            'name': agent_slug.capitalize(),
            'system': '',
            'role': self.roles.get(agent_slug, ''),
        }

    @property
    def team(self):
        return self.tm.get(self.team_id)

    def k(self, agent_slug):
        return self.keys[agent_slug]

    # The owner sends a message through the same path as the route (submit, then run_message), and
    # waits for all background work.
    def send(self, text, mentions=()):
        self._cm += 1
        holder = {}

        async def drive():
            self.runner._bind_loop()
            holder['sub'] = submission = await asyncio.to_thread(
                self.runner.submit,
                self.team_id,
                text,
                mentions=[self.keys[m] for m in mentions],
                client_msg_id=f'c{self._cm}-{time.time()}',
            )
            if submission['replies'] or submission.get('judge'):
                await self.runner.run_message(submission)
            await self.runner.wait_background()

        asyncio.run(drive())
        return holder['sub']

    # Calls one synchronous runner operation on a worker thread, like the route does, then waits for
    # the background work it spawned.
    def do(self, fn, *args, **kw):
        holder = {}

        async def drive():
            self.runner._bind_loop()
            holder['v'] = await asyncio.to_thread(fn, *args, **kw)
            await asyncio.sleep(0)
            await self.runner.wait_background()

        asyncio.run(drive())
        return holder.get('v')

    def drain(self):
        async def drive():
            await self.runner.wait_background()

        asyncio.run(drive())

    def decisions(self, agent_slug=None, kind=None):
        rows = self.js.decisions(self.keys[agent_slug] if agent_slug else None, self.ctx, 500)
        return [row for row in rows if kind is None or row['kind'] == kind]

    def judge_calls(self):
        return [row for row in self.ledger.rows() if row['purpose'] == 'judge_batch']

    def messages(self):
        return self.ss.team_messages_after(self.team['session_id'], 0, 200)
