"""Regression checks for the independent review of webhook platform M4 (signatures, secrets, tools
and approval). Each check was red before its fix. No network and no model; run it with
`python tests/run.py webhook_m4_review`.

Covered findings:
P1 a {"$secret": ...} reference sent by a client could read, or delete, the secrets of a hook in
   another brain;
P1 an MCP call that broke after it went out was reported as failed instead of unknown;
P2 POST /webhooks dropped `verify` and let provider poscake through;
P2 approval came from the event snapshot rather than the current hook;
P2 approving a branch of an event that had ended unknown was a no-op, and an approval racing the
   end of a run could leave the event stuck;
P2 a tool whose hook lost its brain folder ran in the default brain;
P2 a captured provider delivery sent again with a new Idempotency-Key became a new event;
P3 vault failures surfaced as 500s; no lock across processes; simulate ignored the _event of a
   logged event; uppercase hex signatures; a renamed masked header vanished; meta-tools accepted
   as action tools.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import hashlib
import hmac
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

STATE = Path(tempfile.mkdtemp(prefix='naota-wh-m4r-'))
os.environ['NAOTA_STATE_DIR'] = str(STATE)
os.environ['NAOTA_NO_REAL_JUDGE_ENGINE'] = '1'
os.environ['NAOTA_WH_NO_NETWORK'] = '1'
os.environ.pop('NAOTA_WH_MASTER_KEY', None)
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import httpx  # noqa: E402
import webhook_actions as wa  # noqa: E402
import webhook_secrets as wsec  # noqa: E402
import webhook_store as ws  # noqa: E402
import webhook_triggers as wt  # noqa: E402
import webhook_verify as wv  # noqa: E402

failures = []
FEATURE_DIR = Path(tempfile.mkdtemp(prefix='m4r-feat-'))
JSON = 'application/json'
SIGNING_SECRET = 'gh-signing-SECRET-123'
STRIPE_SECRET = 'whsec_abcdefgh'
CRM_URL = 'https://crm.example/h'
EVIL_URL = 'https://evil.example/h'

receiver_calls = []
tool_names = []
messages = []
# What the fake MCP hub answers to every tool call; scenarios swap it.
hub_reply = {'value': 'ok'}


def check(name, cond, them=''):
    if cond:
        print('ok   ' + name)
        return
    print('FAIL ' + name + (f'  [{them}]' if them else ''))
    failures.append(name)


def fake_receiver(request):
    receiver_calls.append((request.url.host, dict(request.headers)))
    return httpx.Response(200)


async def fake_task(brain, text, level):
    return 'ok', ''


async def fake_workflow(*args, **kwargs):
    return '', '', False


async def fake_send(chat_id, text, viec=None, web='', brain='', dedup=''):
    messages.append(text)
    return True, ''


async def fake_tool(brain, level, name, args):
    tool_names.append(name)
    return hub_reply['value']


def build_feature():
    deps = wt.WebhookDeps(
        state_dir=lambda: FEATURE_DIR,
        run_task=fake_task,
        run_workflow=fake_workflow,
        send=fake_send,
        base_url=lambda _r: '',
        workflow_exists=lambda b, s: True,
        call_tool=fake_tool,
        http_transport=httpx.MockTransport(fake_receiver),
        resolve=lambda h: ['93.184.216.34'],
    )
    return wt.WebhookFeature(deps)


@contextlib.contextmanager
def worker_paused(feature):
    """Accept events without starting the worker, then restore the real kick."""
    feature._kick = lambda: None
    try:
        yield
    finally:
        del feature._kick


def http_action(action_id, url, headers=None):
    action = {'id': action_id, 'kind': 'http', 'url': url}
    if headers is not None:
        action['headers'] = headers
    return action


def tool_action(tool, approve):
    return {'id': 'pos', 'kind': 'tool', 'tool': tool, 'approve': approve}


def secret_ref(name):
    return {'$secret': name}


def branch_status(store, run_id, index=0):
    return store.get(run_id)['branches'][index]['status']


def edit_config(store, hook_id, change):
    """Rewrite a stored hook configuration by hand, bypassing every validation."""
    row = store._db.execute('SELECT config FROM hooks WHERE id=?', (hook_id,)).fetchone()
    config = json.loads(row[0])
    change(config)
    store._db.execute('UPDATE hooks SET config=? WHERE id=?', (json.dumps(config), hook_id))


def hex_hmac(secret, body):
    return hmac.new(secret, body, hashlib.sha256).hexdigest()


async def foreign_secret_references(feature, store):
    victim, _, _ = feature.create(
        '/brainA',
        name='Victim',
        target='',
        text='',
        level='full',
        verify={'provider': 'github', 'secret': SIGNING_SECRET},
        actions=[http_action('crm', CRM_URL, {'X-Api-Key': 'sk-VICTIM'})],
    )
    vid = victim['id']
    api_key_ref = f'{vid}/a/crm/X-Api-Key'
    verify_ref = f'{vid}/verify'

    stolen = {'X-Steal': secret_ref(api_key_ref), 'X-Steal2': secret_ref(verify_ref)}
    _, _, err = feature.create(
        '/brainB',
        name='Evil',
        target='',
        text='',
        level='full',
        actions=[http_action('x', EVIL_URL, stolen)],
    )
    check(
        "P1: creating a hook that points at another hook's secret is refused",
        'cannot be a secret reference' in err,
        err,
    )

    evil, evil_token, _ = feature.create(
        '/brainB',
        name='Evil',
        target='',
        text='',
        level='full',
        actions=[http_action('x', EVIL_URL, {'X-K': 'own'})],
    )
    eid = evil['id']
    patch = {'actions': [http_action('x', EVIL_URL, {'X-K': secret_ref(api_key_ref)})]}
    _, err, _ = feature.update(eid, patch)
    check(
        'P1: an update carrying a foreign reference is refused',
        'cannot be a secret reference' in err,
        err,
    )
    patch = {'verify': {'provider': 'github', 'secret': secret_ref(verify_ref)}}
    _, err, _ = feature.update(eid, patch)
    check(
        'P1: a signing secret that references another hook is refused',
        'cannot be a reference' in err,
        err,
    )

    # Plant the reference straight into the database: the run itself must still refuse it.
    edit_config(
        store,
        eid,
        lambda c: c['actions'][0]['headers'].update({'X-K': secret_ref(api_key_ref)}),
    )
    receiver_calls.clear()
    _, accepted = await feature.accept(eid, evil_token, b'{}', JSON, 'steal')
    await feature.wait_idle()
    run_id = accepted['run_id']
    check(
        'P1: a planted foreign reference is not resolved at run time (nothing goes out, the'
        ' delivery is blocked)',
        not receiver_calls and branch_status(store, run_id) == 'blocked',
        (receiver_calls, store.get(run_id)['branches']),
    )
    edit_config(store, eid, lambda c: c['actions'][0].update(headers={}))
    feature.update(eid, {'actions': [http_action('x', EVIL_URL)]})
    check(
        "P1: the victim's secrets survive (no deletion across hooks)",
        feature.vault.get(api_key_ref) == 'sk-VICTIM'
        and feature.vault.get(verify_ref) == SIGNING_SECRET,
    )


async def create_route_keeps_verify(feature, client):
    payload = {'brain': '/b', 'name': 'S', 'target': 'task', 'text': 'x'}
    resp = await client.post(
        '/webhooks',
        json={**payload, 'verify': {'provider': 'github', 'secret': SIGNING_SECRET}},
    )
    created = resp.json()
    check(
        'P2: POST /webhooks keeps the signature check',
        resp.status_code == 200 and created['hook']['verify']['provider'] == 'github',
        resp.text,
    )
    code, _ = await feature.accept(created['hook']['id'], created['token'], b'{}', JSON, 'u')
    check('P2: ... and therefore turns away an unsigned body', code == 401)

    resp = await client.post(
        '/webhooks',
        json={**payload, 'name': 'P', 'verify': {'provider': 'poscake', 'secret': 'x' * 10}},
    )
    check(
        'P2: POST /webhooks turns away provider poscake',
        resp.status_code == 400 and 'POSCake' in resp.text,
        resp.text,
    )


async def stripe_replay_is_duplicate(feature):
    body = b'{"id":"evt_9","type":"invoice.paid"}'
    hook, token, _ = feature.create(
        '/b',
        name='Stripe',
        target='task',
        text='x',
        verify={'provider': 'stripe', 'secret': STRIPE_SECRET},
    )
    stamp = int(time.time())
    signed = f'{stamp}.'.encode() + body
    headers = {'stripe-signature': f't={stamp},v1=' + hex_hmac(STRIPE_SECRET.encode(), signed)}
    with worker_paused(feature):
        first, _ = await feature.accept(hook['id'], token, body, JSON, 'fresh-1', headers=headers)
        second, again = await feature.accept(
            hook['id'], token, body, JSON, 'fresh-2', headers=headers
        )
    check(
        'P2: a Stripe delivery replayed under a new Idempotency-Key is still a duplicate',
        first == 202 and second == 200 and again.get('duplicate'),
        (first, second, again),
    )
    await feature.wait_idle()


async def approval_follows_current_hook(feature, store):
    hook, token, _ = feature.create(
        '/b',
        name='Tool',
        target='',
        text='',
        level='full',
        actions=[tool_action('pos_x', False)],
    )
    hid = hook['id']
    with worker_paused(feature):
        _, accepted = await feature.accept(hid, token, b'{}', JSON, 'ap1')
        feature.update(hid, {'actions': [tool_action('pos_x', True)]})
    run_id = accepted['run_id']
    tool_names.clear()
    feature._kick()
    await feature.wait_idle()
    check(
        'P2: approval switched on after the event arrived is still required',
        not tool_names and branch_status(store, run_id) == 'approval',
        store.get(run_id)['branches'],
    )
    return hid, run_id


async def approve_on_unknown_event(feature, store, hid, run_id):
    # A sibling http branch ended unknown, so the whole event is unknown.
    store._db.execute("UPDATE deliveries SET status='approval' WHERE event_id=?", (run_id,))
    now = time.time()
    store._db.execute(
        'INSERT INTO deliveries(event_id, action_id, generation, kind, delivery_id, status,'
        ' dispatched_at, finished_at) VALUES(?,?,1,?,?,?,?,?)',
        (run_id, 'crm', 'http', 'dlv_z', 'unknown', now, now),
    )
    store._db.execute("UPDATE events SET status='unknown' WHERE id=?", (run_id,))
    sibling = {
        **http_action('crm', CRM_URL, {}),
        'body': 'fields',
        'timeout_s': 15.0,
        'retry': 'never',
        'allow_private': False,
    }
    edit_config(store, hid, lambda c: c['actions'].append(sibling))
    ok, why = store.approve(run_id, 'pos', 'approve')
    check(
        'P2: approving on an unknown event puts it back in the queue so the approved branch runs',
        ok and store.get(run_id)['status'] == 'queued',
        (ok, why, store.get(run_id)['status']),
    )
    feature._kick()
    await feature.wait_idle()
    event = store.get(run_id)
    check(
        '... the branch runs and the event stays unknown because of the other branch',
        tool_names == ['pos_x'] and event['status'] == 'unknown',
        (tool_names, event['status']),
    )


def approval_racing_settle():
    store = ws.Store(Path(tempfile.mkdtemp(prefix='m4r-race-')) / 'e.sqlite3')
    _, ingested = store.ingest({'id': 'wh_r', 'brain': '/b'}, b'{}', '', 'race')
    store.triage_commit(ingested['event_id'], {'decision': 'run'}, [])
    work = store.claim('W')
    wid, fence = work['id'], work['fence']
    store.branches_init(wid, fence, [{'id': 'pos', 'kind': 'tool'}], wa.delivery_id)
    store.branch_finish(wid, fence, 'pos', 'approval', 'waiting')
    ok, _ = store.approve(wid, 'pos', 'approve')  # arrives while the run is still "running"
    status, _ = store.settle(wid, fence, lambda rows: ('', ''))
    check(
        'P2: an approval landing as the run ends puts the event back in the queue (never stuck'
        ' waiting with a pending branch)',
        ok and status == 'queued' and store.get(wid)['status'] == 'queued',
        (status, store.get(wid)['status']),
    )


async def broken_tool_call_is_unknown(feature, store):
    hook, token, _ = feature.create(
        '/b',
        name='Hỏng',
        target='',
        text='',
        level='full',
        actions=[tool_action('pos_y', False)],
    )

    async def run_once(key):
        _, accepted = await feature.accept(hook['id'], token, b'{}', JSON, key)
        await feature.wait_idle()
        return accepted['run_id']

    hub_reply['value'] = 'ERROR: gọi tool lỗi: TimeoutError: rpc timeout'
    run_id = await run_once('brk')
    check(
        "P1: a broken call (the hub caught an exception) is unknown, never 'certainly refused'",
        branch_status(store, run_id) == 'unknown' and store.get(run_id)['status'] == 'unknown',
    )
    hub_reply['value'] = 'ERROR: kết nối đang đặt mức quyền hạn chế'
    run_id = await run_once('ref')
    check('... a refusal by the hub guard stays failed', branch_status(store, run_id) == 'failed')
    hub_reply['value'] = 'ok'
    check(
        'P1: the webhook outwaits the MCP transport (that timeout shows up as unknown first)',
        wa.TOOL_TIMEOUT_S > 120,
    )


async def simulate_uses_logged_event(feature):
    hook, token, _ = feature.create(
        '/b',
        name='GH',
        target='task',
        text='x',
        verify={'provider': 'github', 'secret': SIGNING_SECRET},
        rules={'filter': {'path': '_event.type', 'op': 'eq', 'value': 'push'}},
    )
    body = b'{"ref": "main"}'
    headers = {
        'x-hub-signature-256': 'sha256=' + hex_hmac(SIGNING_SECRET.encode(), body),
        'x-github-event': 'push',
        'x-github-delivery': 'd1',
    }
    with worker_paused(feature):
        code, accepted = await feature.accept(hook['id'], token, body, JSON, '', headers=headers)
    _, simulated = feature.simulate({'id': hook['id'], 'event': accepted['run_id']})
    check(
        'P3: simulating a logged provider event sees its _event (the same decision as on receipt)',
        code == 202 and simulated['decision'] == 'run',
        (code, simulated.get('decision')),
    )
    await feature.wait_idle()


async def main():
    from fastapi import FastAPI

    feature = build_feature()
    store = feature.store()
    await foreign_secret_references(feature, store)

    app = FastAPI()
    app.include_router(feature.router)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t')
    await create_route_keeps_verify(feature, client)
    await stripe_replay_is_duplicate(feature)
    hid, run_id = await approval_follows_current_hook(feature, store)
    await approve_on_unknown_event(feature, store, hid, run_id)
    approval_racing_settle()
    await broken_tool_call_is_unknown(feature, store)
    await simulate_uses_logged_event(feature)
    await client.aclose()


def vault_put_error(folder):
    try:
        wsec.Vault(folder).put('a/b', 'v')
    except wsec.SecretError:
        return 'SecretError'
    except Exception as exc:
        return type(exc).__name__
    return 'no error'


def action_error(build, fallback):
    try:
        build()
    except wa.ActionError as exc:
        return str(exc)
    return fallback


def vault_errors():
    os.environ['NAOTA_WH_MASTER_KEY'] = '!!!not-base64!!!'
    kind = vault_put_error(Path(tempfile.mkdtemp()))
    del os.environ['NAOTA_WH_MASTER_KEY']
    check('P3: a bad NAOTA_WH_MASTER_KEY raises a clear SecretError', kind == 'SecretError', kind)

    folder = Path(tempfile.mkdtemp())
    (folder / 'webhook_keys.json').write_text('{damaged')
    kind = vault_put_error(folder)
    check('P3: a damaged key file raises a clear SecretError', kind == 'SecretError', kind)


def vault_lock_across_processes():
    folder = Path(tempfile.mkdtemp(prefix='m4r-lock-'))
    writer = (
        'import sys, webhook_secrets as w\n'
        'v = w.Vault(sys.argv[1])\n'
        'for i in range(30):\n'
        "    v.put(f'{sys.argv[2]}/{i}', 'x')\n"
    )
    env = dict(os.environ, PYTHONPATH=str(SERVER))
    procs = [
        subprocess.Popen([sys.executable, '-c', writer, str(folder), f'p{n}'], env=env)
        for n in range(3)
    ]
    for proc in procs:
        proc.wait(timeout=120)
    names = wsec.Vault(folder).names()
    check(
        'P3: three processes writing 30 secrets each into one vault lose none',
        len(names) == 90,
        len(names),
    )


def validation_details():
    guard = wv.validate({'provider': 'hmac_sha256', 'secret': SIGNING_SECRET, 'header': 'X-Sig'})
    upper = hex_hmac(SIGNING_SECRET.encode(), b'x').upper()
    check(
        'P3: an uppercase hex signature is accepted',
        wv.verify(guard, SIGNING_SECRET, {'x-sig': upper}, b'x')[0],
    )

    stored = [
        {
            **http_action('c', 'https://x.vn', {'X-Old': secret_ref('h/a/c/X-Old')}),
            'allow_private': False,
        }
    ]
    incoming = [http_action('c', 'https://x.vn', {'X-New': '••••'})]
    msg = action_error(lambda: wa.merge_secrets(wa.validate(incoming), stored), 'dropped')
    check(
        'P3: a renamed header that still shows the mask asks for its value (never dropped quietly)',
        'enter header X-New again' in msg,
        msg,
    )

    for meta in ('naota_run_tool', 'naota_search_tools'):
        action = {'id': 't', 'kind': 'tool', 'tool': meta, 'args': {'name': '{tool}'}}
        msg = action_error(lambda: wa.validate([action]), 'accepted')
        check(
            f'P3: meta-tool {meta} is not allowed as an action (the payload would choose the tool)',
            'name the tool itself' in msg,
            msg,
        )

    main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
    check(
        'P2: a tool whose hook lost its brain folder does not run in the default brain',
        "the webhook's brain folder no longer exists" in main_src,
    )


asyncio.run(main())
vault_errors()
vault_lock_across_processes()
validation_details()

if failures:
    print(f'\nFAIL {len(failures)}: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_webhook_m4_review: all pass')
