"""Resonance A4: the REAL transports of the submit tool and the owner API (A4 design sections 6.1
and 10; cases G20, G22).

    python tests/run.py resonance_a4_transport -v

No model and no real network. Three ways the turn identity reaches `naota_submit_deliverable`:
1. API engines: the plugin runs in process (the real `plugins_host` route) with the turn context
   bound in process;
2. Codex: the real HTTP hub (`mcp_hub.handle_http`) keyed by `X-Naota-Turn`, run in an empty
   context the way a child process would be;
3. Claude Code: the REAL in-process plugin MCP server (`ClaudeSDK._plugins_server`).
After that the owner approves through main.app's `POST /goals/{id}/commands` (the exact draft is
published, a stale card gets 409) and previews the draft through
`GET /goals/{id}/drafts/{submission_id}`.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextvars
import hashlib
import json
import os
import tempfile
from pathlib import Path

_STATE = tempfile.mkdtemp(prefix='naota-resonance-a4x-')
os.environ['NAOTA_STATE_DIR'] = _STATE

import main  # noqa: E402
import mcp_hub  # noqa: E402
import plugins_host  # noqa: E402
import resonance as R  # noqa: E402
import resonance_store as RS  # noqa: E402
import turn_context  # noqa: E402
import _resonance_agent as RA  # noqa: E402
import claude_sdk_engine  # noqa: E402
from mcp.types import CallToolRequest, CallToolRequestParams  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

failed = []


def check(label, passed, info=None):
    tail = f'  ({str(info)[:300]})' if not passed and info is not None else ''
    print(f"{'ok  ' if passed else 'FAIL'} {label}{tail}")
    if not passed:
        failed.append(label)


class Evidence:
    """In-memory evidence store; ids are ev_1, ev_2, ..."""

    def __init__(self):
        self.items = {}

    def put(self, goal, label, text, meta):
        evidence_id = f'ev_{len(self.items) + 1}'
        digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
        self.items[evidence_id] = {'text': text, 'content_hash': digest}
        return evidence_id

    def valid(self, evidence_id):
        return self.items.get(evidence_id)


main._RESONANCE_EVIDENCE = Evidence()
BRAIN = main._brain_key(str(Path(tempfile.mkdtemp(prefix='brain-a4x-')).resolve()))
OWNER = RS.Principal('owner', 'owner', BRAIN)
store = main._resonance_store()
DELIV = 'Docs/hd.md'
GOOD = '# Hướng dẫn nhận hàng\n\n## Lỗi hay gặp\n\n- Thiếu phiếu\n'
USER = 'Em lo giúp anh bản hướng dẫn nhận hàng, sửa tới khi anh thấy dùng được. Lưu ở Docs/hd.md.'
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
SLUG = 'viet-bai'
writer = RA.enable(store, BRAIN, SLUG)
_, ROUTE = plugins_host.plugin_tools('full', BRAIN, scope_vault=False)
GOAL = ROUTE['naota_goal']['call']
SUBMIT = ROUTE['naota_submit_deliverable']['call']
check(
    'G22 the naota-goal plugin ships both naota_goal and naota_submit_deliverable',
    'naota_goal' in ROUTE and 'naota_submit_deliverable' in ROUTE,
)


def create_args():
    return {'op': 'create', **PROPOSAL}


def submit_args(handoff=None, content=GOOD):
    args = {'path': DELIV, 'content': content}
    if handoff is not None:
        args['handoff'] = handoff
    return args


def handoff_of(text):
    """Pull the `handoff=bd_...` token out of a naota_goal reply."""
    prefix = 'handoff='
    for word in str(text).split():
        if word.startswith(prefix):
            return word[len(prefix) :].rstrip('.,')
    return ''


def submission_statuses(goal):
    return [row['status'] for row in store.submissions(OWNER, goal.id)]


def turn(session_id):
    return RA.turn(writer, session_id, 1, USER, BRAIN, slug=SLUG, store=store)


def goal_from(session_id):
    return store.find_by_key(OWNER, R.message_ref(session_id, 1))


# ---- 1. API engine: in process ---------------------------------------------------------------

with turn('eA'):
    api_goal_reply = asyncio.run(GOAL(create_args()))
    api_handoff = handoff_of(api_goal_reply)
    api_submit_reply = asyncio.run(SUBMIT(submit_args(api_handoff)))
api_goal = goal_from('eA')
check(
    '1 API engine: naota_goal says the scope is NOT approved yet and returns a handoff id',
    'CHƯA được cho phép' in api_goal_reply and api_handoff.startswith('bd_'),
    api_goal_reply[-400:],
)
check(
    '1 API engine: the submission is held as a draft, the target file is not written',
    'NHÁP' in api_submit_reply
    and not (Path(BRAIN) / DELIV).exists()
    and submission_statuses(api_goal) == ['awaiting_scope'],
    api_submit_reply,
)
outside_reply = asyncio.run(SUBMIT(submit_args()))
check(
    'G20 called outside a turn: ERROR no_turn, no submission stored',
    outside_reply.startswith('ERROR no_turn') and len(store.submissions(OWNER, api_goal.id)) == 1,
    outside_reply,
)


# ---- 2. Codex: HTTP hub with the X-Naota-Turn key --------------------------------------------


class _Req:
    def __init__(self, headers, body):
        self.headers = {name.lower(): value for name, value in headers.items()}
        self._body = body

    async def json(self):
        return self._body


async def _hub(turn_key, tool_name, args, request_id=1):
    headers = {'Authorization': 'Bearer T'}
    if turn_key is not None:
        headers[turn_context.HEADER] = turn_key
    body = {
        'jsonrpc': '2.0',
        'id': request_id,
        'method': 'tools/call',
        'params': {'name': tool_name, 'arguments': args},
    }
    response = await asyncio.create_task(
        mcp_hub.handle_http(_Req(headers, body)), context=contextvars.Context()
    )
    return json.loads(response.body)['result']['content'][0]['text']


async def _fake_discover(*args, **kwargs):
    routes = {name: ROUTE[name] for name in ('naota_goal', 'naota_submit_deliverable')}
    return [], routes


mcp_hub.hub_token = lambda: 'T'
mcp_hub.discover_all = _fake_discover

with turn('cA'):
    codex_key = turn_context.issue_key()
    codex_goal_reply = asyncio.run(_hub(codex_key, 'naota_goal', create_args()))
    codex_submit_reply = asyncio.run(
        _hub(codex_key, 'naota_submit_deliverable', submit_args(handoff_of(codex_goal_reply)))
    )
codex_goal = goal_from('cA')
check(
    "2 Codex through the hub with a turn key: the submission lands on the turn's goal as a draft",
    'NHÁP' in codex_submit_reply and submission_statuses(codex_goal) == ['awaiting_scope'],
    codex_submit_reply,
)
keyless_reply = asyncio.run(_hub(None, 'naota_submit_deliverable', submit_args()))
expired_reply = asyncio.run(
    _hub(codex_key, 'naota_submit_deliverable', submit_args(content=GOOD + 'x'))
)
check(
    'G22 no turn key (the Grok/Antigravity path) or the key of a finished turn: ERROR, nothing stored',
    keyless_reply.startswith('ERROR')
    and expired_reply.startswith('ERROR')
    and len(store.submissions(OWNER, codex_goal.id)) == 1,
    (keyless_reply, expired_reply),
)


# ---- 3. Claude Code: in-process plugin server ------------------------------------------------


async def _sdk(tool_name, args):
    engine = claude_sdk_engine.ClaudeSDK(cwd=BRAIN)
    engine.naota_vault = BRAIN
    server = engine._plugins_server()['instance']
    request = CallToolRequest(
        method='tools/call', params=CallToolRequestParams(name=tool_name, arguments=args)
    )
    result = await server.request_handlers[CallToolRequest](request)
    return result.root.content[0].text


with turn('kA'):
    sdk_goal_reply = asyncio.run(_sdk('naota_goal', create_args()))
    sdk_submit_reply = asyncio.run(
        _sdk('naota_submit_deliverable', submit_args(handoff_of(sdk_goal_reply)))
    )
sdk_goal = goal_from('kA')
check(
    "3 Claude Code through the real plugin server: the submission lands on the turn's goal",
    'NHÁP' in sdk_submit_reply and submission_statuses(sdk_goal) == ['awaiting_scope'],
    sdk_submit_reply,
)

# ---- 4. owner API: preview, approve, stale card ----------------------------------------------

client = TestClient(main.app, base_url='http://127.0.0.1:8080')
params = {'brain': BRAIN}


def command(payload):
    return client.post(f'/goals/{api_goal.id}/commands', params=params, json=payload)


scope = client.get(f'/goals/{api_goal.id}', params=params).json()['goal']['scope']
draft = scope['draft']
check(
    '4 card: awaiting approval, with a request and a draft (id, sha, size, no content)',
    scope['state'] == 'pending'
    and scope['request']['id']
    and draft['submission_id']
    and 'content' not in draft,
    scope,
)
preview = client.get(f"/goals/{api_goal.id}/drafts/{draft['submission_id']}", params=params)
check(
    '4 draft preview: exactly the content the host received',
    preview.status_code == 200 and preview.json()['content'] == GOOD,
)
foreign_submission = store.submissions(OWNER, codex_goal.id)[0]['id']
foreign_preview = client.get(f'/goals/{api_goal.id}/drafts/{foreign_submission}', params=params)
check(
    "4 previewing another goal's submission through this goal id: 404",
    foreign_preview.status_code == 404,
)


def approval(sha256):
    return {
        'command': 'approve_scope',
        'request_id': scope['request']['id'],
        'path': DELIV,
        'submission_id': draft['submission_id'],
        'sha256': sha256,
    }


stale = command(approval('sai'))
check(
    '4 stale card (draft sha differs): 409, no root created',
    stale.status_code == 409 and store.scope_state(OWNER, api_goal.id)['root'] is None,
    stale.text,
)
approved = command(approval(draft['sha256']))
check(
    '4 Approve on the right card: the exact draft is published and the card shows granted',
    approved.status_code == 200
    and approved.json().get('publish') == 'succeeded'
    and (Path(BRAIN) / DELIV).read_text(encoding='utf-8') == GOOD
    and approved.json()['goal']['scope']['state'] == 'granted',
    approved.text[:300],
)
revoked = command(
    {'command': 'revoke_grant', 'expected_revision': approved.json()['goal']['revision']}
)
check(
    '4 Revoke: the root is revoked and the goal paused',
    revoked.status_code == 200
    and revoked.json()['goal']['scope']['state'] == 'revoked'
    and revoked.json()['goal']['paused'],
    revoked.text[:300],
)
resumed = command({'command': 'resume'})
check(
    '4 Resume while revoked: a NEW root is granted and the pause is lifted',
    resumed.status_code == 200
    and resumed.json()['goal']['scope']['state'] == 'granted'
    and not resumed.json()['goal']['paused']
    and store.scope_state(OWNER, api_goal.id)['root']['source_ref'].get('regrant_of'),
    resumed.text[:300],
)

if failed:
    print(f'\n{len(failed)} FAIL: {failed}')
raise SystemExit(1 if failed else 0)
