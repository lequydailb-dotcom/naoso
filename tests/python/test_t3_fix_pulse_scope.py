"""T3 review, part P, P2-1: the pulse never scans or speaks in a context outside an agent's scope.

    python tests/run.py t3_fix_pulse_scope -v

The bug: `_code_pass` kept rows whose `agent_key` was in the agent list but never asked
`deps.contexts(key)`, so an agent that had left `team:T1` was still handed scan turns there.
Fixed behaviour: an out-of-scope row has its schedule cleared (one `out_of_scope` event), its
layer-3 wake reason stays unserved, and the row is scheduled again when the agent is back in
scope. The main.py half (post, propose and queue only for an active team the agent still belongs
to) is covered by test_t3_fix_pulse_main. Real store, hand-driven clock, FAKE engine.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-fix-scope-')
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
SANDBOX = Path(tempfile.mkdtemp(prefix='naota-fix-scope-w-'))

import agent_pulse as pulse  # noqa: E402
import agent_pulse_host as pulse_host  # noqa: E402
from agent_ledger import WakeReasons  # noqa: E402
from resonance_store import GoalStore, Principal  # noqa: E402

missed = []
ONE_DAY = 86400.0
T0 = 2e9
TEAM = 'team:T1'


def check(label, passed, shown=''):
    tail = '' if passed or not shown else f'  {str(shown)[:400]}'
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        missed.append(label)


class ManualClock:
    """Stands in for time.time(); the test moves `now` by hand."""

    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


goals = GoalStore(SANDBOX / 'resonance.sqlite3')
me = Principal('owner', 'owner', str(SANDBOX))
key = goals.agent_set_enabled(me, 'a0', True)['agent_key']
pulse.set_state(goals, key, '*', 'on', at=T0)
clock = ManualClock(T0)
# What the agent may see right now; edited below to take it out of the team and back in.
scope = [f'dm:{key}']
scans = []  # context of every scan turn the fake engine ran
served = []  # context of every layer-3 reason handed to the handler


def engine_for(_agent, _context, _purpose):
    async def turn(job):
        await job['engine_started']()
        scans.append(job['context_ref'])
        return {'text': '{"action": "none"}'}

    return 'fake', 'fake-model', turn


def stale_job(_agent, context, _interval):
    item = dict(source_ref=f'task:{context}', version='1', kind='stale_job', summary='x')
    return [item]


deps = pulse_host.PulseHostDeps(
    store=lambda: goals,
    agents=lambda: [dict(agent_key=key, brain_id=str(SANDBOX))],
    contexts=lambda _agent: list(scope),
    try_busy=lambda _agent, _token: True,
    release_busy=lambda _agent, _token: None,
    opportunities=stale_job,
    persona=lambda _agent: '',
    engine_for=engine_for,
    clock=clock,
    spawn=asyncio.ensure_future,
)
host = pulse_host.PulseHost(deps, budget=lambda _agent, _purpose, at=None: (True, ''))


def on_reaction_review(_host, reason):
    served.append(reason['context_ref'])


pulse_host.register_reason_handler('reaction_review', on_reaction_review)


def row():
    return pulse.row(goals, key, TEAM)


def scope_events():
    return pulse.events(goals, key, TEAM, kinds=('out_of_scope',))


async def _beat():
    await host.tick()
    await host.wait_idle()


def beat(after=None):
    """Optionally move the clock, then run one pulse and wait for its spawned work."""
    if after is not None:
        clock.advance(after)
    asyncio.run(_beat())


# Set-up: a row that is already due and a waiting reason, both on a team the agent has left.
pulse.ensure_row(goals, key, TEAM, at=T0)
make_due = 'UPDATE agent_pulse SET next_due_at=? WHERE agent_key=? AND context_ref=?'
with goals._Tx(goals) as tx:
    tx.execute(make_due, (T0 + 5, key, TEAM))
WakeReasons(goals).add_source(key, TEAM, 'reaction_review', 'src:1', now=T0)

beat(after=ONE_DAY)
check('agent đã rời team:T1: không có lượt quét nào trên team:T1', TEAM not in scans, scans)
check('dòng ngoài phạm vi bị gỡ lịch (next_due_at NULL)', row()['next_due_at'] is None, row())
check('ghi sự kiện out_of_scope', scope_events(), pulse.events(goals, key, TEAM))
check('lý do lớp 3 của ngữ cảnh ngoài phạm vi không được phục vụ', served == [], served)

beat(after=60)
quiet = row()['next_due_at'] is None and len(scope_events()) == 1
check('nhịp sau: vẫn không lịch, không sự kiện lặp lại', quiet)

# The agent rejoins the team: the row gets a schedule again and the reason is served.
scope.append(TEAM)
beat(after=60)
check('trở lại phạm vi: dòng có lịch lại', row()['next_due_at'] is not None, row())
check('trở lại phạm vi: lý do lớp 3 được phục vụ', served == [TEAM], served)

# A scope lookup that throws (say, a busy store) skips the turn but leaves the schedule alone.
kept_due = row()['next_due_at']


def broken_scope(_agent):
    raise RuntimeError('store busy')


deps.contexts = broken_scope
clock.now = float(kept_due) + 1
beat()
check(
    'lỗi đọc phạm vi: không quét, không gỡ lịch (fail closed, không mất lịch)',
    row()['next_due_at'] == kept_due and TEAM not in scans,
    (row(), scans),
)

if not missed:
    print('\nOK')
else:
    print(f'\n{len(missed)} FAIL')
    raise SystemExit(1)
