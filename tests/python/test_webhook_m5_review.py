"""Regression checks for the independent review of webhook platform M5 (operations). Every check
here was red before its fix. No network and no model are used; run the file directly or through
tests/run.py.

P2 an approval request whose first notice failed was dropped in errors_only/daily_digest
   (resent without its branches);
P2 a workflow that stopped to ask the owner was silenced in errors_only/daily_digest;
P2 after the cooldown the breaker let BREAKER_FAILS attempts through instead of one;
P2 retention deleted (and emptied the body of) events still waiting for approval;
P2 per_day and ai_per_day were undercounted after the hourly prune (500 row cap);
P2 the digest hour and the AI budget midnight followed the server's time zone, not the owner's;
P2 an AI budget refusal (even with ai_per_day 0) went to incident triage, which may call a model;
P2 one failing receiver filled the backlog and made the whole hook refuse events;
P3 the budget counted rows instead of runs; the breaker survived a change of target; the
   breaker notice ignored `none` and was lost when its send failed; one hook's digest error
   stopped the others, was retried without a cap and counted weeks; needs_you did not paginate,
   Failed left out dead and Filtered left out invalid/duplicate; CSV formulas hiding behind a
   tab, CR or spaces.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import csv
import io
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

STATE = Path(tempfile.mkdtemp(prefix='naota-wh-m5r-'))
os.environ['NAOTA_STATE_DIR'] = str(STATE)
os.environ['NAOTA_NO_REAL_JUDGE_ENGINE'] = '1'
os.environ['NAOTA_WH_NO_NETWORK'] = '1'
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import httpx  # noqa: E402
import localefmt  # noqa: E402
import webhook_actions as wa  # noqa: E402
import webhook_store as ws  # noqa: E402
import webhook_triggers as wt  # noqa: E402
import webhook_worker  # noqa: E402

failures = []
FEATURE_DIR = Path(tempfile.mkdtemp(prefix='m5r-feat-'))
JSON = 'application/json'
CRM_URL = 'https://crm.example/h'
DAY_S = 86400

messages = []
receiver_hosts = []
incidents = []
ai_levels = []
# Switches the scenarios flip: whether sending works, what the CRM answers, the workflow's reply.
channel = {'up': True}
crm_status = {'code': 200}
workflow_reply = {'value': ('Cần anh chọn mẫu A hay B?', '', True)}


def check(name, cond, them=''):
    if cond:
        print('ok   ' + name)
        return
    print('FAIL ' + name + (f'  [{them}]' if them else ''))
    failures.append(name)


async def fake_task(brain, text, level):
    ai_levels.append(level)
    return 'ok', ''


async def fake_workflow(brain, slug, text, level):
    return workflow_reply['value']


async def fake_send(chat_id, text, viec=None, web='', brain='', dedup=''):
    messages.append({'text': text, 'status': (viec or {}).get('status'), 'dedup': dedup})
    if channel['up']:
        return True, ''
    return False, 'down'


def fake_receiver(request):
    receiver_hosts.append(request.url.host)
    return httpx.Response(crm_status['code'])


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
    )
    return wt.WebhookFeature(deps)


def crm_action(url=CRM_URL):
    return {'id': 'crm', 'kind': 'http', 'url': url}


async def deliver(feature, hook, token, key):
    result = await feature.accept(hook['id'], token, b'{}', JSON, key)
    await feature.wait_idle()
    return result


async def sweep_after_backoff(feature):
    """Run one sweep as if the outbox backoff had already passed."""
    feature.clock = lambda: time.time() + 4000
    await feature.sweep()
    feature.clock = time.time


async def resent_approval_case(feature, store):
    hook, token, _ = feature.create(
        '/b',
        name='Duyệt',
        target='',
        text='',
        notify='errors_only',
        actions=[{'id': 'pos', 'kind': 'tool', 'tool': 'pos_x'}],
    )
    channel['up'] = False
    _, reply = await deliver(feature, hook, token, 'a1')
    channel['up'] = True
    messages.clear()
    await sweep_after_backoff(feature)
    check(
        'P2: the approval request is resent at the next sweep, as an approval request',
        any('duyệt' in m['text'].lower() or 'approval' in m['text'].lower() for m in messages)
        and store.get(reply['run_id'])['notified_at'] > 0,
        messages,
    )


async def workflow_question_case(feature, store):
    hook, token, _ = feature.create(
        '/b', name='Hỏi', target='workflow', workflow='wf', notify='errors_only'
    )
    messages.clear()
    _, reply = await deliver(feature, hook, token, 'w1')
    check(
        'P2: a workflow that stops to ask the owner is told in errors_only',
        store.get(reply['run_id'])['status'] == 'waiting'
        and any('mẫu A' in m['text'] for m in messages),
        messages,
    )


async def ai_budget_case(feature):
    hook, token, _ = feature.create('/b', name='Không AI', target='task', text='x', ai_per_hour=0)
    incidents.clear()
    for index in range(3):
        await feature.accept(hook['id'], token, b'{}', JSON, f'z{index}')
    await feature.wait_idle()
    check(
        'P2: an AI-budget refusal never goes to incident triage (which may use a model)',
        not incidents,
        incidents,
    )


async def half_open_breaker_case(feature, store):
    crm_status['code'] = 500
    hook, token, _ = feature.create(
        '/b', name='CRM', target='', text='', notify='none', actions=[crm_action()]
    )
    receiver_hosts.clear()
    for index in range(ws.BREAKER_FAILS):
        await deliver(feature, hook, token, f'b{index}')
    for index in range(5):
        await feature.accept(hook['id'], token, b'{}', JSON, f'p{index}')
    await feature.wait_idle()
    target = wa.target_key(feature._find_hook(hook['id'])['actions'][0])
    # Pretend the cooldown is over and every queued event and delivery is due now.
    past = time.time() - 1
    store._db.execute(
        "UPDATE breakers SET open_until=? WHERE hook_id='*' AND action_id=?", (past, target)
    )
    store._db.execute(
        "UPDATE events SET next_at=? WHERE hook_id=? AND status='queued'", (past, hook['id'])
    )
    store._db.execute(
        'UPDATE deliveries SET next_at=? WHERE event_id IN (SELECT id FROM events WHERE hook_id=?)',
        (past, hook['id']),
    )
    hits_before = len(receiver_hosts)
    feature._kick()
    await feature.wait_idle()
    probes = len(receiver_hosts) - hits_before
    check(
        'P2: after the cooldown ONE attempt goes to a receiver still down, then the breaker reopens',
        probes == 1 and store.breaker_open_until('*', target) > time.time(),
        probes,
    )


async def paused_receiver_backlog_case(feature, store):
    hook, token, _ = feature.create(
        '/b',
        name='Hai nhánh',
        target='task',
        text='x',
        notify='none',
        limits={'backlog': 3, 'per_hour': 100},
        actions=[crm_action(), {'id': 'ai', 'kind': 'ai'}],
    )
    statuses = []
    for index in range(ws.BREAKER_FAILS + 8):
        status, _ = await deliver(feature, hook, token, f'c{index}')
        statuses.append(status)
    # Spec §11: the backlog counts every unsettled event, a paused receiver's included. Past it
    # the sender gets 429 with a Retry-After, so nothing accepted is lost and the sender simply
    # tries again later. The default backlog is 10 000 events.
    events = store.page(hook_id=hook['id'], limit=100)['items']

    def ai_state(event):
        return next(d for d in event['deliveries'] if d['action_id'] == 'ai')['state']

    check(
        'P2 (spec §11): with the CRM paused, the AI delivery of each accepted event still runs; once the backlog is '
        'reached the sender is refused with 429 (not lost)',
        429 in statuses
        and statuses[:3] == [202] * 3
        and all(ai_state(event) == 'succeeded' for event in events),
        statuses,
    )
    crm_status['code'] = 200
    return hook


def retargeted_breaker_case(feature, store, hook):
    feature.update(
        hook['id'], {'actions': [crm_action('https://crm2.example/h'), {'id': 'ai', 'kind': 'ai'}]}
    )
    old_target = wa.target_key({**crm_action(), 'headers': {}})
    check(
        'P3: pointing the action elsewhere clears its breaker',
        store.breaker_open_until('*', old_target) == 0,
    )


async def breaker_notice_cases(feature):
    messages.clear()
    await feature._breaker_notice({'id': 'wh_q', 'name': 'Q', 'notify': 'none'}, 'crm', 'x')
    check('P3: no breaker notice in notify none', not messages)
    channel['up'] = False
    hook, _, _ = feature.create('/b', name='Báo', target='task', text='x')
    await feature._breaker_notice(feature._find(feature._load(), hook['id']), 'crm', 'HTTP 500')
    channel['up'] = True
    messages.clear()
    await sweep_after_backoff(feature)
    check(
        'P3: a breaker notice that could not be sent is sent at the next sweep',
        any('crm' in m['text'] for m in messages),
        messages,
    )


def insert_finished_event(db, event_id, hook_id, at, status):
    db.execute(
        'INSERT INTO events(id, hook_id, received_at, body, body_sha, status, finished_at) VALUES(?,?,?,?,?,?,?)',
        (event_id, hook_id, at, b'', '', status, at),
    )


async def list_events(client, **params):
    return (await client.get('/webhooks/events', params=params)).json()


async def event_filter_cases(store, client):
    for index in range(25):
        status = 'unknown' if index % 2 else 'waiting'
        insert_finished_event(store._db, f'ev_n{index:02d}', 'wh_page', 1000 + index, status)
    first_page = await list_events(client, hook='wh_page', status='needs_you', limit=20)
    second_page = await list_events(
        client, hook='wh_page', status='needs_you', limit=20, before=first_page['next']
    )
    check(
        'P3: the needs_you filter pages (25 events: 20 then 5)',
        len(first_page['items']) == 20 and first_page['next'] and len(second_page['items']) == 5,
        (len(first_page['items']), first_page.get('next'), len(second_page['items'])),
    )
    store._db.execute(
        "INSERT INTO events(id, hook_id, received_at, body, body_sha, status) VALUES('ev_dead','wh_page',5,x'','','dead')"
    )
    failed = await list_events(client, hook='wh_page', status='failed,dead')
    check(
        'P3: the Failed filter includes dead events',
        any(item['id'] == 'ev_dead' for item in failed['items']),
    )


async def csv_export_case(feature, client):
    formula_keys = ('\t=1+1', '\r=1+1', '  =1+1', ' @SUM(A1)')
    hook, token, _ = feature.create('/b', name='CSV', target='task', text='x', notify='none')
    for key in formula_keys:
        await feature.accept(hook['id'], token, b'{}', JSON, key)
    await feature.wait_idle()
    export = await client.get(
        '/webhooks/events/export', params={'hook': hook['id'], 'format': 'csv'}
    )
    rows = list(csv.DictReader(io.StringIO(export.text)))
    check(
        'P3: CSV cells starting with tab/CR or spaces before = @ are neutralised',
        all(str(wt._csv_safe(value)).startswith("'") for value in (*formula_keys, '-2+3'))
        and wt._csv_safe('Đã ghi.') == 'Đã ghi.'
        and rows
        and all(row['idem_key'].startswith("'") for row in rows),
        [row['idem_key'] for row in rows],
    )
    check('CSV carries the trace column too', 'trace' in rows[0])


async def feature_cases():
    feature = build_feature()
    store = feature.store()
    await resent_approval_case(feature, store)
    await workflow_question_case(feature, store)
    await ai_budget_case(feature)
    await half_open_breaker_case(feature, store)
    two_branch_hook = await paused_receiver_backlog_case(feature, store)
    retargeted_breaker_case(feature, store, two_branch_hook)
    await breaker_notice_cases(feature)

    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(feature.router)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t')
    await event_filter_cases(store, client)
    await csv_export_case(feature, client)
    await client.aclose()


def scratch_store(prefix):
    return ws.Store(Path(tempfile.mkdtemp(prefix=prefix)) / 'e.sqlite3')


def retention_cases():
    store = scratch_store('m5r-keep-')
    now = time.time()
    ten_days_ago = now - 10 * DAY_S  # inside APPROVAL_TTL_DAYS, well past the 1-day retention
    _, ingested = store.ingest(
        {'id': 'wh_w', 'brain': '/b'}, b'{"order": 1}', JSON, 'w', now=ten_days_ago
    )
    store.triage_commit(ingested['event_id'], {'decision': 'run'}, [], now=ten_days_ago)
    claimed = store.claim('W', now=ten_days_ago)
    event_id, fence = claimed['id'], claimed['fence']
    store.branches_init(event_id, fence, [{'id': 'pos', 'kind': 'tool'}], wa.delivery_id)
    store.branch_finish(event_id, fence, 'pos', 'approval', 'waiting', now=ten_days_ago)
    store.settle(event_id, fence, lambda rows: ('', ''), now=ten_days_ago)
    store.prune(now=now, keep_days={'wh_w': 1})
    kept = store.get(event_id, True)
    check(
        'P2: an event waiting for approval survives retention, with its body',
        kept is not None and kept['status'] == 'waiting' and bytes(kept['body']) == b'{"order": 1}',
        kept and kept['status'],
    )
    store.prune(now=now + (ws.APPROVAL_TTL_DAYS - 10 + 1) * DAY_S)
    expired = store.get(event_id)
    check(
        'whole chain: an approval nobody answers expires after APPROVAL_TTL_DAYS (settled, never stuck)',
        expired['status'] == 'failed'
        and 'nobody answered' in expired['error']
        and expired['branches'][0]['status'] == 'cancelled',
        expired['status'],
    )


def quota_after_prune_cases():
    store = scratch_store('m5r-q-')
    hook = {'id': 'wh_q', 'brain': '/b', 'limits': {'per_day': 700, 'per_hour': 600, 'backlog': 50}}
    now = time.time()
    for index in range(700):
        at = now - 7200 - index * 60
        insert_finished_event(store._db, f'ev_q{index}', 'wh_q', at, 'done')
        store._db.execute(
            'INSERT INTO ai_runs(hook_id, event_id, at) VALUES(?,?,?)', ('wh_q', f'ev_q{index}', at)
        )
    before_prune, _ = store.ingest(hook, b'{}', '', 'x1', now=now)
    store.prune(now=now)
    after_prune, _ = store.ingest(hook, b'{}', '', 'x2', now=now)
    check(
        'P2: the day quota still refuses after the hourly prune (no cap-prune of the last 25 h)',
        before_prune == 429 and after_prune == 429,
        (before_prune, after_prune),
    )
    check(
        'P2: the AI budget still counts all 700 runs after prune',
        store.ai_runs_since('wh_q', now - DAY_S) == 700,
    )


def ai_runs_counted_per_dispatch():
    store = scratch_store('m5r-ai-')
    _, ingested = store.ingest({'id': 'wh_ai', 'brain': '/b'}, b'{}', '', 'k')
    store.triage_commit(ingested['event_id'], {'decision': 'run'}, [])
    for _ in range(3):
        claimed = store.claim('W')
        event_id, fence = claimed['id'], claimed['fence']
        store.branches_init(event_id, fence, [{'id': 'main', 'kind': 'ai'}], wa.delivery_id)
        store.branch_dispatch(event_id, fence, 'main', ai=True)
        store.branch_finish(event_id, fence, 'main', 'failed', 'boom')
        store.settle(event_id, fence, lambda rows: ('', 'boom'))
        store.retry(event_id)
    check(
        'P3: three runs of one event count three against the AI budget',
        store.ai_runs_since('wh_ai', 0) == 3,
    )


def owner_time_zone_case():
    half_past_nine_vn = datetime(2026, 10, 19, 2, 30, tzinfo=timezone.utc).timestamp()
    check(
        "P2: the digest hour and the day start follow the owner's zone (09:30 Vietnam = 02:30 UTC)",
        str(localefmt.tz()) in ('Asia/Ho_Chi_Minh', 'Asia/Saigon')
        and wt._local(half_past_nine_vn).hour == 9
        and datetime.fromtimestamp(wt._day_start(half_past_nine_vn), localefmt.tz()).hour == 0,
        (str(localefmt.tz()), wt._local(half_past_nine_vn)),
    )


digest_sends = []


async def send_crashing_once(chat_id, text, viec=None, web='', brain='', dedup=''):
    digest_sends.append(dedup)
    if len(digest_sends) == 1:
        raise RuntimeError('channel crashed')
    return True, ''


async def run_digests():
    digest_dir = Path(tempfile.mkdtemp(prefix='m5r-dg-'))
    deps = wt.WebhookDeps(
        state_dir=lambda: digest_dir,
        run_task=fake_task,
        run_workflow=fake_workflow,
        send=send_crashing_once,
        base_url=lambda _r: '',
    )
    feature = wt.WebhookFeature(deps)
    store = feature.store()
    hook_ids = []
    for index in range(2):
        hook, token, _ = feature.create(
            '/b', name=f'D{index}', target='task', text='x', notify='daily_digest'
        )
        hook_ids.append(hook['id'])
        await feature.accept(hook['id'], token, b'{}', JSON, f'd{index}')
    await feature.wait_idle()
    digest_time = (
        wt._local(time.time()).replace(hour=webhook_worker.DIGEST_HOUR, minute=10).timestamp()
    )
    await feature._digest(max(digest_time, time.time() + 1))
    return store, hook_ids


asyncio.run(feature_cases())
retention_cases()
quota_after_prune_cases()
ai_runs_counted_per_dispatch()
owner_time_zone_case()
digest_store, digest_hooks = asyncio.run(run_digests())
check(
    "P3: a digest that raises for one hook does not stop the next hook's digest",
    len(digest_sends) == 2 and digest_store.meta_get(f'digest_day:{digest_hooks[1]}') != '',
    digest_sends,
)

if failures:
    print(f'\nFAIL {len(failures)}: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_webhook_m5_review: all pass')
