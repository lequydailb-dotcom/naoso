"""T3 review, part P, P2-1: a context outside the agent's assigned scope is neither scanned nor spoken in.

    python tests/run.py t3_fix_pulse_scope -v

Before the fix `_code_pass` filtered on `agent_key in agents` but not on `deps.contexts(key)`,
so an agent that had left `team:T1` still got scan turns on `team:T1`. Now an out-of-scope row
loses its schedule (an `out_of_scope` event), its layer-3 wake reason is not served, and it is
scheduled again once back in scope. The main.py side (posting, proposing and queueing only while
the team is active and the agent still a member) lives in test_t3_fix_pulse_main. Real store,
fake clock, FAKE engine.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-fix-scope-')
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
WORKDIR = Path(tempfile.mkdtemp(prefix='naota-fix-scope-w-'))

import agent_ledger as AL  # noqa: E402
import agent_pulse as AP  # noqa: E402
import agent_pulse_host as H  # noqa: E402
import resonance_store as RS  # noqa: E402

fails = []
DAY = 86400.0
START = 2_000_000_000.0
TEAM_CONTEXT = 'team:T1'


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        fails.append(name)


class Clock:
    """A settable clock the pulse host reads instead of time.time()."""

    def __init__(self, now):
        self.t = now

    def __call__(self):
        return self.t


store = RS.GoalStore(WORKDIR / 'resonance.sqlite3')
owner = RS.Principal('owner', 'owner', str(WORKDIR))
agent_key = store.agent_set_enabled(owner, 'a0', True)['agent_key']
AP.set_state(store, agent_key, '*', 'on', at=START)
clock = Clock(START)
# The agent's current scope; the test edits this list to move the agent in and out of the team.
assigned = {'ctx': [f'dm:{agent_key}']}
scanned_contexts = []
served_contexts = []


def fake_engine_for(key, context, purpose):
    async def scan_turn(request):
        await request['engine_started']()
        scanned_contexts.append(request['context_ref'])
        return {'text': '{"action": "none"}'}

    return 'fake', 'fake-model', scan_turn


def one_stale_job(key, context, interval):
    return [{'source_ref': f'task:{context}', 'version': '1', 'kind': 'stale_job', 'summary': 'x'}]


deps = H.PulseHostDeps(
    store=lambda: store,
    agents=lambda: [{'agent_key': agent_key, 'brain_id': str(WORKDIR)}],
    contexts=lambda key: list(assigned['ctx']),
    try_busy=lambda key, token: True,
    release_busy=lambda key, token: None,
    opportunities=one_stale_job,
    persona=lambda key: '',
    engine_for=fake_engine_for,
    clock=clock,
    spawn=asyncio.ensure_future,
)
host = H.PulseHost(deps, budget=lambda key, purpose, at=None: (True, ''))
H.register_reason_handler(
    'reaction_review', lambda _host, reason: served_contexts.append(reason['context_ref'])
)


def team_row():
    return AP.row(store, agent_key, TEAM_CONTEXT)


def out_of_scope_events():
    return AP.events(store, agent_key, TEAM_CONTEXT, kinds=('out_of_scope',))


def run_pulse():
    async def tick_and_drain():
        await host.tick()
        await host.wait_idle()

    asyncio.run(tick_and_drain())


# The agent has a due row and a pending reason on a team it is no longer part of.
AP.ensure_row(store, agent_key, TEAM_CONTEXT, at=START)
with store._Tx(store) as tx:
    tx.execute(
        'UPDATE agent_pulse SET next_due_at=? WHERE agent_key=? AND context_ref=?',
        (START + 5, agent_key, TEAM_CONTEXT),
    )
AL.WakeReasons(store).add_source(agent_key, TEAM_CONTEXT, 'reaction_review', 'src:1', now=START)
clock.t = START + DAY

run_pulse()
check(
    'agent đã rời team:T1: không có lượt quét nào trên team:T1',
    TEAM_CONTEXT not in scanned_contexts,
    scanned_contexts,
)
check(
    'dòng ngoài phạm vi bị gỡ lịch (next_due_at NULL)',
    team_row()['next_due_at'] is None,
    team_row(),
)
check(
    'ghi sự kiện out_of_scope',
    out_of_scope_events(),
    AP.events(store, agent_key, TEAM_CONTEXT),
)
check(
    'lý do lớp 3 của ngữ cảnh ngoài phạm vi không được phục vụ',
    served_contexts == [],
    served_contexts,
)
clock.t += 60
run_pulse()
check(
    'nhịp sau: vẫn không lịch, không sự kiện lặp lại',
    team_row()['next_due_at'] is None and len(out_of_scope_events()) == 1,
)

# Back in scope (rejoined the team): scheduled again and the reason is served.
assigned['ctx'] = [f'dm:{agent_key}', TEAM_CONTEXT]
clock.t += 60
run_pulse()
check('trở lại phạm vi: dòng có lịch lại', team_row()['next_due_at'] is not None, team_row())
check(
    'trở lại phạm vi: lý do lớp 3 được phục vụ',
    served_contexts == [TEAM_CONTEXT],
    served_contexts,
)

# Scope cannot be read (a transient error): skip the turn but keep the schedule.
due_at = team_row()['next_due_at']


def scope_unreadable(key):
    raise RuntimeError('store busy')


deps.contexts = scope_unreadable
clock.t = float(due_at) + 1
run_pulse()
check(
    'lỗi đọc phạm vi: không quét, không gỡ lịch (fail closed, không mất lịch)',
    team_row()['next_due_at'] == due_at and TEAM_CONTEXT not in scanned_contexts,
    (team_row(), scanned_contexts),
)

if fails:
    print(f'\n{len(fails)} FAIL')
    raise SystemExit(1)
print('\nOK')
