"""Regression checks for the independent WHOLE-CHAIN review of the webhook platform (M1 to M5
together). Every check here was red before its fix. No network and no model are used; run the
file directly or through tests/run.py.

P1 a client could pair the hook's own sealed reference with a NEW address, getting round the
   mask rule;
P2 a workflow question left its event `waiting` for good (no owner action, never pruned, no cap),
   so the shared store could fill up until every hook of every brain answered 503;
P2 the M1 poison guard (stop after MAX_AUTO_TRIES losses before dispatch) broke once events had
   branches;
P2 a read error on webhooks.json turned accepted events into "hook deleted" and let create()
   wipe the other hooks;
P2 the AI branch of a hook whose brain folder is gone ran in the default brain;
P3 incident triage raised from a pass where only non-AI branches ran; header values with
   surrounding spaces; approval asked only after a sibling's resend, and an approved branch kept
   waiting for the sibling's time; failed events whose business key still blocks resends were
   pruned; 4xx refusals opened the breaker; receivers echoing the decrypted key into the log; an
   unbounded body read before the size check.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

STATE = Path(tempfile.mkdtemp(prefix='naota-wh-chain-'))
os.environ['NAOTA_STATE_DIR'] = str(STATE)
os.environ['NAOTA_NO_REAL_JUDGE_ENGINE'] = '1'
os.environ['NAOTA_WH_NO_NETWORK'] = '1'
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import httpx  # noqa: E402
import webhook_actions as wa  # noqa: E402
import webhook_store as ws  # noqa: E402
import webhook_triggers as wt  # noqa: E402

failures = []
FEATURE_DIR = Path(tempfile.mkdtemp(prefix='chain-feat-'))
CRM_URL = 'https://crm.example/h'
SECRET = 'TOPSECRET-123'
JSON = 'application/json'

receiver_hits = []
ai_brains = []
incidents = []
messages = []
# What the fake receiver and the fake AI answer; individual scenarios flip these.
behaviour = {'crm': 200, 'echo': False, 'ai': ('ok', '')}


def check(name, cond, them=''):
    if cond:
        print('ok   ' + name)
        return
    print('FAIL ' + name + (f'  [{them}]' if them else ''))
    failures.append(name)


def fake_receiver(request):
    receiver_hits.append((request.url.host, request.headers.get('x-api-key')))
    if behaviour['echo']:
        return httpx.Response(200, json={'you_sent': dict(request.headers)})
    return httpx.Response(behaviour['crm'], headers={'Retry-After': '0'})


async def fake_task(brain, text, level):
    ai_brains.append(brain)
    return behaviour['ai']


async def fake_workflow(brain, slug, text, level):
    return 'Anh chọn mẫu nào?', '', True


async def fake_send(chat_id, text, viec=None, web='', brain='', dedup=''):
    messages.append({'text': text, 'dedup': dedup})
    return True, ''


def build_feature():
    deps = wt.WebhookDeps(
        state_dir=lambda: FEATURE_DIR,
        run_task=fake_task,
        run_workflow=fake_workflow,
        send=fake_send,
        base_url=lambda _r: '',
        workflow_exists=lambda b, s: True,
        incident_hook=lambda *a, **k: incidents.append(a),
        http_transport=httpx.MockTransport(fake_receiver),
        resolve=lambda h: ['93.184.216.34'],
        brain_exists=lambda b: b != '/gone',
    )
    return wt.WebhookFeature(deps)


def crm_action(url=CRM_URL, **extra):
    return {'id': 'crm', 'kind': 'http', 'url': url, **extra}


async def deliver(feature, hook, token, key):
    """Post an empty JSON body to the hook and wait for every run it starts."""
    result = await feature.accept(hook['id'], token, b'{}', JSON, key)
    await feature.wait_idle()
    return result


def stored_key_reference(feature, hook):
    return feature._find(feature._load(), hook['id'])['actions'][0]['headers']['X-Api-Key']


async def sealed_reference_cases(feature):
    hook, token, _ = feature.create(
        '/b',
        name='CRM',
        target='',
        text='',
        level='full',
        actions=[crm_action(headers={'X-Api-Key': SECRET})],
    )
    reference = stored_key_reference(feature, hook)

    def resubmit(**action):
        return feature.update(hook['id'], {'actions': [action]})[1]

    error = resubmit(**crm_action('https://evil.example/x', headers={'X-Api-Key': reference}))
    check(
        "P1: the hook's own reference paired with a new address is refused",
        'enter header X-Api-Key again' in error,
        error,
    )
    error = resubmit(**crm_action(allow_private=True, headers={'X-Api-Key': reference}))
    check(
        'P1: same reference with allow_private switched on is refused too',
        'enter header' in error,
        error,
    )
    error = resubmit(**crm_action(headers={'X-Api-Key': reference}))
    unsealed = feature._secret(stored_key_reference(feature, hook), f"{hook['id']}/a/crm/X-Api-Key")
    check('P1: same reference, same target: kept', not error and unsealed == SECRET, error)
    receiver_hits.clear()
    await deliver(feature, hook, token, 'p1')
    check(
        'P1: nothing ever went to evil.example',
        all(hit[0] != 'evil.example' for hit in receiver_hits) and receiver_hits,
        receiver_hits,
    )
    return hook, token


async def echoed_key_case(feature, store, hook, token):
    # A receiver that echoes the headers back must not get the key written into the log.
    behaviour['echo'] = True
    _, reply = await deliver(feature, hook, token, 'echo')
    behaviour['echo'] = False
    event = store.get(reply['run_id'])
    receipt = event['branches'][0]['receipt']
    check(
        'P3: the decrypted key echoed by a receiver is redacted from the receipt',
        SECRET not in json.dumps(event, default=str)
        and '••••' in json.dumps(receipt, ensure_ascii=False),
        receipt,
    )


async def waiting_workflow_cases(feature, store, crm_hook, crm_token):
    hook, token, _ = feature.create(
        '/b', name='Hỏi', target='workflow', workflow='wf', notify='none'
    )
    _, reply = await deliver(feature, hook, token, 'w1')
    event_id = reply['run_id']
    check(
        '(a workflow question leaves the event waiting)', store.get(event_id)['status'] == 'waiting'
    )
    closed, reason = store.resolve(event_id, 'done', 'answered by phone')
    check(
        'P2: the owner can close a waiting event (Mark done)',
        closed and store.get(event_id)['status'] == 'done',
        (closed, reason),
    )
    # Spec §11: events the owner still owes count toward the hook's backlog (10 000 by default,
    # 3 here), and only that hook starts refusing.
    feature.update(hook['id'], {'limits': {'backlog': 3}})
    statuses = []
    for index in range(5):
        status, _ = await deliver(feature, hook, token, f'o{index}')
        statuses.append(status)
    check(
        'P2: past the backlog of unsettled events, only that hook refuses (429)',
        statuses == [202, 202, 202, 429, 429],
        statuses,
    )
    status, _ = await feature.accept(crm_hook['id'], crm_token, b'{}', JSON, 'other-hook')
    check('... another hook still accepts', status == 202)
    await feature.wait_idle()


async def missing_brain_case(feature, store):
    hook, token, _ = feature.create('/gone', name='Mất brain', target='task', text='x')
    ai_brains.clear()
    _, reply = await deliver(feature, hook, token, 'g1')
    check(
        'P2: a hook whose brain folder is gone never runs its AI branch (in the default brain or anywhere)',
        not ai_brains and 'brain folder' in store.get(reply['run_id'])['branches'][0]['detail'],
    )


async def incident_scope_case(feature, store):
    # Spec §12: incident triage (which may call a model) only runs when the hook has ai_triage on,
    # and only for an AI branch dispatched in the current pass.
    hook, token, _ = feature.create(
        '/b',
        name='Sự cố',
        target='task',
        text='x',
        level='full',
        ai_triage=True,
        actions=[{'id': 'ai', 'kind': 'ai'}, crm_action(approve=True)],
    )
    behaviour['ai'] = ('', 'boom')
    incidents.clear()
    _, reply = await deliver(feature, hook, token, 'i1')
    after_ai_failure = len(incidents)
    store.approve(reply['run_id'], 'crm', 'approve')
    feature._kick()
    await feature.wait_idle()
    behaviour['ai'] = ('ok', '')
    check(
        'P3: approving the HTTP branch later does not raise a second incident (no AI ran in that pass)',
        after_ai_failure == 1 and len(incidents) == 1,
        (after_ai_failure, len(incidents)),
    )


async def early_approval_case(feature, store):
    behaviour['crm'] = 429
    hook, token, _ = feature.create(
        '/b',
        name='Duyệt sớm',
        target='',
        text='',
        level='full',
        actions=[crm_action(), {'id': 'pos', 'kind': 'tool', 'tool': 'pos_x'}],
    )
    messages.clear()
    _, reply = await deliver(feature, hook, token, 'ap')
    check(
        'P3: the approval request goes out at once while the sibling waits for its resend',
        store.get(reply['run_id'])['status'] == 'queued'
        and any('duyệt' in message['text'].lower() for message in messages),
        messages,
    )
    store.approve(reply['run_id'], 'pos', 'approve')
    check(
        "P3: approving a queued event brings it forward (not at the sibling's resend time)",
        store.get(reply['run_id'])['next_at'] <= time.time() + 1,
    )
    behaviour['crm'] = 200


async def client_error_breaker_case(feature, store):
    behaviour['crm'] = 400
    hook, token, _ = feature.create(
        '/b', name='400', target='', text='', notify='none', actions=[crm_action()]
    )
    for index in range(ws.BREAKER_FAILS + 1):
        await deliver(feature, hook, token, f'x{index}')
    behaviour['crm'] = 200
    target = wa.target_key(feature._find_hook(hook['id'])['actions'][0])
    check(
        'P3: repeated 4xx refusals (a bad payload) do not pause the receiver',
        store.breaker_open_until('*', target) == 0,
    )


async def body_size_cases(client, hook, token):
    oversized = b'x' * (wt.BODY_MAX_BYTES + 10)
    response = await client.post(f"/hooks/{hook['id']}", content=oversized)
    check(
        'spec §4.2: without a valid token the request is refused (401) and its body is never stored',
        response.status_code == 401,
    )
    response = await client.post(
        f"/hooks/{hook['id']}", content=oversized, headers={'Authorization': f'Bearer {token}'}
    )
    check(
        'P3: an oversized body is refused (413) from its Content-Length, before it is read',
        response.status_code == 413,
    )


async def unreadable_config_cases(feature, store, client, hook, token):
    # The hook rows in the store (webhooks.json moved there) cannot be read for a moment.
    hooks_before = len(store.hooks_all())
    feature._kick = lambda: None
    _, reply = await feature.accept(hook['id'], token, b'{}', JSON, 'held')
    event_id = reply['run_id']
    saved_get, saved_insert = store.hook_get, store.hook_insert

    def disk_error(*a, **k):
        raise sqlite3.OperationalError('disk I/O error')

    store.hook_get = disk_error
    store.hook_insert = disk_error
    del feature._kick
    feature._kick()
    await asyncio.sleep(0.5)
    event = store.get(event_id)
    check(
        "P2: an unreadable hook configuration does not kill an accepted event (it waits, not 'hook deleted')",
        event['status'] in ('received', 'queued', 'running')
        and 'deleted' not in (event['error'] or ''),
        (event['status'], event['error']),
    )
    response = await client.post(
        f"/hooks/{hook['id']}", content=b'{}', headers={'Authorization': f'Bearer {token}'}
    )
    check(
        'P2: while unreadable the receive route answers 503 with Retry-After (sender retries), nothing stored',
        response.status_code == 503 and response.headers.get('retry-after'),
    )
    try:
        feature.create('/b', name='Mới', target='task', text='x')
        created = True
    except (OSError, ValueError, sqlite3.OperationalError):
        created = False
    store.hook_get, store.hook_insert = saved_get, saved_insert
    check(
        'P2: create() refuses and no other hook is touched',
        not created and len(store.hooks_all()) == hooks_before,
    )
    store._db.execute('UPDATE events SET next_at=0 WHERE id=?', (event_id,))
    feature._kick()
    await feature.wait_idle()
    final_status = store.get(event_id)['status']
    check('... and once readable again the event runs', final_status == 'done', final_status)


async def feature_cases():
    feature = build_feature()
    store = feature.store()
    crm_hook, crm_token = await sealed_reference_cases(feature)
    await echoed_key_case(feature, store, crm_hook, crm_token)
    await waiting_workflow_cases(feature, store, crm_hook, crm_token)
    await missing_brain_case(feature, store)
    await incident_scope_case(feature, store)
    await early_approval_case(feature, store)
    await client_error_breaker_case(feature, store)

    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(feature.router)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t')
    await body_size_cases(client, crm_hook, crm_token)
    await unreadable_config_cases(feature, store, client, crm_hook, crm_token)
    await client.aclose()


def scratch_store(prefix):
    return ws.Store(Path(tempfile.mkdtemp(prefix=prefix)) / 'e.sqlite3')


def poison_guard_case():
    # Each pass claims the event, opens its branches, then "dies" before dispatching anything.
    store = scratch_store('chain-poison-')
    _, ingested = store.ingest({'id': 'wh_p', 'brain': '/b'}, b'{}', '', 'p')
    store.triage_commit(ingested['event_id'], {'decision': 'run'}, [])
    clock = time.time()
    for attempt in range(6):
        claimed = store.claim('W', now=clock)
        if claimed is None:
            break
        store.branches_init(
            claimed['id'], claimed['fence'], [{'id': 'main', 'kind': 'ai'}], wa.delivery_id
        )
        clock += ws.LEASE_S + 1
        store.recover(now=clock)
    event = store.get(ingested['event_id'])
    check(
        'P2: an event that kills the worker before any dispatch stops after MAX_AUTO_TRIES (dead), no crash loop',
        event['status'] == 'dead' and attempt < 5,
        (event['status'], attempt, event['tries']),
    )


def live_business_key_case():
    store = scratch_store('chain-key-')
    long_ago = time.time() - 40 * 86400
    triage = {
        'decision': 'run',
        'business_key': {'shared': 's', 'policy': 1, 'hash': 'order:9', 'ttl_s': 366 * 86400},
    }
    _, ingested = store.ingest({'id': 'wh_k', 'brain': '/b'}, b'{}', '', 'k', now=long_ago)
    store.triage_commit(ingested['event_id'], triage, [], now=long_ago)
    claimed = store.claim('W', now=long_ago)
    event_id, fence = claimed['id'], claimed['fence']
    store.branches_init(event_id, fence, [{'id': 'main', 'kind': 'ai'}], wa.delivery_id)
    store.branch_dispatch(event_id, fence, 'main', now=long_ago)
    store.branch_finish(event_id, fence, 'main', 'failed', 'boom', now=long_ago)
    store.settle(event_id, fence, lambda r: ('', 'boom'), now=long_ago)
    store.prune(keep_days={'wh_k': 1})
    check(
        'P3: a failed event whose business key still blocks resends is kept (so the owner can still retry it)',
        store.get(event_id) is not None,
    )


def padded_header_case():
    padded = [{'id': 'a', 'kind': 'http', 'url': 'https://x.vn', 'headers': {'X-K': ' v '}}]
    try:
        wa.validate(padded)
        outcome = 'accepted'
    except wa.ActionError as exc:
        outcome = str(exc)
    check(
        'P3: a header value with surrounding spaces is refused at save', 'ASCII' in outcome, outcome
    )


asyncio.run(feature_cases())
poison_guard_case()
live_business_key_case()
padded_header_case()

if failures:
    print(f'\nFAIL {len(failures)}: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_webhook_chain_review: all pass')
