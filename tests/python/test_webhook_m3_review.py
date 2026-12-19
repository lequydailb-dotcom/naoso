"""Regression checks for the independent review of webhook platform M3 (actions and branches). Each
check was red before its fix. The network is httpx.MockTransport and the runners are fakes; run it
with `python tests/run.py webhook_m3_review`.

Covered findings:
P1 a stored header key travelled with its action to a NEW address (on a waiting event, or when a
   masked view was saved back);
P2 plain-function plugin handlers that hung drained the shared thread pool and froze the server;
P2 editing the actions cancelled the AI branch of a waiting event and reported the event done;
P2 Apps Script gave up after 15 s (the docs say 30), and a deployment asking for sign-in was
   unknown rather than failed;
P2 an unknown branch blocked the resend of a busy sibling, and Mark done then failed the event;
P2 a 302/303 after a POST (Post/Redirect/Get) was treated as certainly refused;
P3 late outcomes kept; a run that was given up on is stopped; [SILENT] text is not sent; an owner
   retry gets fresh tries; Retry-After as an HTTP date; "allow_private": "false"; non-ASCII header
   values; header case; test events flagged; capped reads; branches refused before dispatch give
   back the business key.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

STATE = Path(tempfile.mkdtemp(prefix='naota-wh-m3r-'))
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
JSON = 'application/json'
MASK = '••••'
OLD_URL = 'https://old.example/h'
ATTACKER_URL = 'https://attacker.example/h'
C_URL = 'https://c.example/h'
SCRIPT_URL = 'https://script.google.com/macros/s/AKfycbx_TEST_DEPLOYMENT_123/exec'
RUN_OK = ('Đã ghi.', '')
SLOW = 'SLOW'
ACTION_CTX = {
    'event_id': 'ev_1',
    'hook_id': 'wh_1',
    'action_id': 'a',
    'received_at': 1.0,
    'delivery_id': 'dlv_x',
    'fields': {},
    'payload': {},
    'body': b'{}',
    'content_type': JSON,
    'brain': '/b',
}


def public_dns(host):
    return ['93.184.216.34']


def check(name, cond, them=''):
    if cond:
        print('ok   ' + name)
        return
    print('FAIL ' + name + (f'  [{them}]' if them else ''))
    failures.append(name)


def admit(store):
    for row in store.triage_candidates(1000, now=time.time() + 10**6):
        store.triage_commit(row['id'], {'decision': 'run'}, [])


def action_error(build, fallback):
    try:
        build()
    except wa.ActionError as exc:
        return str(exc)
    return fallback


def http_action(action_id, url, headers=None, **extra):
    action = {'id': action_id, 'kind': 'http', 'url': url, **extra}
    if headers is not None:
        action['headers'] = headers
    return action


def statuses(event):
    return {b['action_id']: b['status'] for b in event['branches']}


def validation_fixes():
    script = wa.validate([{'id': 's', 'kind': 'apps_script', 'url': SCRIPT_URL}])[0]
    check('P2: Apps Script waits 30 s by default', script['timeout_s'] == 30.0)

    private = 'http://10.0.0.1/x'
    msg = action_error(
        lambda: wa.validate([http_action('a', private, allow_private='false')]), 'accepted'
    )
    check('P3: allow_private has to be the boolean true', 'https' in msg, msg)
    allowed = wa.validate([http_action('a', private, allow_private=True)])[0]
    check('P3: allow_private true keeps working', allowed['allow_private'] is True)

    for bad in ('clé-é', 'a\tb', 'x\x00'):
        action = http_action('a', 'https://x.vn', {'X-K': bad})
        msg = action_error(lambda: wa.validate([action]), 'accepted')
        check(
            f'P3: header value {bad!r} is refused on save (it could never be sent)',
            'ASCII' in msg,
            msg,
        )

    owner_headers = {'content-type': 'application/vnd.x+json', 'user-agent': 'Mine'}
    headers = wa._headers({'headers': owner_headers}, ACTION_CTX, JSON)
    lowered = [k.lower() for k in headers]
    check(
        "P3: the owner's Content-Type and User-Agent are not repeated in a different case",
        lowered.count('content-type') == 1
        and lowered.count('user-agent') == 1
        and headers['content-type'] == 'application/vnd.x+json',
    )

    stored = [{**http_action('crm', OLD_URL, {'X-K': {'$secret': 's'}}), 'allow_private': False}]
    moved = [http_action('crm', ATTACKER_URL, {'X-K': MASK})]
    msg = action_error(lambda: wa.merge_secrets(wa.validate(moved), stored), 'kept')
    check(
        'P1: saving the masked view under a NEW address does not bring the stored key along',
        'enter header X-K again' in msg,
        msg,
    )
    kept = wa.merge_secrets(wa.validate([http_action('crm', OLD_URL, {'X-K': MASK})]), stored)
    check(
        'P1: at the same address the stored key is kept',
        kept[0]['headers']['X-K'] == {'$secret': 's'},
    )


def run_http(answer):
    action = wa.validate([http_action('a', 'https://crm.example/h')])[0]
    transport = httpx.MockTransport(answer)
    return asyncio.run(wa.run_http(action, ACTION_CTX, transport, public_dns))


def run_apps_script(location):
    urls = []

    def answer(request):
        urls.append(str(request.url))
        return httpx.Response(302, headers={'Location': location})

    action = wa.validate([{'id': 's', 'kind': 'apps_script', 'url': SCRIPT_URL}])[0]
    ctx = dict(ACTION_CTX, action_id='s')
    outcome = asyncio.run(wa.run_apps_script(action, ctx, httpx.MockTransport(answer), public_dns))
    return outcome, urls


def redirect(code):
    return lambda request: httpx.Response(code, headers={'Location': 'https://x/'})


def classification():
    for code in (301, 302, 303):
        check(
            f'P2: a {code} after a POST is unknown rather than refused',
            run_http(redirect(code)).status == 'unknown',
        )
    check(
        'P2: a 308 is unknown as well (after any redirect the POST may have been done; spec §7)',
        run_http(redirect(308)).status == 'unknown',
    )

    when = time.strftime('%a, %d %b %Y %H:%M:%S GMT', time.gmtime(time.time() + 120))
    outcome = run_http(lambda r: httpx.Response(429, headers={'Retry-After': when}))
    check(
        'P3: Retry-After given as an HTTP date',
        outcome.status == 'retry' and 100 <= outcome.retry_after <= 121,
        outcome.retry_after,
    )
    huge = 'x' * (2 * 1024 * 1024)
    outcome = run_http(lambda r: httpx.Response(200, text=huge))
    check(
        'P3: a huge answer is read no further than the cap',
        outcome.status == 'completed' and len(outcome.receipt['body']) <= wa.RESPONSE_KEEP + 1,
    )

    sign_in = 'https://accounts.google.com/ServiceLogin?continue=https://script.google.com/x'
    outcome, urls = run_apps_script(sign_in)
    check(
        'P2: Apps Script that redirects to Google sign-in is blocked, not followed (the script'
        ' never ran; the deployment must be fixed)',
        outcome.status == 'blocked' and 'Anyone' in outcome.detail and len(urls) == 1,
        (outcome, urls),
    )


async def hung_plugins():
    release = threading.Event()
    saved_timeout = wa.PLUGIN_TIMEOUT_S
    wa.PLUGIN_TIMEOUT_S = 0.2

    def hang(data, ctx):
        release.wait(10)
        return {'status': 'completed'}

    found = {'handler': hang, 'ctx': None, 'min_mode': 'readonly'}
    action = {'id': 'p', 'kind': 'plugin', 'plugin': 'x', 'handler': 'h'}
    results = []
    for _ in range(wa.PLUGIN_THREADS + 2):
        results.append((await wa.run_plugin(action, ACTION_CTX, found, 'full')).status)
    start = time.perf_counter()
    value = await asyncio.wait_for(asyncio.to_thread(lambda: 42), 2)
    took = time.perf_counter() - start
    release.set()
    wa.PLUGIN_TIMEOUT_S = saved_timeout
    await asyncio.sleep(0.3)
    return results, value, took


def plugin_pool():
    results, value, took = asyncio.run(hung_plugins())
    per_slug = wa.PLUGIN_PER_SLUG
    check(
        'P2: a hung plugin takes at most PLUGIN_PER_SLUG threads of its own pool; its further calls'
        ' are not sent (retry later), so other plugins still get a turn',
        results[:per_slug] == ['unknown'] * per_slug
        and results[per_slug:] == ['retry'] * (len(results) - per_slug),
        results,
    )
    check(
        'P2: the shared thread pool (store calls, ingest) still answers right away',
        value == 42 and took < 0.5,
        took,
    )


def claim_event(store, event_id):
    work = store.claim('W')
    while work and work['id'] != event_id:
        store.finish(work['id'], work['fence'], 'done')
        work = store.claim('W')
    return work


def store_rules():
    pending = [{'status': 'unknown', 'next_at': 0}, {'status': 'retry', 'next_at': 5}]
    check(
        'P2: summarize lets a due resend happen before settling on unknown',
        ws.Store.summarize(pending) == ('queued', 5),
    )
    settled = [{'status': 'unknown', 'next_at': 0}, {'status': 'completed', 'next_at': 0}]
    check(
        'P2: unknown once nothing remains to run',
        ws.Store.summarize(settled)[0] == 'unknown',
    )

    store = ws.Store(Path(tempfile.mkdtemp(prefix='m3r-')) / 'e.sqlite3')
    store.ingest({'id': 'wh_x', 'brain': '/b'}, b'{}', '', 'k1')
    admit(store)
    work = store.claim('W')
    wid, fence = work['id'], work['fence']
    branches = [{'id': 'crm', 'kind': 'http'}, {'id': 'sheet', 'kind': 'apps_script'}]
    store.branches_init(wid, fence, branches, wa.delivery_id)
    store.branch_dispatch(wid, fence, 'crm')
    store.branch_finish(wid, fence, 'crm', 'unknown', 'HTTP 500')
    store.branch_dispatch(wid, fence, 'sheet')
    store.branch_finish(wid, fence, 'sheet', 'retry', 'HTTP 503', next_at=time.time() + 999)
    store.finish(wid, fence, 'unknown', '', 'x')  # what an older build would have left behind
    ok, _ = store.resolve(wid, 'done', 'checked')
    event = store.get(wid)
    check(
        'P2: Mark done while a sibling still has to be resent puts the event back in the queue'
        ' instead of failing it',
        ok
        and event['status'] == 'queued'
        and statuses(event) == {'crm': 'completed', 'sheet': 'retry'},
        event['status'],
    )
    store.branch_late(wid, 'crm', 'completed', 'HTTP 200', {'id': 'CRM-991'}, '')
    crm = [b for b in store.get(wid)['branches'] if b['action_id'] == 'crm'][0]
    check('P3: a late outcome is stored beside its branch', 'CRM-991' in crm['detail'])

    _, second = store.ingest({'id': 'wh_y', 'brain': '/b'}, b'{}', '', 'k2')
    admit(store)
    work = claim_event(store, second['event_id'])
    wid, fence = work['id'], work['fence']
    store.branches_init(wid, fence, [{'id': 'crm', 'kind': 'http'}], wa.delivery_id)
    for _ in range(3):
        store._db.execute("UPDATE deliveries SET status='retry' WHERE event_id=?", (wid,))
        store.branch_dispatch(wid, fence, 'crm')
    store.branch_finish(wid, fence, 'crm', 'failed', 'HTTP 503 x3')
    store.finish(wid, fence, 'failed', '', 'x')
    store.retry(wid)
    check(
        "P3: the owner's retry gives the branch fresh tries",
        store.get(wid)['branches'][0]['tries'] == 0,
    )


def business_key_release():
    # A branch refused before dispatch (permission) must not keep the business key once the event
    # is dead.
    store = ws.Store(Path(tempfile.mkdtemp(prefix='m3r-k-')) / 'e.sqlite3')
    triage = {
        'decision': 'run',
        'business_key': {'shared': 's', 'policy': 1, 'hash': 'order:1', 'ttl_s': 3600},
    }
    _, first = store.ingest({'id': 'wh_k', 'brain': '/b'}, b'{}', '', 'h:kk')
    store.triage_commit(first['event_id'], triage, [])
    work = store.claim('W')
    wid, fence = work['id'], work['fence']
    store.branches_init(wid, fence, [{'id': 'crm', 'kind': 'http'}], wa.delivery_id)
    store.branch_finish(wid, fence, 'crm', 'failed', 'needs level full')
    store.finish(wid, fence, 'failed', '', 'needs level full')
    store.retry(wid)
    work = store.claim('W')
    store.finish(work['id'], work['fence'], 'dead', '', 'hook switched off')
    _, other = store.ingest({'id': 'wh_k2', 'brain': '/b'}, b'{}', '', 'h:kk2')
    check(
        'P3: refused before dispatch and then dead: the business key is released',
        store.triage_commit(other['event_id'], triage, []) == 'queued',
    )


FEATURE_DIR = Path(tempfile.mkdtemp(prefix='m3r-feat-'))
ai_levels = []
messages = []
receiver_calls = []
run_reply = {'value': RUN_OK}
# Per host, the status codes the fake receiver answers in turn (the last one repeats).
host_codes = {}


async def fake_task(brain, text, level):
    ai_levels.append(level)
    if run_reply['value'] != SLOW:
        return run_reply['value']
    try:
        await asyncio.sleep(3)
    except asyncio.CancelledError:
        ai_levels.append('CANCELLED')
        raise
    return 'late', ''


async def fake_workflow(*args, **kwargs):
    return '', '', False


async def fake_send(chat_id, text, viec=None, web='', brain='', dedup=''):
    messages.append(text)
    return True, ''


def fake_receiver(request):
    body = json.loads(request.content or b'{}') if request.method == 'POST' else {}
    test_flag = body.get('_naota', {}).get('test')
    receiver_calls.append((request.url.host, request.headers.get('x-k'), test_flag))
    codes = host_codes.get(request.url.host, [200])
    code = codes.pop(0) if len(codes) > 1 else codes[0]
    return httpx.Response(code, headers={'Retry-After': '0'})


def build_feature():
    deps = wt.WebhookDeps(
        state_dir=lambda: FEATURE_DIR,
        run_task=fake_task,
        run_workflow=fake_workflow,
        send=fake_send,
        base_url=lambda _r: '',
        workflow_exists=lambda b, s: True,
        http_transport=httpx.MockTransport(fake_receiver),
        resolve=public_dns,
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


async def drain(feature, rounds=12):
    """Keep running the worker, pulling every pending retry forward, until nothing is queued."""
    for _ in range(rounds):
        await feature.wait_idle()
        db = feature.store()._db
        if not db.execute("SELECT 1 FROM events WHERE status='queued'").fetchone():
            return
        db.execute("UPDATE deliveries SET next_at=0 WHERE status='retry'")
        db.execute("UPDATE events SET next_at=0 WHERE status='queued'")
        feature._kick()


async def accept_then_edit(feature, hook, token, key, patch):
    """Take an event while the worker is paused, edit the hook, then let the worker run."""
    with worker_paused(feature):
        _, accepted = await feature.accept(hook['id'], token, b'{}', JSON, key)
        _, err, _ = feature.update(hook['id'], patch)
    return accepted['run_id'], err


async def key_follows_address(feature, store):
    hook, token, _ = feature.create(
        '/b1',
        name='CRM',
        target='',
        text='',
        level='full',
        actions=[http_action('crm', OLD_URL, {'X-K': 'OLD-KEY'})],
    )
    moved = {'actions': [http_action('crm', 'https://new.example/h', {'X-K': 'NEW-KEY'})]}
    run_id, err = await accept_then_edit(feature, hook, token, 'p1', moved)
    receiver_calls.clear()
    feature._kick()
    await feature.wait_idle()
    event = store.get(run_id)
    check(
        'P1: the waiting event is NOT sent (neither the old address with the new key, nor at all):'
        ' it is cancelled',
        not err and not receiver_calls and event['branches'][0]['status'] == 'cancelled',
        (err, receiver_calls, event['branches']),
    )
    _, err, _ = feature.update(
        hook['id'], {'actions': [http_action('crm', ATTACKER_URL, {'X-K': MASK})]}
    )
    check(
        'P1: the masked view saved back under another address is refused',
        'enter header X-K again' in err,
        err,
    )
    await feature.accept(hook['id'], token, b'{}', JSON, 'p1b')
    await feature.wait_idle()
    check(
        'P1: new events reach only the new address, with only the new key',
        receiver_calls == [('new.example', 'NEW-KEY', None)],
        receiver_calls,
    )
    return hook


async def ai_branch_identity(feature, store):
    hook, token, _ = feature.create('/b1', name='AI', target='task', text='Ghi', level='full')
    added = {'actions': [{'id': 'ai', 'kind': 'ai'}, http_action('crm', C_URL)]}
    run_id, _ = await accept_then_edit(feature, hook, token, 'a1', added)
    ai_levels.clear()
    feature._kick()
    await feature.wait_idle()
    event = store.get(run_id)
    check(
        'P2: an event that came in before the actions were added still runs its AI task',
        ai_levels == ['full']
        and event['status'] == 'done'
        and event['branches'][0]['status'] == 'completed',
        (ai_levels, event['branches']),
    )

    run_id, _ = await accept_then_edit(feature, hook, token, 'a2', {'actions': []})
    ai_levels.clear()
    feature._kick()
    await feature.wait_idle()
    event = store.get(run_id)
    check(
        'P2: with the actions removed (a plain task again) the AI still runs and the HTTP action'
        ' is cancelled',
        ai_levels == ['full'] and statuses(event) == {'ai': 'completed', 'crm': 'cancelled'},
        event['branches'],
    )


async def unknown_sibling_keeps_resend(feature, store):
    host_codes.update({'u.example': [500], 'b.example': [429, 200]})
    hook, token, _ = feature.create(
        '/b1',
        name='Hai',
        target='',
        text='',
        level='full',
        actions=[
            http_action('crm', 'https://u.example/h'),
            http_action('sheet', 'https://b.example/h'),
        ],
    )
    receiver_calls.clear()
    _, accepted = await feature.accept(hook['id'], token, b'{}', JSON, 'u1')
    await drain(feature)
    event = store.get(accepted['run_id'])
    busy_hits = sum(1 for call in receiver_calls if call[0] == 'b.example')
    check(
        'P2: the busy sibling is resent although another branch is unknown, and the event then'
        ' ends unknown',
        busy_hits == 2
        and event['status'] == 'unknown'
        and statuses(event) == {'crm': 'unknown', 'sheet': 'completed'},
        (receiver_calls, event['branches']),
    )


async def silent_result_not_sent(feature):
    run_reply['value'] = ('[SILENT] không có gì', '')
    hook, token, _ = feature.create(
        '/b1',
        name='Im',
        target='task',
        text='x',
        level='full',
        actions=[{'id': 'ai', 'kind': 'ai'}, http_action('crm', C_URL)],
    )
    messages.clear()
    await feature.accept(hook['id'], token, b'{}', JSON, 's1')
    await feature.wait_idle()
    check(
        'P3: a [SILENT] AI result stays out of the notice',
        messages and not any('[SILENT]' in m for m in messages),
        messages,
    )
    run_reply['value'] = RUN_OK


async def dashboard_test_flag(feature, hook):
    from fastapi import FastAPI

    receiver_calls.clear()
    app = FastAPI()
    app.include_router(feature.router)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t')
    await client.post('/webhooks/test', json={'id': hook['id'], 'confirm': True})
    await feature.wait_idle()
    await client.aclose()
    check(
        'P3: an event sent with the dashboard Test button carries _naota.test',
        receiver_calls and receiver_calls[-1][2] is True,
        receiver_calls,
    )


async def abandoned_run_is_stopped(feature, store):
    saved_heartbeat = ws.HEARTBEAT_S
    ws.HEARTBEAT_S = 0.1
    run_reply['value'] = SLOW
    hook, token, _ = feature.create('/b1', name='Chậm', target='task', text='x', level='full')
    ai_levels.clear()
    _, accepted = await feature.accept(hook['id'], token, b'{}', JSON, 'slow')
    await asyncio.sleep(0.3)
    await asyncio.to_thread(store.recover, time.time() + ws.LEASE_S + 5)
    await asyncio.sleep(0.5)
    await feature.wait_idle()
    ws.HEARTBEAT_S = saved_heartbeat
    run_reply['value'] = RUN_OK
    status = store.get(accepted['run_id'])['status']
    check(
        'P3: once recovery takes the event over, the old run is stopped (never two runs at once)',
        'CANCELLED' in ai_levels and status == 'unknown',
        (ai_levels, status),
    )


async def main():
    feature = build_feature()
    store = feature.store()
    first_hook = await key_follows_address(feature, store)
    await ai_branch_identity(feature, store)
    await unknown_sibling_keeps_resend(feature, store)
    await silent_result_not_sent(feature)
    await dashboard_test_flag(feature, first_hook)
    await abandoned_run_is_stopped(feature, store)


validation_fixes()
classification()
plugin_pool()
store_rules()
business_key_release()
asyncio.run(main())

main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    "P3: when the brain folder is gone no brain's vault plugins are looked up (not even the"
    " default brain's)",
    'vault = str(_brain_root(brain)) if _webhook_brain_visible(brain) else None' in main_src,
)

if failures:
    print(f'\nFAIL {len(failures)}: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_webhook_m3_review: all pass')
