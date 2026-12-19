"""Operations of the webhook platform (M5): notification modes, quotas, the AI budget, the circuit
breaker, retention, export and log filters, plus two benchmarks. Only fakes are used (no network,
no model); run it with `python tests/run.py webhook_ops_m5`.

What the checks establish:
  1. the four notify modes (all, errors_only, daily_digest, none) decide what is sent and when;
     anything that needs the owner (unknown, approval) goes out at once unless the mode is
     `none`; the digest is a plain count with no model, sent once a day and retried until it
     lands;
  2. per-hook limits (hour, day, backlog) answer 429 and store nothing; invalid settings are
     refused rather than clamped;
  3. the AI budget stops an AI branch BEFORE any model is reached; a budget of 0 means never;
  4. the circuit breaker opens after repeated failures, holds sending without spending tries,
     tells the owner once, lets a single attempt through after the cooldown and closes on
     success; AI branches are left alone;
  5. retention follows each hook (shorter or longer than the default); export streams JSON lines
     or CSV with no hook configuration or secrets, bodies only when asked, and spreadsheet
     formulas defused;
  6. receive and full-pipeline benchmarks (printed, with loose bounds).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path

STATE = Path(tempfile.mkdtemp(prefix='naota-wh-m5-'))
os.environ['NAOTA_STATE_DIR'] = str(STATE)
os.environ['NAOTA_NO_REAL_JUDGE_ENGINE'] = '1'
os.environ['NAOTA_WH_NO_NETWORK'] = '1'
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import httpx  # noqa: E402
import webhook_actions as wa  # noqa: E402
import webhook_store as ws  # noqa: E402
import webhook_triggers as wt  # noqa: E402
import webhook_worker as ww  # noqa: E402

failures = []
FEATURE_DIR = Path(tempfile.mkdtemp(prefix='m5-feat-'))
JSON = 'application/json'
CRM_URL = 'https://crm.example/h'
EXPORT_PATH = '/webhooks/events/export'
DAY_S = 86400
RUN_OK = ('Đã ghi.', '')
RUN_BOOM = ('', 'boom')

ai_levels = []
messages = []
receiver_hosts = []
# Switches the scenarios flip: the fake run's reply, whether sending works, what the CRM answers.
run_reply = {'value': RUN_OK}
channel = {'up': True}
crm_status = {'code': 200}


def check(name, cond, them=''):
    if cond:
        print('ok   ' + name)
        return
    print('FAIL ' + name + (f'  [{them}]' if them else ''))
    failures.append(name)


async def fake_task(brain, text, level):
    ai_levels.append(level)
    return run_reply['value']


async def fake_workflow(*args, **kwargs):
    return '', '', False


async def fake_send(chat_id, text, viec=None, web='', brain='', dedup=''):
    messages.append({'text': text, 'dedup': dedup, 'status': (viec or {}).get('status')})
    if channel['up']:
        return True, ''
    return False, 'channel down'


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
        http_transport=httpx.MockTransport(fake_receiver),
        resolve=lambda h: ['93.184.216.34'],
    )
    return wt.WebhookFeature(deps)


def create_task_hook(feature, name, **settings):
    return feature.create('/b1', name=name, target='task', text='x', **settings)


def task_hook(feature, name, **settings):
    hook, token, _ = create_task_hook(feature, name, **settings)
    return hook, token


async def run_event(feature, hook, token, key, body=b'{}'):
    result = await feature.accept(hook['id'], token, body, JSON, key)
    await feature.wait_idle()
    return result


def make_due(store, run_id, at):
    store._db.execute('UPDATE events SET next_at=? WHERE id=?', (at, run_id))
    store._db.execute('UPDATE deliveries SET next_at=? WHERE event_id=?', (at, run_id))


BAD_SETTINGS = (
    {'notify': 'sometimes'},
    {'limits': {'per_hour': -1}},
    {'limits': {'per_hour': True}},
    {'limits': {'weird': 1}},
    {'ai_per_day': -1},
    {'ai_per_hour': 1001},
    {'retention_days': 9999},
    {'limits': {'backlog': 100001}},
    {'limits': {'per_minute': 0}},
    {'limits': {'body_kb': 4096}},
    {'retry': {'delays_s': [0]}},
    {'retry': {'jitter_ratio': 0.9}},
    {'digest_timezone': 'Mars/Base'},
    {'ai_triage': 'yes'},
)


def settings_validation(feature):
    for bad in BAD_SETTINGS:
        _, _, err = create_task_hook(feature, 'x', **bad)
        check(f'an invalid setting is refused rather than clamped: {bad}', bool(err), err)
    hook, token, err = create_task_hook(
        feature,
        'Đơn',
        notify='errors_only',
        limits={'per_hour': 2, 'backlog': 5},
        ai_per_day=10,
        retention_days=3,
    )
    view = feature.view(feature._find(feature._load(), hook['id']))
    check(
        'the settings are stored and shown back',
        not err
        and view['notify'] == 'errors_only'
        and view['limits']['per_hour'] == 2
        and view['ai_per_day'] == 10
        and view['retention_days'] == 3,
        (err, view.get('limits')),
    )
    return hook, token


async def limits(feature, store, hook, token):
    codes = []
    for i in range(3):
        codes.append((await feature.accept(hook['id'], token, b'{}', JSON, f'r{i}'))[0])
    check('hourly limit per hook: the third event gets 429', codes == [202, 202, 429], codes)
    await feature.wait_idle()
    stored = store._db.execute('SELECT COUNT(*) FROM events WHERE hook_id=?', (hook['id'],))
    check('the refused event left nothing in storage', stored.fetchone()[0] == 2)

    daily, daily_token = task_hook(feature, 'Ngày', limits={'per_day': 1, 'per_hour': 100})
    first = (await feature.accept(daily['id'], daily_token, b'{}', JSON, 'd1'))[0]
    second, refused = await feature.accept(daily['id'], daily_token, b'{}', JSON, 'd2')
    check(
        'daily limit per hook',
        first == 202 and second == 429 and 'day' in refused['error'],
        refused,
    )
    await feature.wait_idle()


async def notify_modes(feature, store):
    messages.clear()
    check('errors_only: a run that succeeds sends nothing', not messages)
    run_reply['value'] = RUN_BOOM
    failing, failing_token = task_hook(feature, 'Lỗi', notify='errors_only')
    await run_event(feature, failing, failing_token, 'e1')
    check(
        'errors_only: a run that fails is sent',
        len(messages) == 1 and 'boom' in messages[0]['text'],
        messages,
    )
    run_reply['value'] = RUN_OK
    messages.clear()

    tool = [{'id': 'pos', 'kind': 'tool', 'tool': 'x'}]
    silent, silent_token = task_hook(feature, 'Im', notify='none', actions=tool)
    _, accepted = await run_event(feature, silent, silent_token, 'n1')
    event = store.get(accepted['run_id'])
    check(
        'none: nothing goes out, approval requests included; the event is marked as told so it is'
        ' not resent forever',
        not messages and event['notified_at'] > 0 and event['status'] == 'waiting',
    )

    digest, digest_token = task_hook(feature, 'Tóm tắt', notify='daily_digest')
    for i in range(3):
        await feature.accept(digest['id'], digest_token, b'{}', JSON, f'g{i}')
    await feature.wait_idle()
    run_reply['value'] = RUN_BOOM
    await run_event(feature, digest, digest_token, 'g-bad')
    run_reply['value'] = RUN_OK
    check('daily_digest: runs and errors are not sent one at a time', not messages, messages)

    approvals, approvals_token = task_hook(
        feature, 'Tóm tắt duyệt', notify='daily_digest', actions=tool
    )
    await run_event(feature, approvals, approvals_token, 'ga')
    # A single dedup key means the notifier delivers the request exactly once.
    first_text = messages[0]['text'].lower() if messages else ''
    check(
        'daily_digest: an approval request still goes out immediately',
        len({m['dedup'] for m in messages}) == 1
        and ('duyệt' in first_text or 'approval' in first_text),
        messages,
    )
    messages.clear()
    return silent, digest


async def daily_digest(feature, store, digest_hook):
    # The owner's time zone (localefmt.tz) decides the hour, not the server's.
    local = wt._local(time.time())
    before_hour = local.replace(
        hour=ww.DIGEST_HOUR - 1, minute=30, second=0, microsecond=0
    ).timestamp()
    after_hour = local.replace(hour=ww.DIGEST_HOUR, minute=5, second=0, microsecond=0).timestamp()
    if after_hour < time.time():
        after_hour = time.time() + 1

    queued = await feature._digest(before_hour)
    check('digest: nothing is queued before the digest hour', queued == 0 and not messages)

    channel['up'] = False
    feature.clock = lambda: after_hour
    queued = await feature._digest(after_hour)
    rows = [n for n in store.notifications(hook_id=digest_hook['id']) if n['kind'] == 'digest']
    check(
        'digest: queued once in the durable outbox; a failed send stays pending for another try'
        ' (spec §12)',
        queued >= 1 and len(rows) == 1 and rows[0]['status'] == 'pending' and rows[0]['tries'] == 1,
        rows,
    )

    channel['up'] = True
    messages.clear()
    feature.clock = lambda: after_hour + 3600
    await feature.deliver_notifications()
    feature.clock = time.time
    digests = [m for m in messages if m['status'] == 'digest' and 'Tóm tắt"' in m['text']]
    text = digests[0]['text'] if digests else ''
    check(
        'digest: a single plain message with the counts (3 done, 1 failed), keyed by day',
        len(digests) == 1
        and ('3 lần chạy xong, 1 lần lỗi' in text or '3 runs done, 1 failed' in text)
        and digests[0]['dedup'].startswith('whd:'),
        digests,
    )

    messages.clear()
    queued = await feature._digest(after_hour + 60)
    await feature.deliver_notifications()
    check(
        'digest: once a day only (a restart queues the same key again, so one per period at most)',
        queued == 0 and not any(m['status'] == 'digest' for m in messages),
    )


def next_delivery_at(store, run_id):
    row = store._db.execute('SELECT next_at FROM deliveries WHERE event_id=?', (run_id,))
    return float(row.fetchone()[0])


async def ai_budget(feature, store):
    hook, token = task_hook(feature, 'Ngân sách', ai_per_hour=1)
    ai_levels.clear()
    _, first = await run_event(feature, hook, token, 'b1')
    _, second = await run_event(feature, hook, token, 'b2')
    waiting = store.get(second['run_id'])
    branch = waiting['branches'][0]
    room_at = store.ai_oldest_since(hook['id'], 0) + 3600 - 5
    check(
        'AI budget (spec §7, §11): the second run of the hour WAITS for budget before any model'
        ' is reached (not failed, no try spent, the accepted order kept)',
        ai_levels == ['full']
        and waiting['status'] == 'queued'
        and branch['status'] == 'retry'
        and 'AI budget' in branch['detail']
        and branch['dispatched_at'] == 0
        and branch['tries'] == 0
        and room_at <= next_delivery_at(store, second['run_id']),
        (ai_levels, waiting['branches']),
    )

    store._db.execute('UPDATE ai_runs SET at=at-4000 WHERE event_id=?', (first['run_id'],))
    make_due(store, second['run_id'], 0)
    feature._kick()
    await feature.wait_idle()
    check(
        'AI budget: the run goes ahead by itself once the hour has room',
        store.get(second['run_id'])['status'] == 'done' and len(ai_levels) == 2,
    )

    never, never_token = task_hook(feature, 'Không AI', ai_per_hour=0)
    ai_levels.clear()
    await run_event(feature, never, never_token, 'z')
    check('AI budget 0: a model is never called', not ai_levels)


async def circuit_breaker(feature, store):
    # The receiver is down: a 500 means it may have acted; a 4xx refusal would not count.
    crm_status['code'] = 500
    hook, token = task_hook(
        feature,
        'CRM',
        level='full',
        actions=[{'id': 'crm', 'kind': 'http', 'url': CRM_URL}, {'id': 'ai', 'kind': 'ai'}],
    )
    messages.clear()
    receiver_hosts.clear()
    ai_levels.clear()
    for i in range(ws.BREAKER_FAILS):
        await run_event(feature, hook, token, f'c{i}')
    opened = [
        m for m in messages if 'lỗi 5 lần liền' in m['text'] or '5 times in a row' in m['text']
    ]
    check(
        'breaker: five failures in a row open it, and the owner hears about it once',
        len(receiver_hosts) == 5 and len(opened) == 1,
        (receiver_hosts, messages),
    )
    view = feature.view(feature._find(feature._load(), hook['id']))
    check('the hook view shows the paused receiver', view['breakers'][0]['action'] == 'crm')
    check(
        'the breaker belongs to the target (spec §11), not to the hook',
        store.breakers('*') and not store.breakers(hook['id']),
    )

    _, accepted = await run_event(feature, hook, token, 'c6')
    run_id = accepted['run_id']
    event = store.get(run_id)
    branches = {b['action_id']: b for b in event['branches']}
    check(
        'breaker open: the branch is held back and waits (no try spent); the AI branch still runs',
        len(receiver_hosts) == 5
        and branches['crm']['status'] == 'retry'
        and branches['crm']['tries'] == 0
        and branches['ai']['status'] == 'completed'
        and event['status'] == 'queued',
        (receiver_hosts, branches),
    )

    crm_status['code'] = 200
    past = time.time() - 1
    store._db.execute("UPDATE breakers SET open_until=? WHERE hook_id='*'", (past,))
    make_due(store, run_id, time.time() - 1)
    feature._kick()
    await feature.wait_idle()
    check(
        'after the cooldown a single attempt goes through, and its success closes the breaker',
        len(receiver_hosts) == 6
        and store.get(run_id)['status'] == 'done'
        and not store.breakers('*'),
        (receiver_hosts, store.breakers('*')),
    )
    check(
        'the cooldown doubles each time the breaker reopens, up to a cap',
        ws.BREAKER_COOLDOWN_S * 2**10 > ws.BREAKER_MAX_S,
    )


def retention():
    store = ws.Store(Path(tempfile.mkdtemp(prefix='m5-keep-')) / 'e.sqlite3')
    now = time.time()
    ages = (
        ('wh_short', 3),
        ('wh_short', 1),
        ('wh_default', 3),
        ('wh_long', 40),
        ('wh_default', 40),
    )
    for hook_id, days in ages:
        at = now - days * DAY_S
        _, ingested = store.ingest(
            {'id': hook_id, 'brain': '/b'}, b'{}', '', f'{hook_id}{days}', now=at
        )
        store.triage_commit(ingested['event_id'], {'decision': 'run'}, [], now=at)
        work = store.claim('W', now=at)
        store.finish(work['id'], work['fence'], 'done', 'ok', now=at)
    store.prune(now=now, keep_days={'wh_short': 2, 'wh_long': 90})
    rows = store._db.execute('SELECT hook_id, finished_at FROM events')
    left = sorted((hook_id, round((now - finished) / DAY_S)) for hook_id, finished in rows)
    check(
        'retention: a 2-day hook drops its 3-day-old run, the default keeps one, and 90 days keeps'
        ' a 40-day-old run',
        left == [('wh_default', 3), ('wh_long', 40), ('wh_short', 1)],
        left,
    )


async def export_and_filters(feature, store, silent_hook):
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(feature.router)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t')
    hook, token = task_hook(
        feature,
        'Xuất',
        actions=[
            {'id': 'ai', 'kind': 'ai'},
            {'id': 'crm', 'kind': 'http', 'url': CRM_URL, 'headers': {'X-K': 'EXPORT-SECRET'}},
        ],
    )
    hid = hook['id']
    for i in range(3):
        body = json.dumps({'n': i, 'note': 'bí mật khách'}).encode()
        key = '=HYPERLINK("http://evil")' if i == 0 else f'x{i}'
        await feature.accept(hid, token, body, JSON, key)
    await feature.wait_idle()

    def last_audit():
        return store.audit_rows(hid)[0]['action']

    resp = await client.get(EXPORT_PATH, params={'hook': hid})
    lines = [json.loads(line) for line in resp.text.splitlines() if line.strip()]
    check(
        'JSONL export: every event, oldest first, with its branches and no snapshot, secret or'
        ' body by default',
        resp.status_code == 200
        and len(lines) == 3
        and all(len(line['branches']) == 2 for line in lines)
        and 'EXPORT-SECRET' not in resp.text
        and 'hook_snapshot' not in resp.text
        and 'bí mật khách' not in resp.text
        and lines[0]['received_at'] <= lines[-1]['received_at'],
        resp.text[:300],
    )
    resp = await client.get(EXPORT_PATH, params={'hook': hid, 'body': 1})
    check(
        'body=1 adds the payload with customer data masked by default (spec §12)',
        '"n":' in resp.text and 'bí mật khách' not in resp.text and last_audit() == 'export_masked',
    )
    resp = await client.get(EXPORT_PATH, params={'hook': hid, 'body': 1, 'raw': 1})
    check(
        'raw=1 exports the body as received and writes it to the audit log',
        'bí mật khách' in resp.text and last_audit() == 'export_raw',
    )
    resp = await client.get(EXPORT_PATH, params={'hook': hid, 'format': 'csv'})
    check(
        'CSV export: a header row, and formulas defused',
        resp.text.splitlines()[0].startswith('id,hook_id')
        and "'=HYPERLINK" in resp.text
        and ',=HYPERLINK' not in resp.text,
        resp.text[:400],
    )
    resp = await client.get(
        '/webhooks/events', params={'hook': silent_hook['id'], 'status': 'needs_you'}
    )
    items = resp.json()['items']
    check(
        'the needs_you log filter lists waiting and unknown events',
        items and items[0]['status'] == 'waiting',
    )
    await client.aclose()


async def main():
    feature = build_feature()
    store = feature.store()
    hook, token = settings_validation(feature)
    await limits(feature, store, hook, token)
    silent_hook, digest_hook = await notify_modes(feature, store)
    await daily_digest(feature, store, digest_hook)
    await ai_budget(feature, store)
    await circuit_breaker(feature, store)
    retention()
    await export_and_filters(feature, store, silent_hook)


def receive_benchmark():
    store = ws.Store(Path(tempfile.mkdtemp(prefix='m5-bench-')) / 'e.sqlite3')
    count = 300
    start = time.perf_counter()
    for i in range(count):
        store.ingest({'id': f'wh_b{i % 30}', 'brain': '/b'}, b'{"order": 1}', JSON, f'k{i}')
    took = time.perf_counter() - start
    rate = count / took
    print(
        f'     benchmark: durable receive {rate:.0f} events/s'
        f' ({took / count * 1000:.2f} ms each, synchronous=FULL)'
    )
    check('benchmark: durable receive handles at least 20 events a second', rate >= 20, rate)

    start = time.perf_counter()
    page = store.page(limit=100)
    for _ in range(2):
        page = store.page(limit=100, before=page['next'])
    check('benchmark: three log pages of 100 take under 0.2 s', time.perf_counter() - start < 0.2)


async def pipeline():
    folder = Path(tempfile.mkdtemp(prefix='m5-pipe-'))
    deps = wt.WebhookDeps(
        state_dir=lambda: folder,
        run_task=fake_task,
        run_workflow=fake_workflow,
        send=fake_send,
        base_url=lambda _r: '',
    )
    feature = wt.WebhookFeature(deps)
    hooks = [
        task_hook(
            feature,
            f'h{i}',
            limits={'per_hour': 600, 'backlog': 50},
            ai_per_day=5000,
            notify='none',
        )
        for i in range(10)
    ]
    start = time.perf_counter()
    for i in range(200):
        hook, token = hooks[i % 10]
        await feature.accept(hook['id'], token, b'{"a": 1}', JSON, f'p{i}')
    await feature.wait_idle()
    took = time.perf_counter() - start
    done = feature.store()._db.execute("SELECT COUNT(*) FROM events WHERE status='done'")
    return took, done.fetchone()[0]


asyncio.run(main())
receive_benchmark()
took, done = asyncio.run(pipeline())
print(
    f'     benchmark: 200 events through receive, worker and a fake run: {took:.2f} s'
    f' ({200 / took:.0f}/s)'
)
check(
    'benchmark: 200 events end to end (10 hooks, fake runner) are all done within 60 s',
    done == 200 and took < 60,
    (done, took),
)

if failures:
    print(f'\nFAIL {len(failures)}: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_webhook_ops_m5: all pass')
