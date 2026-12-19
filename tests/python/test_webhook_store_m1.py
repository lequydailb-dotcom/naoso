"""Durable webhook events (webhook platform milestone M1).

    python tests/run.py webhook_store_m1      (offline and model free: every runner is a fake)

Proven against a real temporary SQLite file and real child processes:
  1. the 202 is sent only once the event AND its idempotency key are committed together; a crash
     before that commit keeps neither, a crash after it keeps both (and the event runs after a
     restart);
  2. simultaneous copies of one key, from threads or from separate processes, are accepted once;
  3. the limits (rate, backlog, disk) refuse without storing anything;
  4. two workers never run the same event, and a worker whose lease was taken over can no longer
     write a result (the fence);
  5. a crash after the runner was called leaves the event `unknown`; it is NOT rerun on its own and
     the owner can retry or resolve it; a lease lost before dispatch reruns the event, once;
  6. failures before dispatch back off and end `dead`; deleting or disabling a hook settles its
     waiting events; lowering a hook's level also applies to events already waiting;
  7. an owner notice lost to a crash between commit and notice is resent with the same dedup key;
  8. the event log API pages its results, never lists bodies, and retry and resolve work through
     the routes;
  9. keys an older hook remembered stay duplicates, and pruning keeps unknown events.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

STATE = Path(tempfile.mkdtemp(prefix='naota-wh-m1-'))
os.environ['NAOTA_STATE_DIR'] = str(STATE)
os.environ['NAOTA_NO_REAL_JUDGE_ENGINE'] = '1'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import webhook_store as ws  # noqa: E402
import webhook_triggers as wt  # noqa: E402

failures = []


def check(label, passed, detail=''):
    suffix = ''
    if detail and not passed:
        suffix = '  [' + str(detail) + ']'
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


PYTHON = sys.executable
HOOK = {
    'id': 'wh_test',
    'name': 'Lead',
    'brain': '/b',
    'target': 'task',
    'text': 'Gọi lại',
    'level': 'full',
}


def fresh_dir(prefix):
    return Path(tempfile.mkdtemp(prefix=prefix))


def admit(store):
    """Spec section 4.2 runs the rules AFTER the commit. With no rules on the hook, triage only
    moves each received event into the queue."""
    for row in store.triage_candidates(1000, now=time.time() + 10**6):
        store.triage_commit(row['id'], {'decision': 'run'}, [])


def child_env(state, extra=None):
    return dict(os.environ, NAOTA_STATE_DIR=str(state), PYTHONPATH=str(SERVER), **(extra or {}))


def run_child(code, extra_env, state):
    return subprocess.run(
        [PYTHON, '-c', code],
        env=child_env(state, extra_env),
        capture_output=True,
        text=True,
        timeout=60,
    )


def query(db_path, sql, args=()):
    connection = sqlite3.connect(str(db_path))
    try:
        return connection.execute(sql, args).fetchall()
    finally:
        connection.close()


def count(db_path, table):
    return query(db_path, f'SELECT COUNT(*) FROM {table}')[0][0]


def scalar(store, sql, args=()):
    return store._db.execute(sql, args).fetchone()[0]


def finish_claimed(store, worker):
    row = store.claim(worker)
    store.mark_dispatched(row['id'], row['fence'])
    store.finish(row['id'], row['fence'], 'done', 'ok')
    return row


# ---- 1. The ACK follows the commit: crashes before and after it, in a child process ----
INGEST_SCRIPT = (
    'import webhook_store as ws, json, sys, os\n'
    "st = ws.Store(os.path.join(os.environ['NAOTA_STATE_DIR'], 'e.sqlite3'))\n"
    'h = json.loads(sys.argv[1]) if len(sys.argv) > 1 else ' + repr(HOOK) + '\n'
    "code, info = st.ingest(h, b'{\"order\": 1}', 'application/json', 'key-1')\n"
    "print('ACK', code)\n"
)

crash_early = fresh_dir('wh-crash-')
outcome = run_child(INGEST_SCRIPT, {'NAOTA_WH_CRASH_AT': 'before_commit'}, crash_early)
check(
    'crash before the commit: the process dies without answering',
    outcome.returncode == 77 and 'ACK' not in outcome.stdout,
    outcome,
)
early_db = crash_early / 'e.sqlite3'
check(
    'crash before the commit: neither the event nor the key survived',
    count(early_db, 'events') == 0 and count(early_db, 'dedup') == 0,
)
outcome = run_child(INGEST_SCRIPT, {}, crash_early)
check(
    "the sender's retry after that crash is accepted (202), not a duplicate",
    'ACK 202' in outcome.stdout,
    outcome.stdout + outcome.stderr,
)

crash_late = fresh_dir('wh-crash-')
outcome = run_child(INGEST_SCRIPT, {'NAOTA_WH_CRASH_AT': 'after_commit'}, crash_late)
late_db = crash_late / 'e.sqlite3'
check(
    'crash after the commit, before the ACK: event and key are both stored',
    outcome.returncode == 77
    and query(late_db, 'SELECT status FROM events') == [('received',)]
    and count(late_db, 'dedup') == 1,
)
outcome = run_child(INGEST_SCRIPT, {}, crash_late)
check(
    "the sender's retry then is a duplicate of the stored event",
    'ACK 200' in outcome.stdout and count(late_db, 'events') == 1,
    outcome.stdout,
)

# ---- 2. Simultaneous duplicates, from threads and from processes ----
race_dir = fresh_dir('wh-conc-')
race_store = ws.Store(race_dir / 'e.sqlite3')
thread_codes = []


def ingest_same_key():
    thread_codes.append(race_store.ingest(HOOK, b'x', 'text/plain', 'same')[0])


racers = [threading.Thread(target=ingest_same_key) for _ in range(8)]
for racer in racers:
    racer.start()
for racer in racers:
    racer.join()
check(
    '8 threads with one key: a single 202', sorted(thread_codes) == [200] * 7 + [202], thread_codes
)
processes = [
    subprocess.Popen(
        [PYTHON, '-c', INGEST_SCRIPT.replace('key-1', 'proc-key')],
        env=child_env(race_dir),
        stdout=subprocess.PIPE,
        text=True,
    )
    for _ in range(5)
]
outputs = [process.communicate(timeout=60)[0] for process in processes]
process_codes = sorted(output.strip().split()[-1] for output in outputs)
check('5 processes with one key: a single 202', process_codes == ['200'] * 4 + ['202'], outputs)

# ---- 3. A refused request stores nothing ----
limit_store = ws.Store(fresh_dir('wh-lim-') / 'e.sqlite3')
now = time.time()
# Spec section 11: ingress is limited per minute (300 by default, 10 s burst), not 30 per hour.
rate_hook = dict(HOOK, limits={'per_minute': 30})
for number in range(30):
    limit_store._db.execute(
        "INSERT INTO events(id, hook_id, received_at, body, body_sha, status) VALUES(?,?,?,?,?, 'done')",
        (f'ev_r{number}', HOOK['id'], now - 30, b'', ''),
    )
status, info = limit_store.ingest(rate_hook, b'x', '', 'k-rate', now=now)
check(
    'over the ingress rate: 429 and nothing stored',
    status == 429
    and info['reason'] == 'rate'
    and scalar(limit_store, 'SELECT COUNT(*) FROM dedup') == 0,
)
status, _ = limit_store.ingest(rate_hook, b'x', '', 'k-old', now=now + 61)
check('one minute later the same hook is accepted again', status == 202)
burst_hook = dict(HOOK, id='wh_burst', limits={'burst': 2})
burst_results = [limit_store.ingest(burst_hook, b'x', '', '', now=now) for _ in range(3)]
check(
    "past the 10 s burst: 429 'burst' with a Retry-After",
    tuple(result[0] for result in burst_results) == (202, 202, 429)
    and burst_results[2][1]['reason'] == 'burst'
    and burst_results[2][1]['retry_after'] > 0,
)
backlog_hook = dict(HOOK, id='wh_backlog', limits={'backlog': 6})
for number in range(6):
    limit_store.ingest(backlog_hook, b'x', '', f'b{number}', now=now - 300 + number)
status, info = limit_store.ingest(backlog_hook, b'x', '', 'b-over', now=now)
check(
    "backlog full: 429 'backlog' and the key is not kept",
    status == 429
    and info['reason'] == 'backlog'
    and limit_store._db.execute("SELECT 1 FROM dedup WHERE idem_key LIKE '%b-over'").fetchone()
    is None,
)
saved_cap = ws.DB_MAX_BYTES
ws.DB_MAX_BYTES = 1
try:
    limit_store.ingest(dict(HOOK, id='wh_disk'), b'x', '', 'd1')
    check('a store past its disk cap refuses (Busy)', False)
except ws.Busy:
    check(
        'a store past its disk cap refuses (Busy) and keeps nothing',
        scalar(limit_store, "SELECT COUNT(*) FROM events WHERE hook_id='wh_disk'") == 0,
    )
ws.DB_MAX_BYTES = saved_cap

# ---- 4. Two workers, leases and the fence ----
worker_dir = fresh_dir('wh-work-')
store_a = ws.Store(worker_dir / 'e.sqlite3')
store_b = ws.Store(worker_dir / 'e.sqlite3')
for number in range(3):
    store_a.ingest(dict(HOOK, id=f'wh_h{number}'), b'x', '', f'w{number}')
admit(store_a)
claimed_ids = []
claimed_lock = threading.Lock()


def drain_queue(store, worker):
    while True:
        row = store.claim(worker)
        if row is None:
            return
        with claimed_lock:
            claimed_ids.append(row['id'])
        store.mark_dispatched(row['id'], row['fence'])
        store.finish(row['id'], row['fence'], 'done', 'ok')


workers = [
    threading.Thread(target=drain_queue, args=(store_a, 'A')),
    threading.Thread(target=drain_queue, args=(store_b, 'B')),
]
for thread in workers:
    thread.start()
for thread in workers:
    thread.join()
check(
    'two workers: each event claimed exactly once',
    sorted(claimed_ids) == sorted(set(claimed_ids)) and len(claimed_ids) == 3,
    claimed_ids,
)

store_a.ingest(HOOK, b'x', '', 'fence-1')
admit(store_a)
first_claim = store_a.claim('A')
second_accepted = store_a.ingest(HOOK, b'y', '', 'fence-2')[0] == 202
admit(store_a)
check(
    'one event per hook at a time: a second claim waits while the first lease holds',
    second_accepted and store_b.claim('B') is None,
)
after_lease = time.time() + ws.LEASE_S + 1
recovered = store_b.recover(now=after_lease)
check('a lease that expired before dispatch goes back to the queue', recovered['requeued'] == 1)
takeover = store_b.claim('B', now=after_lease)
check(
    'the new owner holds a higher fence',
    takeover is not None
    and takeover['id'] == first_claim['id']
    and takeover['fence'] == first_claim['fence'] + 1,
)
stale_id, stale_fence = first_claim['id'], first_claim['fence']
check(
    'the old owner cannot start (dispatch refused)',
    not store_a.mark_dispatched(stale_id, stale_fence),
)
check(
    'the old owner cannot write a result',
    not store_a.finish(stale_id, stale_fence, 'done', 'stale'),
)
check('the old owner cannot renew the lease', not store_a.heartbeat(stale_id, stale_fence))
check(
    'the new owner finishes normally',
    store_b.mark_dispatched(takeover['id'], takeover['fence'])
    and store_b.finish(takeover['id'], takeover['fence'], 'done', 'fresh')
    and store_b.get(takeover['id'])['result'] == 'fresh',
)
attempts = store_b.get(takeover['id'])['attempts']
check(
    "the attempt log shows the lost lease (keeping the stale run's late result) and then the success",
    [attempt['outcome'] for attempt in attempts] == ['late:done', 'done']
    and attempts[0]['late_result'] == 'stale',
    attempts,
)

# A write that raises must not leave the shared connection inside a transaction: the open
# transaction would keep the file locked for everybody else.
store_a.ingest(dict(HOOK, id='wh_tx'), b'x', '', 'tx-1')
admit(store_a)
dispatched = store_a.claim('A')
store_a.mark_dispatched(dispatched['id'], dispatched['fence'])
try:
    store_a.requeue_before_dispatch(dispatched['id'], dispatched['fence'], 'boom')
    check('requeue after dispatch is refused', False)
except ValueError:
    pass
outsider = sqlite3.connect(str(worker_dir / 'e.sqlite3'), timeout=1, isolation_level=None)
try:
    outsider.execute('BEGIN IMMEDIATE')
    outsider.execute('ROLLBACK')
    file_free = True
except sqlite3.OperationalError:
    file_free = False
check(
    'a refused write rolls back: another process can write right after',
    file_free and not store_a._db.in_transaction,
)
check(
    'and the refused event is untouched (still running, dispatched)',
    store_a.get(dispatched['id'])['status'] == 'running'
    and store_a.get(dispatched['id'])['dispatched_at'] > 0,
)

# ---- 5 to 9: through the real feature (its routes, fake runners, a fake notifier) ----
FEATURE_STATE = fresh_dir('wh-feat-')
notices = []
runner_calls = []
task_reply = {'v': ('Đã gọi khách.', '')}


async def fake_task(brain, text, level):
    runner_calls.append(('task', brain, level, text))
    return task_reply['v']


async def fake_workflow(brain, slug, text, level):
    runner_calls.append(('wf', brain, level, slug))
    return 'xong', '', False


async def fake_send(chat_id, text, viec=None, web='', brain='', dedup=''):
    notices.append({'text': text, 'dedup': dedup, 'status': (viec or {}).get('status')})
    return True, ''


def build_feature(state=None, base_url='https://x', with_workflow_check=True):
    target = FEATURE_STATE if state is None else state
    options = dict(
        state_dir=lambda: target,
        run_task=fake_task,
        run_workflow=fake_workflow,
        send=fake_send,
        base_url=lambda _request: base_url,
    )
    if with_workflow_check:
        options['workflow_exists'] = lambda brain, slug: True
    return wt.WebhookFeature(wt.WebhookDeps(**options))


def runs_with(marker):
    return sum(1 for call in runner_calls if marker in call[3])


def route_client(feature):
    """An httpx client on the feature's router in THIS event loop; TestClient would run its own
    loop and kill the worker the feature starts."""
    from fastapi import FastAPI
    import httpx

    app = FastAPI()
    app.include_router(feature.router)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t')


def stored_hook(feature, hook_id):
    return feature._find(feature._load(), hook_id)


def ingest_for(feature, hook_id, body, content_type, key):
    return feature.store().ingest(stored_hook(feature, hook_id), body, content_type, key)[1][
        'event_id'
    ]


def crash_after_dispatch_script(hook_id, token):
    return (
        'import asyncio, os, json, webhook_triggers as wt\n'
        'from pathlib import Path\n'
        "S = Path(os.environ['NAOTA_STATE_DIR'])\n"
        'async def run_task(b, t, l):\n'
        "    (S / 'effects.txt').open('a').write('ran\\n')\n"
        "    return 'ok', ''\n"
        "async def nop(*a, **k): return '', '', False\n"
        "async def send(*a, **k): return True, ''\n"
        'f = wt.WebhookFeature(wt.WebhookDeps(state_dir=lambda: S, run_task=run_task, run_workflow=nop, send=send,'
        " base_url=lambda r: ''))\n"
        'async def go():\n'
        '    code, resp = await f.accept('
        + repr(hook_id)
        + ', '
        + repr(token)
        + ", b'{\"o\":1}', 'application/json', 'crash-1')\n"
        "    print('ACK', code, flush=True)\n"
        '    await f.wait_idle()\n'
        'asyncio.run(go())\n'
    )


async def unknown_after_crash_and_owner_actions():
    first_feature = build_feature()
    hook, token, _ = first_feature.create(
        '/b', name='Đơn', target='task', text='Ghi đơn', level='full', chat_id='web:1'
    )

    # The child crashes after calling the runner and before writing its result.
    outcome = run_child(
        crash_after_dispatch_script(hook['id'], token),
        {'NAOTA_WH_CRASH_AT': 'after_dispatch'},
        FEATURE_STATE,
    )
    effects_file = FEATURE_STATE / 'effects.txt'
    effects = effects_file.read_text().count('ran') if effects_file.exists() else 0
    check(
        'child: accepted, ran the outside effect once, then died before writing the result',
        'ACK 202' in outcome.stdout and outcome.returncode == 77 and effects == 1,
        (outcome.returncode, outcome.stdout, outcome.stderr[-300:]),
    )
    feature = build_feature()
    store = feature.store()
    event_id = scalar(store, "SELECT event_id FROM dedup WHERE idem_key='h:crash-1'")
    check(
        "after the crash the event is still 'running' with its dispatch recorded",
        store.get(event_id)['status'] == 'running' and store.get(event_id)['dispatched_at'] > 0,
    )
    recovered = store.recover(now=time.time() + ws.LEASE_S + 1)
    check(
        'restart recovery: a dispatched event with an expired lease becomes unknown',
        recovered['unknown'] == 1 and store.get(event_id)['status'] == 'unknown',
    )
    calls_before = len(runner_calls)
    await feature.sweep()
    await feature.wait_idle()
    check('an unknown event is NOT rerun on its own', len(runner_calls) == calls_before)
    check(
        'the owner is told it is unknown', any(notice['status'] == 'unknown' for notice in notices)
    )
    status, reply = await feature.accept(
        hook['id'], token, b'{"o":1}', 'application/json', 'crash-1'
    )
    check(
        "the sender's retry with the same key is a duplicate (no second order)",
        status == 200 and reply['duplicate'],
    )

    client = route_client(feature)
    response = await client.post(
        '/webhooks/events/resolve',
        json={'id': event_id, 'outcome': 'done', 'note': 'checked in the shop'},
    )
    check(
        'the owner resolves the unknown event as done',
        response.status_code == 200 and store.get(event_id)['status'] == 'done',
    )
    response = await client.post(
        '/webhooks/events/resolve', json={'id': event_id, 'outcome': 'done'}
    )
    check('resolving twice is refused', response.status_code == 409)

    # An ordinary event runs once.
    _, reply = await feature.accept(hook['id'], token, b'{"o":2}', 'application/json', 'pre-1')
    await feature.wait_idle()
    check(
        'an ordinary event runs once and is done',
        store.get(reply['run_id'])['status'] == 'done' and runs_with('"o": 2') == 1,
    )

    # Retrying a failed run is up to the owner; it is never retried on its own.
    task_reply['v'] = ('', 'engine timeout')
    _, failed = await feature.accept(hook['id'], token, b'{"o":3}', 'application/json', 'fail-1')
    await feature.wait_idle()
    check(
        'a run that returned an error is failed and not retried on its own',
        store.get(failed['run_id'])['status'] == 'failed' and runs_with('"o": 3') == 1,
    )
    task_reply['v'] = ('ổn rồi', '')
    response = await client.post('/webhooks/events/retry', json={'id': failed['run_id']})
    await feature.wait_idle()
    check(
        'an owner retry runs it again and it is done',
        response.status_code == 200
        and store.get(failed['run_id'])['status'] == 'done'
        and runs_with('"o": 3') == 2,
    )
    response = await client.post('/webhooks/events/retry', json={'id': failed['run_id']})
    check('retrying a done event is refused', response.status_code == 409)

    # A failure before dispatch backs off and ends dead.
    doomed = ingest_for(feature, hook['id'], b'{"o":4}', 'application/json', 'pre-fail')
    admit(store)
    real_find_hook = feature._find_hook
    lookups = {'n': 0}

    def failing_find_hook(hook_id):
        lookups['n'] += 1
        raise OSError('disk read error')

    feature._find_hook = failing_find_hook
    start = time.time()
    for attempt in range(ws.MAX_AUTO_TRIES):
        row = store.claim(feature.worker_id, now=start + 1000 * (attempt + 1))
        await feature._run_event(store, row, row['id'], row['fence'])
    feature._find_hook = real_find_hook
    check(
        'a failure before dispatch backs off and ends dead after MAX_AUTO_TRIES',
        store.get(doomed)['status'] == 'dead'
        and store.get(doomed)['dispatched_at'] == 0
        and lookups['n'] == ws.MAX_AUTO_TRIES,
    )
    check(
        'and the runner was never called for it',
        not any('"o": 4' in call[3] for call in runner_calls),
    )


async def permissions_notices_and_event_log():
    # Permissions are read at run time: a lower level applies to waiting events.
    feature = build_feature()
    hook, _, _ = feature.create('/b', name='Hạ quyền', target='task', text='x', level='full')
    store = feature.store()
    ingest_for(feature, hook['id'], b'{"o":5}', 'application/json', 'lv')
    admit(store)
    feature.update(hook['id'], {'level': 'suggest'})
    feature._kick()
    await feature.wait_idle()
    level_runs = [call for call in runner_calls if '"o": 5' in call[3]]
    check(
        "an event received at 'full' runs at the hook's CURRENT lower level",
        level_runs and level_runs[-1][2] == 'suggest',
        level_runs,
    )
    # Spec section 12 has two switches. "Stop receiving" refuses NEW requests while an event
    # already answered with 202 still runs. "Pause processing" keeps receiving and storing but runs
    # nothing until resumed.
    accepted_before_stop = ingest_for(feature, hook['id'], b'{"o":6}', 'application/json', 'off')
    feature.update(hook['id'], {'enabled': False})
    feature._kick()
    await feature.wait_idle()
    check(
        'an event accepted before the hook stopped receiving still runs (a 202 promised it)',
        store.get(accepted_before_stop)['status'] == 'done'
        and any('"o": 6' in call[3] for call in runner_calls),
    )
    feature.update(hook['id'], {'enabled': True})
    feature.pause(hook['id'], True)
    while_paused = ingest_for(feature, hook['id'], b'{"o":61}', 'application/json', 'pz')
    feature._kick()
    await feature.wait_idle()
    check(
        'a paused hook still stores events without running them',
        store.get(while_paused)['status'] == 'received'
        and not any('"o": 61' in call[3] for call in runner_calls),
    )
    feature.pause(hook['id'], False)
    await feature.wait_idle()
    check('resuming runs what was waiting', store.get(while_paused)['status'] == 'done')
    before_delete = ingest_for(feature, hook['id'], b'{"o":7}', 'application/json', 'del')
    store._db.execute('UPDATE events SET next_at=? WHERE id=?', (time.time() + 3600, before_delete))
    feature.delete(hook['id'])
    check(
        'deleting a hook cancels its waiting events (retention removes them later) and drops its keys',
        store.get(before_delete)['status'] == 'cancelled'
        and scalar(store, 'SELECT COUNT(*) FROM dedup WHERE hook_id=?', (hook['id'],)) == 0,
    )

    # A notice lost between the commit and sending it goes out at the next sweep, same dedup key.
    notice_hook, _, _ = feature.create(
        '/b', name='Báo lại', target='task', text='x', chat_id='web:9'
    )
    notice_event = ingest_for(feature, notice_hook['id'], b'{"o":8}', '', 'nt')
    admit(store)
    row = store.claim('X')
    store.mark_dispatched(row['id'], row['fence'])
    store.finish(row['id'], row['fence'], 'done', 'kết quả 8')
    await feature.sweep()
    dedup_key = f"wh:{notice_hook['id']}:{notice_event}:{row['fence']}"
    resent = [notice for notice in notices if notice['dedup'] == dedup_key]
    check(
        'a finished event whose notice never went out is notified at the next sweep, with its own dedup key',
        len(resent) == 1 and 'kết quả 8' in resent[0]['text'],
        resent,
    )
    await feature.sweep()
    check('and only once', len([notice for notice in notices if notice['dedup'] == dedup_key]) == 1)

    # Event log API: pages and no bodies. The 25 finished events go straight into the store, as the
    # hook's own rate and backlog limits would refuse them.
    for number in range(25):
        store._db.execute(
            'INSERT INTO events(id, hook_id, received_at, content_type, body, body_sha, status,'
            " finished_at, notified_at) VALUES(?,?,?,?,?,?, 'done', ?, ?)",
            (
                f'ev_pg{number:02d}',
                notice_hook['id'],
                time.time() - 100 + number,
                'application/json',
                json.dumps({'secret': f's{number}'}).encode(),
                '',
                time.time(),
                time.time(),
            ),
        )
    client = route_client(feature)

    async def event_page(**extra):
        params = {'hook': notice_hook['id'], 'limit': 10, **extra}
        return (await client.get('/webhooks/events', params=params)).json()

    first_page = await event_page()
    second_page = await event_page(before=first_page['next'])
    first_ids = [item['id'] for item in first_page['items']]
    second_ids = [item['id'] for item in second_page['items']]
    check(
        'event log: pages of 10, newest first, no overlap, cursor to the next page',
        len(first_ids) == 10
        and len(second_ids) == 10
        and not set(first_ids) & set(second_ids)
        and first_page['next'],
    )
    check(
        'the event log never lists bodies',
        'secret' not in json.dumps(first_page)
        and all('body' not in item for item in first_page['items']),
    )
    sample_id = next(
        event_id for event_id in first_ids + second_ids if event_id.startswith('ev_pg')
    )
    detail = (await client.get('/webhooks/events/' + sample_id)).json()
    shown = detail['event']
    check(
        'event detail shows the payload MASKED by default, with the attempts and a timeline',
        detail['ok']
        and '"s1' not in shown['payload']
        and '••••' in shown['payload']
        and shown['masked']
        and 'attempts' in shown
        and shown['timeline']
        and 'hook_snapshot' not in shown,
    )
    raw_view = (await client.get('/webhooks/events/' + shown['id'], params={'raw': 1})).json()
    check(
        'raw=1 shows it as received and is recorded in the audit log',
        '"secret": "s' in raw_view['event']['payload']
        and any(
            entry['action'] == 'view_raw' and entry['event_id'] == shown['id']
            for entry in store.audit_rows()
        ),
    )
    await feature.wait_idle()


async def restart_legacy_and_pruning():
    # Events queued by an earlier process run once a new one starts.
    restart_dir = fresh_dir('wh-restart-')
    before_restart = build_feature(restart_dir, base_url='', with_workflow_check=False)
    hook, _, _ = before_restart.create('/b', name='Khởi động lại', target='task', text='x')
    queued = ingest_for(before_restart, hook['id'], b'{"o":9}', '', 'rs')
    admit(before_restart.store())
    before_restart.store().close()
    after_restart = build_feature(restart_dir, base_url='', with_workflow_check=False)
    await after_restart.sweep()
    await after_restart.wait_idle()
    check(
        'an event stored before a restart runs after it',
        after_restart.store().get(queued)['status'] == 'done' and runs_with('"o": 9') == 1,
    )

    # Keys stored in the old webhooks.json stay duplicates.
    legacy_dir = fresh_dir('wh-legacy-')
    legacy_hook = {
        'id': 'wh_old',
        'name': 'cũ',
        'brain': '/b',
        'target': 'task',
        'text': 'x',
        'level': 'full',
        'enabled': True,
        'token_hash': wt.hash_token('t0k'),
        'seen_keys': ['old-1', 'old-2'],
    }
    (legacy_dir / 'webhooks.json').write_text(
        json.dumps({'hooks': [legacy_hook]}), encoding='utf-8'
    )
    legacy = build_feature(legacy_dir, base_url='', with_workflow_check=False)
    status, reply = await legacy.accept('wh_old', 't0k', b'{}', 'application/json', 'old-1')
    check(
        'a key remembered before the upgrade is still a duplicate',
        status == 200 and reply['duplicate'],
    )
    # Spec section 13: webhooks.json moves into the store, after a snapshot, and is then set aside so
    # an older build never runs a stale copy next to this one (the rollback tool rewrites it).
    migrated = legacy_dir / 'webhooks.json.migrated'
    check(
        'the migration snapshots webhooks.json and moves it aside',
        not (legacy_dir / 'webhooks.json').exists()
        and migrated.exists()
        and any(
            entry.name.startswith('webhooks.json.pre-triggers-') for entry in legacy_dir.iterdir()
        )
        and 'old-1' in migrated.read_text(encoding='utf-8'),
    )
    await legacy.wait_idle()

    # Pruning never drops unknown events.
    store = legacy.store()
    store._db.execute(
        'INSERT INTO events(id, hook_id, received_at, body, body_sha, status, finished_at) VALUES'
        " ('ev_oldd','wh_old',1,x'','', 'done', 1), ('ev_oldu','wh_old',1,x'','', 'unknown', 1)"
    )
    store.prune()
    check(
        'pruning drops old finished events but keeps unknown ones until they are resolved',
        store.get('ev_oldd') is None and store.get('ev_oldu') is not None,
    )
    check('the schema version is recorded', store.schema_version() == ws.SCHEMA_VERSION)


async def through_the_feature():
    await unknown_after_crash_and_owner_actions()
    await permissions_notices_and_event_log()
    await restart_legacy_and_pruning()


asyncio.run(through_the_feature())


# ---- Fixes from the independent review of M1 (P1, P2, P3 items) ----
def capped(limit):
    """Context helper: run a block with ws.DB_MAX_BYTES lowered, restoring it afterwards."""

    class Cap:
        def __enter__(self):
            self.saved = ws.DB_MAX_BYTES
            ws.DB_MAX_BYTES = limit

        def __exit__(self, *exc):
            ws.DB_MAX_BYTES = self.saved
            return False

    return Cap()


def review_store_fixes():
    # P1-1: the cap measures live data, so pruning or eviction frees room at once and the store
    # never locks up.
    cap_store = ws.Store(fresh_dir('wh-cap-') / 'e.sqlite3')
    with capped(2 * 1024 * 1024):
        payload = b'x' * 32 * 1024
        for number in range(40):
            cap_store.ingest(dict(HOOK, id=f'wh_c{number}'), payload, '', f'c{number}')
            admit(cap_store)
            finish_claimed(cap_store, 'W')
        status, _ = cap_store.ingest(dict(HOOK, id='wh_after'), payload, '', 'after')
        check(
            'P1-1: past the cap, finished events are evicted and a new event is still accepted',
            status == 202,
            cap_store.size_bytes(),
        )
        check('P1-1: the live size stays under the cap', cap_store.size_bytes() <= ws.DB_MAX_BYTES)
        # With only waiting events left and no room, the store refuses instead of dropping them.
        cap_store._db.execute("UPDATE events SET status='queued', next_at=1e12")
        refused = False
        try:
            for number in range(200):
                cap_store.ingest(dict(HOOK, id=f'wh_q{number}'), payload, '', f'q{number}')
        except ws.Busy:
            refused = True
        check(
            'P1-1: when only waiting events fill the store it refuses (503) instead of dropping them',
            refused and scalar(cap_store, "SELECT COUNT(*) FROM events WHERE status='queued'") > 40,
        )

    # P3-b: eviction keeps finished events whose notice has not gone out.
    evict_store = ws.Store(fresh_dir('wh-cap2-') / 'e.sqlite3')
    with capped(2 * 1024 * 1024):
        insert = (
            'INSERT INTO events(id, hook_id, received_at, body, body_sha, status, finished_at,'
            ' notified_at) VALUES(?,?,?,?,?, ?, 1, ?)'
        )
        for number in range(20):
            evict_store._db.execute(
                insert, (f'ev_un{number}', 'wh_u', number, b'x' * 40000, '', 'failed', 0)
            )
        for number in range(40):
            evict_store._db.execute(
                insert, (f'ev_ok{number}', 'wh_u', 100 + number, b'x' * 40000, '', 'done', 1)
            )
        evict_store.make_room()
        untold_left = scalar(
            evict_store, "SELECT COUNT(*) FROM events WHERE id LIKE 'ev_un%' AND length(body)>0"
        )
        check(
            'P3-b: eviction keeps every failed event the owner was not yet told about (with its body)',
            untold_left == 20,
        )

    # P3-c: a late heartbeat on an event nobody else took keeps the run alive.
    beat_store = ws.Store(fresh_dir('wh-hb-') / 'e.sqlite3')
    beat_event = beat_store.ingest(HOOK, b'x', '', 'hb')[1]['event_id']
    admit(beat_store)
    beat_row = beat_store.claim('W')
    beat_store.mark_dispatched(beat_event, beat_row['fence'])
    check(
        'P3-c: a late heartbeat on an event still ours renews it',
        beat_store.heartbeat(beat_event, beat_row['fence'], now=time.time() + ws.LEASE_S + 5),
    )
    # P3-e: finishing an attempt clears the notice mark, so an old mark cannot hide the new result.
    beat_store._db.execute('UPDATE events SET notified_at=123 WHERE id=?', (beat_event,))
    beat_store.finish(beat_event, beat_row['fence'], 'done', 'ok')
    check(
        'P3-e: finish resets notified_at, so the new result is notified',
        beat_store.get(beat_event)['notified_at'] == 0,
    )

    # P2-4: the database, -wal and -shm are private files.
    private_dir = fresh_dir('wh-perm-')
    saved_mask = os.umask(0o022)
    try:
        private_store = ws.Store(private_dir / 'e.sqlite3')
        private_store.ingest(HOOK, b'{"secret":"1"}', '', 'p')
        modes = {entry.name: oct(entry.stat().st_mode & 0o777) for entry in private_dir.iterdir()}
    finally:
        os.umask(saved_mask)
    check(
        'P2-4: database, -wal and -shm are all 0600',
        modes and all(mode == '0o600' for mode in modes.values()),
        modes,
    )

    # P3: recover() must not requeue forever an event that keeps dying before dispatch.
    loop_store = ws.Store(fresh_dir('wh-rec-') / 'e.sqlite3')
    looping = loop_store.ingest(HOOK, b'x', '', 'rec')[1]['event_id']
    admit(loop_store)
    start = time.time()
    for attempt in range(ws.MAX_AUTO_TRIES):
        loop_store.claim('W', now=start + attempt * 1000)
        loop_store.recover(now=start + attempt * 1000 + ws.LEASE_S + 1)
    check(
        'an event lost before dispatch MAX_AUTO_TRIES times ends dead, not in an endless loop',
        loop_store.get(looping)['status'] == 'dead',
    )
    retried, _ = loop_store.retry(looping)
    restarted = loop_store.claim('W', now=start + 99999)
    check(
        'an owner retry of a dead event starts again from try 1',
        retried and restarted and restarted['tries'] == 1,
    )

    # A stale lease cannot start the run, even before recover() looked at it.
    stale_event = loop_store.ingest(dict(HOOK, id='wh_stale'), b'x', '', 'st')[1]['event_id']
    admit(loop_store)
    stale_row = loop_store.claim('W')
    check(
        'mark_dispatched on an expired (not yet recovered) lease is refused',
        not loop_store.mark_dispatched(
            stale_event, stale_row['fence'], now=time.time() + ws.LEASE_S + 5
        ),
    )

    # Dedup keys outlive pruned events.
    loop_store._db.execute(
        "UPDATE events SET status='done', finished_at=1, received_at=1 WHERE id=?", (stale_event,)
    )
    loop_store.prune()
    check(
        'a key is still a duplicate after its event was pruned (keys are kept by age)',
        loop_store.get(stale_event) is None
        and loop_store.ingest(dict(HOOK, id='wh_stale'), b'x', '', 'st')[0] == 200,
    )


def fixed_clock(value):
    return lambda: value


async def review_feature_fixes():
    # Retry notice, head-of-line blocking, a lost wake-up, heartbeat errors, a failing notice.
    review_dir = fresh_dir('wh-rf-')
    delivered = []
    started = {}
    release = {'slow': asyncio.Event()}
    reply = {'v': ('', 'boom')}

    async def task_runner(brain, text, level):
        if '"slow"' in text:
            started['slow'] = time.monotonic()
            await release['slow'].wait()
            return 'slow done', ''
        if '"fast"' in text:
            started['fast'] = time.monotonic()
        return reply['v']

    async def no_workflow(*args, **kwargs):
        return '', '', False

    async def notifier(chat_id, text, viec=None, web='', brain='', dedup=''):
        delivered.append({'text': text, 'dedup': dedup})
        if 'DOWN' in text:
            return False, 'telegram down'
        return True, ''

    feature = wt.WebhookFeature(
        wt.WebhookDeps(
            state_dir=lambda: review_dir,
            run_task=task_runner,
            run_workflow=no_workflow,
            send=notifier,
            base_url=lambda _request: '',
        )
    )
    hook_a, token_a, _ = feature.create('/b', name='A', target='task', text='x', chat_id='web:1')
    hook_b, token_b, _ = feature.create('/b', name='B', target='task', text='x', chat_id='web:1')

    async def send_event(hook, token, body, key):
        return await feature.accept(hook['id'], token, body, 'application/json', key)

    # P1-2: the owner hears the result of a Retry (a new attempt with a new dedup key).
    _, failed = await send_event(hook_a, token_a, b'{"k":1}', 'r1')
    await feature.wait_idle()
    reply['v'] = ('order created #42', '')
    feature.store().retry(failed['run_id'])
    feature._kick()
    await feature.wait_idle()
    texts = [entry['text'] for entry in delivered]
    check(
        "P1-2: after a failed run and an owner Retry, the owner is told the retry's result",
        any('could not run' in text or 'chưa chạy được' in text for text in texts)
        and any('order created #42' in text for text in texts),
        texts,
    )
    check(
        'P1-2: the two notices carry different dedup keys',
        len({entry['dedup'] for entry in delivered}) == len(delivered),
    )

    # P2-1: one long run does not hold up another hook.
    clock_start = time.monotonic()
    await send_event(hook_a, token_a, b'{"slow":1}', 'slow')
    await asyncio.sleep(0.2)
    await send_event(hook_b, token_b, b'{"fast":1}', 'fast')
    for _ in range(50):
        if 'fast' in started:
            break
        await asyncio.sleep(0.02)
    check(
        "P2-1: hook B starts while hook A's long run is still going",
        'fast' in started and 'slow' in started and started['fast'] - clock_start < 1.0,
        started,
    )
    release['slow'].set()
    await feature.wait_idle()

    # P2-2: a kick arriving during an in-flight claim is not lost.
    real_claim = feature.store().claim
    claims = {'n': 0}

    def empty_then_real_claim(worker, now=None, avoid=None):
        claims['n'] += 1
        if claims['n'] == 1:
            time.sleep(0.4)
            return None  # the queue looks empty this time...
        return real_claim(worker, now, avoid)

    feature.store().claim = empty_then_real_claim
    feature._kick()
    await asyncio.sleep(0.1)  # ...and the event lands while that claim is running
    _, woken = await send_event(hook_b, token_b, b'{"k":"wake"}', 'wake')
    for _ in range(100):
        if feature.store().get(woken['run_id'])['status'] not in ('received', 'queued', 'running'):
            break
        await asyncio.sleep(0.02)
    feature.store().claim = real_claim
    check(
        'P2-2: an event accepted during an empty claim still runs at once (no 30 s wait for the sweep)',
        feature.store().get(woken['run_id'])['status'] == 'done',
    )

    # P2-3: one heartbeat error does not end lease keeping; the run's result is kept.
    real_heartbeat = feature.store().heartbeat
    beats = {'n': 0}

    def heartbeat_failing_once(event_id, fence, now=None):
        beats['n'] += 1
        if beats['n'] == 1:
            raise sqlite3.OperationalError('database is locked')
        return real_heartbeat(event_id, fence, now)

    feature.store().heartbeat = heartbeat_failing_once
    saved_interval = ws.HEARTBEAT_S
    ws.HEARTBEAT_S = 0.05
    release['slow'] = asyncio.Event()
    _, long_run = await send_event(hook_a, token_a, b'{"slow":2}', 'slow2')
    await asyncio.sleep(0.3)
    check('P2-3: the heartbeat goes on after a failed renewal', beats['n'] >= 2, beats)
    release['slow'].set()
    await feature.wait_idle()
    ws.HEARTBEAT_S = saved_interval
    feature.store().heartbeat = real_heartbeat
    check(
        'P2-3: and the long run finishes as done',
        feature.store().get(long_run['run_id'])['status'] == 'done',
    )

    # A notice the channel refuses waits in the durable outbox and is retried with a growing
    # delay (the clock is faked), at most NOTIFY_TRIES times.
    reply['v'] = ('DOWN result', '')
    _, refused = await send_event(hook_b, token_b, b'{"k":"down"}', 'down')
    await feature.wait_idle()
    base_time = time.time()
    for step in range(ws.NOTIFY_TRIES + 2):
        feature.clock = fixed_clock(base_time + 4000 * (step + 1))
        await feature.sweep()
    feature.clock = time.time
    down_attempts = sum(1 for entry in delivered if 'DOWN' in entry['text'])
    outbox = list(feature.store().notifications(event_id=refused['run_id']))
    check(
        'a notice the channel refused is tried again, but only NOTIFY_TRIES times, then kept as failed',
        down_attempts == ws.NOTIFY_TRIES and outbox and outbox[0]['status'] == 'failed',
        (down_attempts, outbox),
    )
    await feature.wait_idle()

    # The event detail keeps no worker host or pid.
    detail = feature.store().get(failed['run_id'])
    check(
        'event detail does not carry the worker host:pid',
        all('worker' not in attempt for attempt in detail['attempts']),
    )


async def review_fixes():
    review_store_fixes()
    await review_feature_fixes()


asyncio.run(review_fixes())

core_source = (SERVER / 'webhook_triggers.py').read_text(encoding='utf-8') + (
    SERVER / 'webhook_store.py'
).read_text(encoding='utf-8')
check(
    'no model is called by the webhook core (no engine imports)',
    not any(
        name in core_source
        for name in ('aux_engine', 'claude_cli', '_reply_policy_sandbox_engine', 'anthropic')
    ),
)

if failures:
    print(f'\nFAIL {len(failures)}: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_webhook_store_m1: all pass')
