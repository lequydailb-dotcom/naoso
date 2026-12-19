"""Resonance A1: one agent gate policy shared by the tool, the hub, the scheduler, handoff,
publishing, assignment and the on/off API.

    python tests/run.py resonance_a1_gates -v

Fake engine, real SQLite, the real naota_goal plugin, the real HTTP hub (`mcp_hub.handle_http`)
keyed by `X-Naota-Turn`, and the real API through TestClient. No model is called. The cases follow
the matrix in section 8 of the A1 design:
  1  a plain chat is refused before anything is written
  2  agent A on, B off; each list shows only its own goals
  3  two interleaved turns of two agents never borrow each other's rights
  5  impersonation, calls outside a turn, forged or expired keys
  6  switched off after taking the turn: nothing published, the turn still counts
  7  switched back on: pause and cancel stay; held output is not republished, a fresh turn runs
     under the current version and its publish intent carries that version
  8  deleted through the host then recreated under the same name: no rights carry over
  9  an unassigned goal does not run; assignment is CAS; output from before assignment is not
     published
  10 toggling inside a session opened before the key was issued answers needs_new_session
     (review round 2, P2); an old session never picks up the new key
  12 engines that do not carry a turn key are refused by the tool; per-engine capability table
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextvars
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

_STATE = tempfile.mkdtemp(prefix='naota-resonance-a1g-')
os.environ['NAOTA_STATE_DIR'] = _STATE

import main  # noqa: E402
import mcp_hub  # noqa: E402
import plugins_host  # noqa: E402
import resonance as R  # noqa: E402
import resonance_store as RS  # noqa: E402
import turn_context  # noqa: E402
import _resonance_agent as RA  # noqa: E402

# A4: the project owner grants the scope right after a goal is formed (D1); see
# _resonance_agent.preapprove.
RA.preapprove()
from fastapi.testclient import TestClient  # noqa: E402

failed = []


def check(label, passed, info=None):
    tail = f'  ({info})' if not passed and info is not None else ''
    print(f"{'ok  ' if passed else 'FAIL'} {label}{tail}")
    if not passed:
        failed.append(label)


BRAIN = main._brain_key(str(Path(tempfile.mkdtemp(prefix='brain-a1g-')).resolve()))
OWNER = RS.Principal('owner', 'owner', BRAIN)
store = main._resonance_store()
USER = 'Em lo giúp anh bản hướng dẫn nhận hàng Docs/hd.md, sửa tới khi anh thấy dùng được.'
DELIV = 'Docs/hd.md'
GOOD = '# Hướng dẫn nhận hàng\n\n## Lỗi hay gặp\n\n- Thiếu phiếu\n'
PROPOSAL = {
    'understanding': 'Bản hướng dẫn nhận hàng',
    'relevant_quote': 'Em lo giúp anh bản hướng dẫn nhận hàng',
    'criteria': [
        {
            'description': 'Có mục Lỗi hay gặp',
            'evaluator': 'artifact_contract',
            'params': {'path': DELIV, 'must_contain': ['Lỗi hay gặp']},
        }
    ],
    'horizon': {'kind': 'review', 'at_iso': '2027-01-20T09:00:00+07:00'},
    'stage': 'delivery',
    'mode': 'achieve',
}


def create_args():
    return {'op': 'create', **PROPOSAL}


WRITER = 'viet-bai'
CHECKER = 'kiem-tra'

writer = RA.enable(store, BRAIN, WRITER)
checker = RA.enable(store, BRAIN, CHECKER)
checker = RA.disable(store, BRAIN, CHECKER)
_, ROUTE = plugins_host.plugin_tools('full', BRAIN, scope_vault=False)
CALL = ROUTE['naota_goal']['call']

COUNTED_TABLES = ('goals', 'intents', 'goal_events', 'goal_agents', 'handoff_agents')


def counts():
    """Row counts of the tables a refused call must leave untouched."""
    with sqlite3.connect(str(store.path)) as db:
        return tuple(
            db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] for table in COUNTED_TABLES
        )


def agent_now(slug):
    return store.agent(BRAIN, slug)


def tool(agent, session_id, message_id, args, slug, text=USER):
    with RA.turn(agent, session_id, message_id, text, BRAIN, slug=slug):
        return asyncio.run(CALL(args))


def goal_from(session_id, message_id):
    return store.find_by_key(OWNER, R.message_ref(session_id, message_id))


# ---- 1. plain chat, no turn, another channel: refused before any write -----------------------

before = counts()
plain_token = turn_context.bind(
    turn_context.make('dashboard', chat_id='plain', la_chu=True, session_id='plain', message_id=1)
)
plain_reply = asyncio.run(CALL(create_args()))
turn_context.reset(plain_token)
no_turn_reply = asyncio.run(CALL(create_args()))
check(
    '1 naota_goal from a plain chat: ERROR, store untouched',
    plain_reply.startswith('ERROR') and 'trợ lý' in plain_reply and counts() == before,
)
check(
    '1 naota_goal outside any turn: ERROR, store untouched',
    no_turn_reply.startswith('ERROR') and counts() == before,
)

# ---- 2. A on, B off; each agent lists only its own goals -------------------------------------

writer_reply = tool(writer, 'sA', 1, create_args(), WRITER)
writer_goal = goal_from('sA', 1)
check(
    '2 agent A on: a goal is formed and tagged with A',
    not writer_reply.startswith('ERROR')
    and writer_goal
    and writer_goal.agent_key == writer['agent_key'],
)
check(
    '2 handoff_agents records the version at the moment the handoff opened',
    store.handoff_agent(OWNER, writer_goal.id, 1)
    == {'agent_key': writer['agent_key'], 'agent_config_version': writer['config_version']},
)
before = counts()
checker_reply = tool(checker, 'sB', 1, create_args(), CHECKER)
check(
    '2 agent B off: ERROR names agent_off, nothing written',
    checker_reply.startswith('ERROR') and 'agent_off' in checker_reply and counts() == before,
)
checker = RA.enable(store, BRAIN, CHECKER)
tool(checker, 'sB', 2, create_args(), CHECKER)
checker_goal = goal_from('sB', 2)
writer_list = tool(writer, 'sA', 3, {'op': 'list'}, WRITER)
checker_list = tool(checker, 'sB', 3, {'op': 'list'}, CHECKER)
check(
    "2 A's list holds only A's goal and B's list only B's",
    writer_goal.id in writer_list
    and checker_goal.id not in writer_list
    and checker_goal.id in checker_list
    and writer_goal.id not in checker_list,
)

# ---- 5. impersonation: editing another agent's goal, passing a foreign agent id ---------------

before = counts()
hijack = {
    'op': 'update',
    'goal_id': checker_goal.id,
    'expected_revision': 1,
    'agent_id': checker['agent_key'],
    'agent_key': checker['agent_key'],
    **PROPOSAL,
    'understanding': 'đổi trộm',
}
hijack_reply = tool(writer, 'sA', 4, hijack, WRITER)
check(
    "5 A editing B's goal (even with B's agent_id): ERROR as if missing, nothing leaks",
    hijack_reply.startswith('ERROR')
    and 'đổi trộm' not in hijack_reply
    and checker_goal.understanding not in hijack_reply
    and counts() == before
    and store.get(OWNER, checker_goal.id).revision == 1,
)
current_version = writer['config_version']
older_version = current_version - 1 if current_version > 1 else 99
stale_writer = dict(writer, config_version=older_version)
stale_reply = tool(stale_writer, 'sA', 5, create_args(), WRITER)
check(
    '5 a turn carrying an old version (toggled after binding): ERROR agent_changed, no write',
    stale_reply.startswith('ERROR') and 'agent_changed' in stale_reply and counts() == before,
)
unknown_writer = dict(writer, agent_key='ag_0000000000000000')
unknown_reply = tool(unknown_writer, 'sA', 6, create_args(), WRITER)
check(
    '5 an agent key the registry never issued: ERROR, no write',
    unknown_reply.startswith('ERROR') and counts() == before,
)


# ---- 3 + 5. the real HTTP hub keyed by X-Naota-Turn (the Codex path), interleaved turns ------


class _Req:
    def __init__(self, headers, body):
        self.headers = {name.lower(): value for name, value in headers.items()}
        self._body = body

    async def json(self):
        return self._body


async def _hub(turn_key, args, request_id=1):
    headers = {'Authorization': 'Bearer T'}
    if turn_key is not None:
        headers[turn_context.HEADER] = turn_key
    body = {
        'jsonrpc': '2.0',
        'id': request_id,
        'method': 'tools/call',
        'params': {'name': 'naota_goal', 'arguments': args},
    }
    # A CLI engine's child process inherits nothing of the turn context, only this header,
    # so the call runs in a blank context.
    response = await asyncio.create_task(
        mcp_hub.handle_http(_Req(headers, body)), context=contextvars.Context()
    )
    return json.loads(response.body)['result']['content'][0]['text']


async def _fake_discover(*args, **kwargs):
    return [], {'naota_goal': ROUTE['naota_goal']}


mcp_hub.hub_token = lambda: 'T'
mcp_hub.discover_all = _fake_discover
issued_keys = {}


async def _codex_turn(agent, slug, session_id, message_id):
    with RA.turn(agent, session_id, message_id, USER, BRAIN, slug=slug):
        issued_keys[slug] = turn_context.issue_key()
        await asyncio.sleep(0)
        return await _hub(issued_keys[slug], create_args())


async def _interleaved():
    return await asyncio.gather(
        _codex_turn(writer, WRITER, 'hA', 1), _codex_turn(checker, CHECKER, 'hB', 1)
    )


hub_reply_a, hub_reply_b = asyncio.run(_interleaved())
hub_goal_a = goal_from('hA', 1)
hub_goal_b = goal_from('hB', 1)
check(
    '3 HTTP hub, two agents interleaved: each goal is tagged with its own turn agent',
    hub_goal_a is not None
    and hub_goal_b is not None
    and hub_goal_a.agent_key == writer['agent_key']
    and hub_goal_b.agent_key == checker['agent_key'],
    (hub_reply_a[:80], hub_reply_b[:80]),
)
before = counts()
bad_key_replies = [
    asyncio.run(_hub(None, create_args())),
    asyncio.run(_hub('forged-' + 'x' * 30, create_args())),
    asyncio.run(_hub(issued_keys[WRITER], create_args())),
]
check(
    '5 hub with no key, a forged key, or the key of a finished turn: ERROR, no write',
    all(reply.startswith('ERROR') for reply in bad_key_replies) and counts() == before,
)

# ---- 6 + 7. switched off after taking the turn; switched on again --------------------------


class Eng:
    def __init__(self, text=GOOD, on_query=None):
        self.text = text
        self.on_query = on_query
        self.queries = 0
        self.max_wall_s = None

    def is_available(self):
        return True

    async def query(self, prompt):
        self.queries += 1
        if self.on_query:
            self.on_query()
        yield {'type': 'final', 'content': self.text}


class Ev:
    """In-memory evidence store keyed ev_1, ev_2, ..."""

    def __init__(self):
        self.items = {}

    def put(self, goal, action_id, text, metadata):
        evidence_id = f'ev_{len(self.items) + 1}'
        digest = hashlib.sha256(text.encode()).hexdigest()
        self.items[evidence_id] = {'text': text, 'content_hash': digest}
        return evidence_id

    def valid(self, evidence_id):
        return self.items.get(evidence_id)


EV = Ev()


def deps(engine):
    return R.GoalDeps(
        engine_factory=lambda spec, task: (engine, {'provider': 'fake', 'text_only': True}),
        budget=R.CallBudget(0),
        store=store,
        principal=RS.Principal('agent', 'host', BRAIN),
        brain_root=BRAIN,
        evidence=EV,
        notify=None,
    )


def adv(goal_id, engine, kind='wake'):
    return asyncio.run(R.advance(goal_id, {'kind': kind}, deps(engine)))


def idle_deps():
    return R.GoalDeps(
        engine_factory=lambda spec, task: (None, {}), budget=R.CallBudget(0), store=store
    )


def form(principal, session_id, message_id, extra=None):
    request = {
        'principal': principal,
        'brain_root': BRAIN,
        'session_id': session_id,
        'message_id': message_id,
        'user_text': USER,
        'constraints': [],
        'budget_calls': 4,
        'proposal': PROPOSAL,
        **(extra or {}),
    }
    return asyncio.run(R.form_goal(R.message_ref(session_id, message_id), request, idle_deps()))


def new_goal(agent, slug, session_id, message_id):
    principal = RS.Principal('agent', agent['agent_key'], BRAIN)
    return form(principal, session_id, message_id, RA.ctx(store.agent(BRAIN, slug)))


def actions_of(goal_id, kind):
    return [action for action in store.actions(OWNER, goal_id) if action['kind'] == kind]


def flip_writer_off_and_on():
    RA.disable(store, BRAIN, WRITER)
    RA.enable(store, BRAIN, WRITER)


target = Path(BRAIN) / DELIV
target.unlink(missing_ok=True)
flip_goal = new_goal(writer, WRITER, 's6', 1)
flip_engine = Eng(on_query=flip_writer_off_and_on)
flip_result = adv(flip_goal.id, flip_engine, 'start')
flip_work = actions_of(flip_goal.id, 'work')
check(
    '6 off then on while the model runs: the held turn counts once and publishes nothing',
    flip_engine.queries == 1
    and store.get(OWNER, flip_goal.id).calls_used == 1
    and not target.exists()
    and len(flip_work) == 1
    and flip_work[0]['status'] == 'succeeded',
    flip_result.rationale,
)
check(
    '6 the original work intent records the key and version held at that time',
    flip_work[0]['intent'].get('agent_key') == writer['agent_key']
    and flip_work[0]['intent'].get('agent_config_version') == writer['config_version'],
)
check(
    '6 a re-check under the current rights is scheduled right away',
    any(
        wake['kind'] == 'work' and wake['due_at'] <= time.time() + 1
        for wake in store.wakes(OWNER, flip_goal.id)
    ),
)
# A4 (design 4.2 rule 3, section 9): the turn link pins both the key AND the assistant version.
# Off then on is a new version, so the old turn's submission turns `stale` and is never
# republished under the new version (the host does not re-pin the link onto new rights). This
# replaces A1 decision 4 (republish held output under a new intent): the next wake redoes it
# with a fresh turn.
flip_submissions = store.submissions(OWNER, flip_goal.id, limit=5)
check(
    '7 A4: the submission from before the version change is stale (agent_changed), not candidate',
    len(flip_submissions) == 1
    and flip_submissions[0]['status'] == 'stale'
    and flip_submissions[0]['status_reason'] == 'agent_changed',
    flip_submissions,
)
redo_engine = Eng()
adv(flip_goal.id, redo_engine)
flip_publishes = actions_of(flip_goal.id, 'publish')
writer_now = agent_now(WRITER)
check(
    '7 A4 next wake: the old link output is not published; one fresh turn under today version, then publish',
    redo_engine.queries == 1
    and target.is_file()
    and target.read_text(encoding='utf-8').startswith('# Hướng dẫn nhận hàng'),
)
check(
    '7 the publish intent carries today version and points at the NEW work; the old intent is unchanged',
    len(flip_publishes) == 1
    and flip_publishes[0]['intent'].get('agent_config_version') == writer_now['config_version']
    and flip_publishes[0]['intent'].get('source_action') != flip_work[0]['id']
    and store.get_action(OWNER, flip_work[0]['id'])['intent'].get('agent_config_version')
    == writer['config_version'],
)
check(
    '7 the goal succeeds once published (host evidence)',
    store.get(OWNER, flip_goal.id).status == 'succeeded',
)

# Switched off for good after taking the turn: no publish; on again, publish without the model.
target.unlink(missing_ok=True)
writer = agent_now(WRITER)
off_goal = new_goal(writer, WRITER, 's6', 2)
off_engine = Eng(on_query=lambda: RA.disable(store, BRAIN, WRITER))
adv(off_goal.id, off_engine, 'start')
check(
    '6 switched off for good after taking the turn: no publish, blocked agent_off, turn recorded',
    not target.exists()
    and store.run_state(OWNER, off_goal.id)['block_reason'] == 'agent_off'
    and store.get(OWNER, off_goal.id).calls_used == 1,
)
store.set_paused(OWNER, off_goal.id, True)
cancelled_goal = new_goal(checker, CHECKER, 's6', 3)
store.cancel(OWNER, cancelled_goal.id, 1)
switch_on = TestClient(main.app, base_url='http://127.0.0.1:8080').post(
    '/resonance/agents/toggle', params={'brain': BRAIN}, json={'slug': WRITER, 'enabled': True}
)
resume_engine = Eng()
adv(off_goal.id, resume_engine)
check(
    '7 switching on does not lift a pause: the paused goal stays put, no model call',
    switch_on.status_code == 200
    and store.get(OWNER, off_goal.id).paused
    and resume_engine.queries == 0
    and not target.exists(),
)
store.set_paused(OWNER, off_goal.id, False)
adv(off_goal.id, resume_engine)
check(
    '7 A4 unpaused: output of the old link (version before off) is not published; a fresh turn then publish',
    resume_engine.queries == 1
    and target.is_file()
    and store.get(OWNER, off_goal.id).calls_used == 2,
)
check(
    '7 a cancelled goal stays cancelled',
    store.get(OWNER, cancelled_goal.id).status == 'cancelled',
)

# A handoff inside a turn: switching off mid-turn means the chat copy is not adopted.
writer = agent_now(WRITER)
handoff_goal = new_goal(writer, WRITER, 's7', 1)
with sqlite3.connect(str(store.path)) as db:
    db.execute(
        'INSERT OR REPLACE INTO handoffs(goal_id,revision,message_ref,owner,status,created_at,updated_at) '
        'VALUES(?,?,?,?,?,?,?)',
        (handoff_goal.id, 1, R.message_ref('s7', 1), R.BOOT_ID, 'pending', 1, 1),
    )
    db.execute(
        'INSERT OR REPLACE INTO handoff_agents VALUES(?,?,?,?,?)',
        (handoff_goal.id, 1, writer['agent_key'], writer['config_version'], 1),
    )
flip_writer_off_and_on()
handoff_result = store.finish_handoff(
    OWNER,
    handoff_goal.id,
    1,
    R.message_ref('s7', 1),
    {'path': DELIV, 'sha256': '0' * 64, 'evidence_id': 'ev_x'},
)
check(
    '6 handoff: when the version at open differs from today, the chat copy is not adopted',
    handoff_result == 'agent_changed'
    and not store.evidence_for(OWNER, handoff_goal.id, 1, kind='chat_output'),
)

# ---- 8. deleted through the host, recreated under the same name ------------------------------

client = TestClient(main.app, base_url='http://127.0.0.1:8080')
retired_writer = agent_now(WRITER)
retired_goal = new_goal(retired_writer, WRITER, 's8', 1)
resp = client.post('/agents/delete', data={'slug': WRITER, 'brain': BRAIN})
check(
    '8 deleting the assistant through the host retires its key',
    resp.status_code == 200
    and store.agent_by_key(BRAIN, retired_writer['agent_key'])['status'] == 'retired',
)
check(
    '8 a bad slug is refused and nothing outside agents/ is deleted',
    client.post('/agents/delete', data={'slug': '../x', 'brain': BRAIN}).status_code == 400,
)
retired_engine = Eng()
adv(retired_goal.id, retired_engine, 'start')
check(
    '8 a goal of a retired key is blocked without calling the model',
    retired_engine.queries == 0
    and store.run_state(OWNER, retired_goal.id)['block_reason'] == 'agent_retired',
)
reborn_writer = RA.enable(store, BRAIN, WRITER)
adv(retired_goal.id, retired_engine)
check(
    '8 recreated under the same name: a new key, and the old goal does not run under it',
    reborn_writer['agent_key'] != retired_writer['agent_key']
    and retired_engine.queries == 0
    and store.get(OWNER, retired_goal.id).agent_key == retired_writer['agent_key'],
)

# ---- 9. unassigned goal; CAS assignment; pre-assignment output never published ---------------

target.unlink(missing_ok=True)
naota_principal = RS.Principal('agent', 'naota', BRAIN)
orphan = form(RS.Principal('agent', 'naota', BRAIN), 's9', 1)
leftover_action = store.begin_action(
    naota_principal,
    orphan.id,
    1,
    'work',
    lease_until=time.time() - 5,
    now=time.time() - 600,
)
Path(orphan.output_root).mkdir(parents=True, exist_ok=True)
leftover_file = Path(orphan.output_root) / f"{leftover_action['id']}.md"
leftover_file.write_text(GOOD, encoding='utf-8', newline='\n')
orphan_engine = Eng()
adv(orphan.id, orphan_engine)
check(
    '9 unassigned goal: does not run, no model call, nothing scheduled',
    orphan_engine.queries == 0
    and store.run_state(OWNER, orphan.id)['block_reason'] == 'unassigned'
    and not [wake for wake in store.wakes(OWNER, orphan.id) if wake['kind'] == 'work'],
)


def assign(agent_key, revision):
    return client.post(
        f'/goals/{orphan.id}/assign',
        params={'brain': BRAIN},
        json={'agent_key': agent_key, 'expected_revision': revision},
    )


resp = assign(reborn_writer['agent_key'], 7)
check(
    '9 assigning with a stale revision: 409, nothing assigned',
    resp.status_code == 409 and store.get(OWNER, orphan.id).agent_key == '',
)
resp = assign(retired_writer['agent_key'], 1)
check(
    '9 assigning to a retired key: 400',
    resp.status_code == 400 and store.get(OWNER, orphan.id).agent_key == '',
)
resp = assign(reborn_writer['agent_key'], 1)
check(
    '9 a proper assignment: goal owned by the new key, an event, a wake',
    resp.status_code == 200
    and store.get(OWNER, orphan.id).agent_key == reborn_writer['agent_key']
    and any(event['kind'] == 'agent_assigned' for event in store.events(OWNER, orphan.id))
    and any(wake['kind'] == 'work' for wake in store.wakes(OWNER, orphan.id)),
)
resp = assign(checker['agent_key'], 1)
check(
    '9 a second assignment (moving to another assistant): 409, not in A1 yet',
    resp.status_code == 409 and store.get(OWNER, orphan.id).agent_key == reborn_writer['agent_key'],
)
adv(orphan.id, orphan_engine)
published_sources = [
    action['intent'].get('source_action') for action in actions_of(orphan.id, 'publish')
]
check(
    '9 after assignment: the unfinished pre-assignment output is not published; a new turn runs',
    orphan_engine.queries == 1
    and target.is_file()
    and leftover_action['id'] not in published_sources,
)

# ---- 10. toggling inside a session opened before the key was issued (review round 2, P2) ----

sessions = main.get_store()
agent_file = Path(BRAIN) / 'agents' / 'ban-moi.md'


def toggle(slug, **extra):
    payload = {'slug': slug, 'enabled': True, **extra}
    return client.post('/resonance/agents/toggle', params={'brain': BRAIN}, json=payload)


def agent_session():
    return sessions.create_session(
        brain=BRAIN, engine='test', model='test', channel='agent:ban-moi'
    )


def turn_agent(session_id):
    return main._resonance_turn_agent(session_id, BRAIN, sessions.get_session)


agent_file.write_text('---\nname: ban-moi\n---\nA\n', encoding='utf-8')
first_toggle = toggle('ban-moi')
old_session = agent_session()
# This session already had a turn with the first assistant.
store.session_agent(BRAIN, old_session, 'ban-moi', sessions.get_session(old_session)['created_at'])
client.post('/agents/delete', data={'slug': 'ban-moi', 'brain': BRAIN})
agent_file.write_text('---\nname: ban-moi\n---\nB thay thế\n', encoding='utf-8')
early_session = agent_session()
sessions.append_message(early_session, 'user', 'Chào trợ lý mới')
time.sleep(0.02)
resp = toggle('ban-moi', session_id=early_session)
new_key = resp.json()['agent']['agent_key']
check(
    '10 switched on in a session opened BEFORE the new key: needs_new_session, not ready',
    resp.status_code == 200
    and resp.json().get('session') == 'needs_new_session'
    and new_key != first_toggle.json()['agent']['agent_key'],
)
check(
    '10 the resolver stays conservative: that session has no identity',
    turn_agent(early_session) is None,
)
fresh_session = agent_session()
fresh_toggle = toggle('ban-moi', session_id=fresh_session)
resolved = turn_agent(fresh_session)
check(
    '10 a new session opened through the host: ready, and the turn carries the new key',
    fresh_toggle.json().get('session') == 'ready' and resolved and resolved['key'] == new_key,
)
old_toggle = toggle('ban-moi', session_id=old_session)
check(
    "10 negative case: the old assistant's session never becomes ready with the new key",
    old_toggle.json().get('session') == 'needs_new_session' and turn_agent(old_session) is None,
)
foreign_toggle = toggle('ban-moi', session_id=fresh_session.replace('a', 'b') + 'x')
check(
    '10 a session that is not this assistant: not_this_agent',
    foreign_toggle.json().get('session') == 'not_this_agent',
)
missing_toggle = toggle('khong-co')
check(
    '10 switching on an assistant with no file: 404, no key issued',
    missing_toggle.status_code == 404 and store.agent(BRAIN, 'khong-co') is None,
)
listing = client.get('/resonance/agents', params={'brain': BRAIN}).json()
listed = next((item for item in listing.get('agents', []) if item['slug'] == 'ban-moi'), {})
check(
    '10 the assistant list matches the store: key, enabled, status, engine support',
    listed.get('agent_key') == new_key
    and listed.get('enabled') is True
    and listed.get('status') == 'active'
    and isinstance(listed.get('support'), dict),
)
check(
    '10 the unassigned count is a number (nothing auto-assigned)',
    isinstance(listing.get('unassigned'), int),
)


# Integration review P2: the page READS session state on open, reload and session switch, and
# reading must not write a session link.
def session_state(session_id):
    params = {'brain': BRAIN, 'slug': 'ban-moi', 'session_id': session_id}
    return client.get('/resonance/agents', params=params).json().get('session')


check(
    '10 reload in the session opened before the key: GET still says needs_new_session',
    session_state(early_session) == 'needs_new_session',
)
untouched_session = agent_session()
check(
    '10 GET on a brand new session: ready, and a read writes no session link',
    session_state(untouched_session) == 'ready' and store.session_pin(untouched_session) is None,
)
check(
    "10 GET on the old assistant's session: needs_new_session",
    session_state(old_session) == 'needs_new_session',
)
check(
    '10 GET without a session: no session state at all',
    client.get('/resonance/agents', params={'brain': BRAIN}).json().get('session') is None,
)

# ---- 11. the agent path end to end through the REAL body of run_turn (fake engine) ----------

import ast  # noqa: E402
import localefmt  # noqa: E402
import luot_dang_chay  # noqa: E402
import nghe_sua  # noqa: E402
import steer_inbox  # noqa: E402
import types  # noqa: E402
import uuid  # noqa: E402

writer_now = agent_now(WRITER)
turn_session = sessions.create_session(
    brain=BRAIN, engine='test', model='test', channel='agent:viet-bai'
)
TURN_TEXT = '# Hướng dẫn nhận hàng\n\n## Lỗi hay gặp\n\n- Thiếu phiếu giao\n'
turn_message = sessions.append_message(turn_session, 'user', USER)
observed = {}
target.unlink(missing_ok=True)


async def _noop(*args, **kwargs):
    pass


async def fake_do_turn(conv_sid, message, *args, user_mid=0, **kwargs):
    observed['hint'] = 'naota_goal op=create' in main.build_system_prompt(BRAIN)
    listed_tools = plugins_host.plugin_tools('full', BRAIN, scope_vault=False)[0]
    observed['tool_listed'] = 'naota_goal' in {item['fn'] for item in listed_tools}
    write_call = {
        'type': 'tool_call',
        'name': 'Write',
        'id': 'tu_11',
        'input': {'file_path': str(target), 'content': TURN_TEXT},
    }
    main._resonance_note_write(conv_sid, user_mid, BRAIN, write_call)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(TURN_TEXT, encoding='utf-8', newline='\n')
    write_result = {
        'type': 'tool_result',
        'tool_use_id': 'tu_11',
        'is_error': False,
        'content': 'ok',
    }
    main._resonance_note_write(conv_sid, user_mid, BRAIN, write_result)
    observed['tool'] = await CALL(create_args())
    return 'xong'


def ignore(*args):
    return None


# Globals the extracted run_turn body looks up by name.
run_turn_globals = {
    'asyncio': asyncio,
    'sys': sys,
    'time': time,
    'uuid': uuid,
    'nghe_sua': nghe_sua,
    'localefmt': localefmt,
    'turn_context': turn_context,
    'store': sessions,
    'send_raw': _noop,
    '_persist_turn': _noop,
    '_CHAT_RUNTIME': types.SimpleNamespace(finish_job=ignore),
    'context_runtime': types.SimpleNamespace(
        bind_trace=ignore, reset_trace=ignore, event_fields=lambda *args: {}
    ),
    '_CONTEXT_RUNTIME': types.SimpleNamespace(
        finish=ignore, note_error=ignore, record_runtime_event=ignore
    ),
    'luot_dang_chay': luot_dang_chay,
    'WEB_CHAT_PREFIX': 'web:',
    '_brain_root': main._brain_root,
    '_do_turn': fake_do_turn,
    '_resonance_after_turn': main._resonance_after_turn,
    '_resonance_turn_agent': main._resonance_turn_agent,
    '_session_assistant': main._session_assistant,
    '_record_quality_shadow': ignore,
    'tien_trinh_nen': types.SimpleNamespace(bo_tag=ignore),
    'steer_inbox': steer_inbox,
    '_engine_outcome_reset': ignore,
    '_engine_outcome_exception': ignore,
    '_engine_outcome_turn': ignore,
    '_engine_outcome_pop': lambda *args: {},
}
main_tree = ast.parse((SERVER / 'main.py').read_text(encoding='utf-8'))
run_turn_node = next(
    node
    for node in ast.walk(main_tree)
    if isinstance(node, ast.AsyncFunctionDef) and node.name == 'run_turn'
)
exec(
    compile(ast.Module(body=[run_turn_node], type_ignores=[]), 'main-run_turn', 'exec'),
    run_turn_globals,
)
saved_evidence = main._RESONANCE_EVIDENCE
main._RESONANCE_EVIDENCE = EV
try:
    asyncio.run(
        run_turn_globals['run_turn'](turn_session, USER, BRAIN, 't11', None, user_mid=turn_message)
    )
finally:
    main._RESONANCE_EVIDENCE = saved_evidence
turn_goal = goal_from(turn_session, turn_message)
check(
    '11 agent session: the prompt has the hint line and the tool is listed for the turn',
    observed.get('hint') is True and observed.get('tool_listed') is True,
)
check(
    "11 the tool call inside the turn tags the goal with the session's key",
    turn_goal is not None
    and turn_goal.agent_key == writer_now['agent_key']
    and not str(observed.get('tool', '')).startswith('ERROR'),
    str(observed.get('tool', ''))[:120],
)
# A4 (D1): a goal formed during a chat turn has no scope yet. The owner grants it after the
# turn's opening snapshot, so that same turn gets no new rights and its Write is not adopted
# (foreign bytes at the target, as in A2).
check(
    '11 A4: a Write in the turn that FORMS the goal is not adopted (no scope at turn start)',
    turn_goal is not None
    and [event['kind'] for event in store.events(OWNER, turn_goal.id)].count('artifact_adopted')
    == 0,
)

# ---- 12. engines without a turn key; capability table ---------------------------------------


def supports(engine, feature):
    return R.engine_support(engine)[feature]


check(
    '12 Grok and Antigravity cannot form goals yet',
    not supports('grok-cli', 'goal') and not supports('antigravity-cli', 'goal'),
)
check(
    '12 Claude Code forms goals and hands in chat copies',
    supports('anthropic-cli', 'goal') and supports('anthropic-cli', 'chat_output'),
)
check(
    '12 A4: Codex and API engines form goals and submit via naota_submit_deliverable (no Write receipt)',
    supports('openai-oauth', 'goal')
    and supports('openai-oauth', 'chat_output')
    and supports('openai-oauth', 'submit_tool')
    and not supports('openai-oauth', 'observed_write')
    and supports('openrouter', 'goal')
    and supports('openrouter', 'chat_output')
    and not supports('grok-cli', 'submit_tool')
    and not supports('antigravity-cli', 'submit_tool'),
)
check('12 an unknown engine counts as unsupported', not supports('la-hoat', 'goal'))

if failed:
    print(f'\n{len(failed)} FAIL:', failed)
    sys.exit(1)
print('\nOK')
