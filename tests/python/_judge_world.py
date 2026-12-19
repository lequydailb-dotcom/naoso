"""Test fixture for the per-agent judge (T3 part J): a whole working "world" on temp SQLite files.

A World holds the team, task, judge and goal stores, the real team runner, a FAKE engine for team
turns and a FAKE judge engine. The fake team engine fails loudly on a role it was not scripted
for, and `real_engine_guard` closes every path to a real engine.

The leading underscore keeps `tests/run.py` from running this file as a test of its own.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import re
import tempfile
import time
from dataclasses import dataclass, field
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
_ROSTER_LINE = re.compile(r'^- \[([^\]]+)\]', re.M)

fails: list = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:500]}' if extra and not cond else ''
    print(f'{"ok  " if cond else "FAIL"} {name}{detail}')
    if not cond:
        fails.append(name)


def finish():
    print(f'\n{len(fails)} FAIL' if fails else '\nOK')
    raise SystemExit(1 if fails else 0)


def keys_in(prompt):
    """Agent keys listed in a judge prompt, one `- [key]` line each."""
    return _ROSTER_LINE.findall(prompt)


@dataclass(eq=False)
class FakeTeamEngine:
    """Team-turn engine that logs every call (agent, role, prompt) and replies from `script`,
    a map of (agent_key, role) to a queue of texts."""

    calls: list = field(default_factory=list)
    script: dict = field(default_factory=dict)

    def engine_for(self, team, key, role):
        async def run(req):
            self.calls.append({'agent': key, 'role': role, 'prompt': req['prompt']})
            pending = self.script.get((key, role)) or []
            text = pending.pop(0) if pending else f'{key} {role} trả lời'
            return {'text': text, 'tokens_in': 1, 'tokens_out': 1}

        return 'fake', 'fake-model', run

    def roles(self, role):
        return [call for call in self.calls if call['role'] == role]


@dataclass(eq=False)
class FakeJudgeEngine:
    """Judge engine double. Set `decide(prompt)` to return raw JSON (or raise); left unset, every
    listed person is judged `silent`. `delay`, `raise_exc` and `unavailable` simulate a slow,
    crashing or missing engine."""

    prompts: list = field(default_factory=list)
    decide: object = None
    delay: float = 0.0
    raise_exc: object = None
    unavailable: bool = False

    async def ask(self, prompt, purpose, started):
        if self.unavailable:
            raise judge_mod.EngineUnavailable('fake engine unavailable')
        started()
        self.prompts.append(prompt)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.raise_exc is not None:
            raise self.raise_exc
        if self.decide is not None:
            return self.decide(prompt)
        quiet = [
            {'agent_key': key, 'verdict': 'silent', 'score': 0.1, 'reason': 'không'}
            for key in keys_in(prompt)
        ]
        return json.dumps({'decisions': quiet})


def batch(**by_key):
    """Judge reply JSON. Each keyword maps an agent_key to (verdict, score[, wait_for[,
    ask_clarify]])."""
    decisions = []
    for key, outcome in by_key.items():
        verdict, score = outcome[0], outcome[1]
        decision = {'agent_key': key, 'verdict': verdict, 'score': score}
        decision['reason'] = f'lý do {verdict}'
        for position, field_name in ((2, 'wait_for'), (3, 'ask_clarify')):
            if len(outcome) > position:
                decision[field_name] = outcome[position]
        decisions.append(decision)
    return json.dumps({'decisions': decisions}, ensure_ascii=False)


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
        home = TEMP / f'{_counter[0]:02d}-{label}'
        home.mkdir()
        self.dir = home
        self._open_stores(home)
        self.owner = resonance_store_mod.Principal('owner', 'owner', str(home))
        self.roles = dict(roles or {})
        self.keys = {member: self._register(member, member in enabled) for member in members}
        self.slug_of = {key: slug for slug, key in self.keys.items()}
        self.eng = FakeTeamEngine()
        self.jeng = FakeJudgeEngine()
        self.now = [time.time()]
        self.clock = clock or (lambda: self.now[0])
        self.ledger = ledger_mod.CallLedger(self.gs)
        self.wake = ledger_mod.WakeReasons(self.gs)
        self.judge = self._build_judge()
        self._wire_runner()
        self._create_team(home, members, lead_agent)
        self._sent_count = 0

    def _register(self, member, switched_on):
        record = self.gs.agent_register(self.owner, member)
        if switched_on:
            record = self.gs.agent_set_enabled(self.owner, member, True)
        return record['agent_key']

    def _open_stores(self, home):
        self.gs = resonance_store_mod.GoalStore(home / 'resonance.sqlite3')
        self.ss = sessions.SessionStore(db_path=home / 'chat.db')
        self.ts = task_store.TaskStore(home / 'kanban.sqlite3')
        self.tm = team_store.TeamStore(home / 'team.sqlite3')
        self.js = judge_store_mod.JudgeStore(home / 'agent_judge.sqlite3')

    def _resonance_enabled(self, key):
        return bool((self.gs.agent_any(key) or {}).get('enabled'))

    def _build_judge(self):
        return judge_mod.Judge(
            store=self.js,
            ledger=lambda: self.ledger,
            wake=lambda: self.wake,
            ask=judge_mod.mark_test_fake(self.jeng.ask),
            engine_label=lambda: ('fake-aux', 'fake-judge-model'),
            resonance_on=self._resonance_enabled,
            resumed_at=lambda key, ctx: self.gs.resumed_at(key, ctx),
            clock=self.clock,
            timeout_s=2.0,
        )

    def _wire_runner(self):
        # The projector needs the runner's message view, and the runner needs the projector, so
        # the projector reads `self.runner` lazily.
        self.pj = projector_mod.FeedbackProjector(
            resonance=lambda: self.gs,
            sessions=lambda: self.ss,
            teams=lambda: self.tm,
            team_view=lambda t, s, m: self.runner.team_message_view(t, s, m),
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

    def _create_team(self, home, members, lead_agent):
        new_id = team_store.new_team_id()
        chat = self.ss.create_session(brain=str(home), channel=f'team:{new_id}')
        self.tm.create_team(str(home), 'Đội vận hành', '', chat, team_id=new_id)
        for member in members:
            self.tm.add_member(new_id, self.keys[member], member)
        if lead_agent:
            self.tm.set_leader(new_id, self.keys[lead_agent])
        self.team_id = new_id
        self.ctx = f'team:{new_id}'

    def agent_info(self, root, key):
        member = self.slug_of.get(key)
        if member is not None:
            return {
                'slug': member,
                'name': member.capitalize(),
                'system': '',
                'role': self.roles.get(member, ''),
            }
        return None

    @property
    def team(self):
        return self.tm.get(self.team_id)

    def k(self, agent_slug):
        return self.keys[agent_slug]

    def _settled(self, work):
        """Run coroutine function `work` on the runner's loop, then wait until all background
        jobs it started are done. Returns what `work` returned."""

        async def wrapper():
            self.runner._bind_loop()
            result = await work()
            await self.runner.wait_background()
            return result

        return asyncio.run(wrapper())

    def send(self, text, mentions=()):
        """Post an owner message the way the route does (submit, then run_message) and wait for
        all the work it causes. Returns the submission."""
        self._sent_count += 1
        message_id = f'c{self._sent_count}-{time.time()}'
        tagged = [self.keys[member] for member in mentions]

        async def post():
            submission = await asyncio.to_thread(
                self.runner.submit, self.team_id, text, mentions=tagged, client_msg_id=message_id
            )
            if submission['replies'] or submission.get('judge'):
                await self.runner.run_message(submission)
            return submission

        return self._settled(post)

    def do(self, fn, *args, **kw):
        """Call a synchronous runner operation on a worker thread, as the route would, and wait
        for the background work it kicked off. Returns the operation's result."""

        async def call():
            result = await asyncio.to_thread(fn, *args, **kw)
            # Let tasks the call scheduled actually start before waiting on them.
            await asyncio.sleep(0)
            return result

        return self._settled(call)

    def drain(self):
        asyncio.run(self.runner.wait_background())

    def decisions(self, agent_slug=None, kind=None):
        key = self.keys[agent_slug] if agent_slug else None
        rows = self.js.decisions(key, self.ctx, 500)
        return [row for row in rows if kind is None or row['kind'] == kind]

    def judge_calls(self):
        return [row for row in self.ledger.rows() if row['purpose'] == 'judge_batch']

    def messages(self):
        return self.ss.team_messages_after(self.team['session_id'], 0, 200)
