"""Resonance A3 through main.py's real API: reactions and lessons (A3 design sections 3.2, 5, 10;
cases G2b, G2e, A1, A2, A8, A9 and R2 via the routes).

    python tests/run.py resonance_a3_api -v

A TestClient on main.app, the real goal store and the real session store (push_to_chat writes
the `report_receipts` row in the same transaction as the notice). Notices go through the real
`drain_outbox` and `main._resonance_notify`; only the final send to the channel is swapped out
so the `quiet` flag can be recorded. No model is called.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import hashlib
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

_STATE = tempfile.mkdtemp(prefix='naota-resonance-a3api-')
os.environ['NAOTA_STATE_DIR'] = _STATE

from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402
import resonance as R  # noqa: E402
import resonance_store as RS  # noqa: E402
import _resonance_agent as RA  # noqa: E402

failed = []


def check(label, passed, info=None):
    tail = f'  ({info})' if not passed and info is not None else ''
    print(f"{'ok  ' if passed else 'FAIL'} {label}{tail}")
    if not passed:
        failed.append(label)


client = TestClient(main.app, base_url='http://127.0.0.1:8080')
BRAIN = str(Path(tempfile.mkdtemp(prefix='brain-a3api-')).resolve())
OTHER = str(Path(tempfile.mkdtemp(prefix='brain-a3api-b-')).resolve())
KEY = main._brain_key(BRAIN)
P = RS.Principal('agent', 'naota', KEY)
OWNER = RS.Principal('owner', 'owner', KEY)
store = main._resonance_store()
sessions = main.get_store()
AGENT_CHANNEL = f'agent:{RA.SLUG}'
SID = sessions.create_session(brain=BRAIN, engine='test', model='test', channel=AGENT_CHANNEL)
USER = 'Viết giúp anh ghi chú Inbox/a3api.md có báo cáo quý.'
DELIVERABLE = 'Inbox/a3api.md'
agent_file = Path(BRAIN) / 'agents' / f'{RA.SLUG}.md'
agent_file.parent.mkdir(parents=True, exist_ok=True)
agent_file.write_text(f'---\nname: {RA.SLUG}\n---\nTrợ lý thử\n', encoding='utf-8', newline='\n')


def api(method, path, brain=BRAIN, **kwargs):
    query = {'brain': brain, **kwargs.pop('params', {})}
    response = getattr(client, method)(path, params=query, **kwargs)
    try:
        return response.status_code, response.json()
    except Exception:  # noqa: BLE001
        return response.status_code, {}


def message_id_of(ref):
    return int(ref.split(':')[2])


status, body = api('post', '/resonance/agents/toggle', json={'slug': RA.SLUG, 'enabled': True})
AGENT = body.get('agent') or {}
check(
    'the assistant is switched on through the API', status == 200 and AGENT.get('enabled') is True
)
AGENT_HASH = hashlib.sha256(agent_file.read_bytes()).hexdigest()

GOAL_PROPOSAL = {
    'understanding': 'Ghi chú có báo cáo quý',
    'relevant_quote': 'Viết giúp anh ghi chú',
    'criteria': [
        {
            'description': 'Có báo cáo quý',
            'evaluator': 'artifact_contract',
            'params': {'path': DELIVERABLE, 'must_contain': ['báo cáo quý']},
        }
    ],
    'horizon': {'kind': 'review', 'at_iso': '2027-01-20T09:00:00+07:00'},
    'stage': 'delivery',
}


def make_goal():
    message_id = sessions.append_message(SID, 'user', USER)
    idle = R.GoalDeps(
        engine_factory=lambda spec, task: (None, {}), budget=R.CallBudget(0), store=store
    )
    request = {
        'principal': P,
        'brain_root': KEY,
        'session_id': SID,
        'message_id': message_id,
        'user_text': USER,
        'constraints': [],
        'budget_calls': 4,
        'proposal': GOAL_PROPOSAL,
        **RA.ctx(store.agent(KEY, RA.SLUG)),
    }
    return asyncio.run(R.form_goal(R.message_ref(SID, message_id), request, idle))


sent = []


async def capture(owner_chat, text, **kwargs):
    sent.append({'text': text, 'quiet': bool(kwargs.get('quiet'))})
    chat_id = owner_chat[len(main.WEB_CHAT_PREFIX) :]
    await main.push_to_chat(chat_id, text, card=kwargs.get('card', ''))
    return True, ''


def deliver(goal, kind, payload=None):
    """Queue one outbox notice and send it through the real drain_outbox and
    main._resonance_notify. Returns the message_ref of the stored chat message."""
    store.notice(
        P,
        goal.id,
        kind,
        payload or {'deliverable': DELIVERABLE},
        idem=f'{kind}:{os.urandom(3).hex()}',
    )
    real_notify_owner = main._notify_owner
    main._notify_owner = capture
    try:
        asyncio.run(R.drain_outbox(store, main._resonance_notify, already=main._resonance_reported))
    finally:
        main._notify_owner = real_notify_owner
    replies = [message for message in sessions.get_messages(SID) if message['role'] == 'assistant']
    return R.message_ref(SID, replies[-1]['id'])


def react(ref, value='down', reason='too_long', nonce=None, brain=BRAIN):
    payload = {
        'message_ref': ref,
        'value': value,
        'reason': reason,
        'nonce': nonce or os.urandom(4).hex(),
    }
    return api('post', '/resonance/reactions', brain=brain, json=payload)


def lessons():
    return api('get', '/resonance/lessons', params={'agent_key': AGENT['agent_key']})


def decide(lesson_id, **decision):
    return api('post', f'/resonance/lessons/{lesson_id}/decision', json=decision)


goal = make_goal()
first_notice = deliver(goal, 'goal.succeeded')
status, body = react(first_notice)
check(
    'a reaction on a notice with a receipt is stored with seq 1',
    status == 200 and body['reaction']['seq'] == 1,
    body,
)
status, body = api('get', '/resonance/reactions', params={'message_ref': first_notice})
check(
    'GET returns the current reaction',
    status == 200
    and (body.get('reaction') or {}).get('value') == 'down'
    and body.get('notice_kind') == 'goal.succeeded',
)


# G2e: messages that are not notices.
def stored_ref(session_id, role, text):
    return R.message_ref(session_id, sessions.append_message(session_id, role, text))


forged_block = R.goal_block(goal.id, goal.revision, report='outbox:1')
not_notices = [
    stored_ref(SID, 'user', 'Câu hỏi thường'),
    stored_ref(SID, 'assistant', 'Trả lời thường của trợ lý'),
    stored_ref(SID, 'assistant', 'Model tự viết khối thẻ ' + forged_block),
]
statuses = [react(ref)[0] for ref in not_notices]
check(
    'G2e user message, ordinary answer, model-written card block (no receipt): all 400',
    statuses == [400, 400, 400],
    statuses,
)

# G2b: the wrong brain.
other_session = sessions.create_session(brain=OTHER, engine='test', model='test', channel='web')
other_ref = stored_ref(other_session, 'assistant', 'Tin của brain khác')
check("G2b another brain's message called with this brain: 404", react(other_ref)[0] == 404)
check(
    "G2b this brain's message called with another brain: 404",
    react(first_notice, brain=OTHER)[0] == 404,
)

# A1 via the routes: second notice, proposal, preview, apply.
second_notice = deliver(goal, 'goal.succeeded')
status, body = react(second_notice)
brief_proposal = body.get('proposal') or {}
check(
    'A1 a second "too long": the route returns a shorten proposal',
    status == 200 and brief_proposal.get('to_value') == 'brief',
)
status, body = lessons()
listed = next(
    (item for item in body.get('lessons', []) if item['id'] == brief_proposal.get('id')), {}
)
preview = listed.get('preview') or {}
check(
    'A1 the lesson list previews old and new wording of the same notice (0 model)',
    status == 200
    and preview.get('kind') == 'detail'
    and preview.get('old') != preview.get('new')
    and preview['new'].startswith(('Đã đạt', 'Done'))
    and body['stats']['too_long'] == 2,
    preview,
)
status, body = decide(
    brief_proposal['id'],
    action='apply',
    expected_status='proposed',
    expected_updated_at=listed['updated_at'],
)
check(
    'A1 Apply through the route: active, and the returned config says brief',
    status == 200
    and body['lesson']['status'] == 'active'
    and body['presentation']['notice_detail'] == 'brief',
)
status, body = decide(brief_proposal['id'], action='apply', expected_status='proposed')
check(
    'applying an already active proposal again: 409 with the current lesson',
    status == 409 and body['lesson']['status'] == 'active',
)
third_notice = deliver(goal, 'goal.succeeded')
check('A1 the next notice is rendered short', sent[-1]['text'].startswith(('Đã đạt', 'Done')))
deliver(goal, 'goal.stalled', {'why': 'stalled'})
check('A1 a mandatory notice stays in full', len(sent[-1]['text']) > 80 and not sent[-1]['quiet'])
status, body = react(third_notice, reason='unclear')
check(
    'R2a via the route: proposes going back to full while brief is in effect',
    status == 200 and (body.get('proposal') or {}).get('to_value') == 'full',
)
full_proposal = body.get('proposal') or {}

# A2 via the route: silence the bell for goal.maintained.
maintained_first = deliver(goal, 'goal.maintained')
maintained_second = deliver(goal, 'goal.maintained')
react(maintained_first, reason='too_often')
status, body = react(maintained_second, reason='too_often')
ping_proposal = body.get('proposal') or {}
status, body = decide(ping_proposal.get('id'), action='apply')
deliver(goal, 'goal.maintained')
maintained_quiet = sent[-1]['quiet']
deliver(goal, 'goal.deadline_passed', {})
check(
    'A2 bell off via the route: goal.maintained is quiet, goal.deadline_passed still rings',
    status == 200 and maintained_quiet is True and sent[-1]['quiet'] is False,
)

# A9 via the route: a deleted message leaves its reaction orphaned.
with sqlite3.connect(str(sessions.db_path)) as db:
    db.execute('PRAGMA foreign_keys=ON')
    db.execute('DELETE FROM messages WHERE id=?', (message_id_of(maintained_second),))
status, body = lessons()
check(
    'A9 message deleted: the reaction is orphaned and the active lesson shows a missing source',
    status == 200
    and body['stats']['orphaned'] >= 1
    and any(
        item['status'] == 'active'
        and item['key'] == 'notice_ping'
        and item['evidence_missing'] >= 1
        for item in body['lessons']
    ),
    body.get('stats'),
)
check('a reaction on a deleted message: 400 (no receipt left)', react(maintained_second)[0] == 400)

# RV2 via the route (A3 code review, P2-2): an old card hits Apply after expiry, with no list
# GET in between.
expired_at = float(full_proposal['expires_at']) + 1
with patch.object(RS.time, 'time', return_value=expired_at):
    status, body = decide(
        full_proposal['id'],
        action='apply',
        expected_status='proposed',
        expected_updated_at=full_proposal['updated_at'],
    )
check(
    'RV2 via the route: an expired proposal gives 409 expired and brief stays',
    status == 409
    and body.get('conflict') == 'expired'
    and (body.get('lesson') or {}).get('status') == 'expired'
    and store.presentation(KEY, AGENT['agent_key']).get('notice_detail') == 'brief',
    (status, body.get('conflict')),
)

# UI1 (seen on the sandbox UI): the page that renders a notice cannot be sure which session is
# open (right after switching assistants on the Collaborators page the "current" session is the
# old one), so it sends only the report key and goal from the card, with an empty session.
receipt = sessions.report_receipt_by_message(SID, message_id_of(third_notice))
by_receipt = {'session_id': '', 'report': receipt['report_key'], 'goal_id': receipt['goal_id']}
status, body = api('get', '/resonance/reactions', params=by_receipt)
check(
    'UI1 GET by report key and goal with an empty session finds the right message',
    status == 200 and (body.get('reaction') or {}).get('reason') == 'unclear',
    (status, body),
)
status, body = api(
    'post',
    '/resonance/reactions',
    json={**by_receipt, 'value': 'down', 'reason': 'too_long', 'nonce': os.urandom(4).hex()},
)
latest = api('get', '/resonance/reactions', params={'message_ref': third_notice})[1]
check(
    'UI1 POST by that trio with an empty session lands on the same message',
    status == 200
    and body['reaction']['reason'] == 'too_long'
    and latest['reaction']['reason'] == 'too_long',
    (status, body),
)
another_session = sessions.create_session(
    brain=BRAIN, engine='test', model='test', channel=AGENT_CHANNEL
)
statuses = [
    api('get', '/resonance/reactions', params={**by_receipt, 'session_id': another_session})[0],
    api('get', '/resonance/reactions', brain=OTHER, params=by_receipt)[0],
    api('get', '/resonance/reactions', params={**by_receipt, 'report': 'outbox:999999'})[0],
]
check(
    'UI1 still strict: wrong explicit session 400, other brain 404, report with no receipt 400',
    statuses == [400, 404, 400],
    statuses,
)

# UI2: the Lessons section shows translatable labels for the method and the goal understanding,
# never the raw code `work.checklist.v1`.
real_agent_lessons = type(store).agent_lessons
method_lesson = {
    'id': 'ls_ui2',
    'lane': 'method',
    'status': 'trial_pending',
    'goal_id': goal.id,
    'to_value': 'work.checklist.v1',
    'key': '',
    'updated_at': 0,
}


def lessons_plus_method(self, *args, **kwargs):
    data = real_agent_lessons(self, *args, **kwargs)
    data['lessons'].append(dict(method_lesson))
    return data


with patch.object(type(store), 'agent_lessons', lessons_plus_method):
    status, body = lessons()
shown = next((item for item in body.get('lessons', []) if item['id'] == 'ls_ui2'), {})
check(
    'UI2 a method lesson has a translated to_label and the goal understanding as goal_label',
    status == 200
    and shown.get('to_label') == R._t(*R._method_label('work.checklist.v1'))
    and 'work.checklist' not in shown.get('to_label', 'work.checklist')
    and shown.get('goal_label') == goal.understanding,
    shown,
)

# A8 via the route: learning never writes rights.
status, body = api('get', '/resonance/agents')
agent_row = next((item for item in body.get('agents', []) if item['slug'] == RA.SLUG), {})
check(
    'A8 assistant file, switch and version are all unchanged after every learning step',
    hashlib.sha256(agent_file.read_bytes()).hexdigest() == AGENT_HASH
    and agent_row.get('enabled') is True
    and agent_row.get('config_version') == AGENT.get('config_version'),
)
check(
    'reactions build no engine and start no work action',
    not [action for action in store.actions(P, goal.id) if action['kind'] == 'work'],
)

if failed:
    print(f'\n{len(failed)} FAIL:', failed)
    sys.exit(1)
print('\nOK')
