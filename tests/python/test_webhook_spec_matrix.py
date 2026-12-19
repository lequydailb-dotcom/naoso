"""Walks the webhook spec row by row: the test matrix (§15) and the acceptance criteria (§16).

    python tests/run.py webhook_spec_matrix

The spec is webhook-event-platform. Each §15 row gets its own block below, and its checks carry the
row group in their label ("§15 <group>: ..."). Nothing is stubbed inside the feature: events go
through the real WebhookFeature and its router, and the last block drives the real host app behind
its login gate. What sits outside is faked: SQLite files in temp folders, an HTTP transport, the
plugins, the tool dispatcher and the model runners. Every real model path (reminder and workflow
runners, incident triage) is wired to raise, and paths that should not reach a model must leave the
model counter at zero. Crashes happen in child processes, which signal the parent through files;
the parent never fakes a crash by closing its own connection.

Some rows can only be closed with the owner's real data (POSCake payloads, a live Apps Script, a
real Systeme.io delivery). They are covered here with fakes and remain listed as open in
docs/webhook-platform/staging-pilot-pack.md.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import base64
import hashlib
import hmac
import json
import os
import random
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

STATE = Path(tempfile.mkdtemp(prefix='naota-wh-matrix-'))
os.environ['NAOTA_STATE_DIR'] = str(STATE)
# With this set, incident triage raises rather than starting a real engine.
os.environ['NAOTA_NO_REAL_JUDGE_ENGINE'] = '1'
# The pinned transport is only picked when no outgoing proxy is configured.
PROXY_VARS = ('HTTPS_PROXY', 'HTTP_PROXY', 'https_proxy', 'http_proxy', 'ALL_PROXY', 'all_proxy')
for proxy_var in PROXY_VARS:
    os.environ.pop(proxy_var, None)
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402
from fastapi import FastAPI  # noqa: E402
import webhook_actions as wa  # noqa: E402
import webhook_auth as wau  # noqa: E402
import webhook_rollback as rb  # noqa: E402
import webhook_rules as wr  # noqa: E402
import webhook_store as ws  # noqa: E402
import webhook_triggers as wt  # noqa: E402
import webhook_worker as ww  # noqa: E402

fails = []
JSON = 'application/json'
PUBLIC_IP = '93.184.216.34'


def check(label, passed, detail=''):
    mark = 'ok  ' if passed else 'FAIL'
    extra = f'  [{detail}]' if detail and not passed else ''
    print(f'{mark} {label}{extra}')
    if not passed:
        fails.append(label)


# ---- fakes for everything outside the feature; model paths count their calls ----
MODEL = {'calls': 0, 'answer': ('Đã xử lý.', ''), 'wf': ('ok', '', False)}
SENT = []
HITS = []
PLUGIN_JOBS = {}
TOOL_CALLS = []
INCIDENTS = []
HTTP = {'code': 200, 'by_host': {}}


async def fake_run_task(brain, text, level):
    MODEL['calls'] += 1
    if MODEL['answer'] == 'SLOW':
        await asyncio.sleep(30)
        return 'late', ''
    return MODEL['answer']


async def fake_run_workflow(brain, slug, text, level):
    MODEL['calls'] += 1
    return MODEL['wf']


async def fake_send(chat_id, text, viec=None, web='', brain='', dedup=''):
    kind = (viec or {}).get('status')
    SENT.append({'text': text, 'dedup': dedup, 'kind': kind})
    return True, ''


def record_request(req):
    """Transport for every outgoing call: log it, answer with the code set for its host."""
    HITS.append(
        {
            'host': req.url.host,
            'url': str(req.url),
            'headers': dict(req.headers),
            'body': req.content,
            'method': req.method,
        }
    )
    answer = HTTP['by_host'].get(req.url.host, HTTP['code'])
    if isinstance(answer, list):
        # A list plays its codes in turn and then repeats the last one.
        answer = answer[0] if len(answer) == 1 else answer.pop(0)
    return httpx.Response(answer, headers={'Retry-After': '0'})


def plugin_spec(handler, min_mode, schema=None, idempotent=True):
    return {
        'handler': handler,
        'ctx': None,
        'min_mode': min_mode,
        'schema': schema,
        'ai': False,
        'idempotent': idempotent,
    }


def order_received(env, ctx):
    """Jobs are keyed by delivery id (contract of §8.2), so a repeated delivery gets its old job."""
    job = PLUGIN_JOBS.setdefault(env['delivery_id'], f'job-{len(PLUGIN_JOBS) + 1}')
    if HTTP.get('plugin_fail'):
        return {'status': 'retryable_error', 'detail': 'zalo busy'}
    return {'status': 'accepted', 'ref': job, 'detail': 'scheduled in 15 minutes'}


def fake_plugins(brain, slug, name):
    if (brain, slug) != ('/b1', 'poscake-zalo'):
        return None
    if name == 'order_received':
        return plugin_spec(order_received, 'safe')
    if name == 'typed':
        order_id_schema = {'fields': {'fields.order_id': {'type': 'string', 'required': True}}}
        return plugin_spec(
            lambda env, ctx: {'status': 'completed'}, 'readonly', wr._v_schema(order_id_schema)
        )
    return None


async def fake_call_tool(brain, level, name, args):
    TOOL_CALLS.append({'brain': brain, 'level': level, 'name': name, 'args': args})
    return 'ok'


def make(state=None, **overrides):
    """A WebhookFeature on the fakes above; `state` picks its folder, `overrides` swap any dep."""
    deps = {
        'state_dir': lambda: state or STATE,
        'run_task': fake_run_task,
        'run_workflow': fake_run_workflow,
        'send': fake_send,
        'base_url': lambda _request: 'https://naota.example',
        'workflow_exists': lambda brain, slug: True,
        'incident_hook': lambda *args, **kwargs: INCIDENTS.append(args),
        'plugin_handler': fake_plugins,
        'http_transport': httpx.MockTransport(record_request),
        'resolve': lambda host: [PUBLIC_IP],
        'call_tool': fake_call_tool,
        'brain_exists': lambda brain: True,
    }
    deps.update(overrides)
    return wt.WebhookFeature(wt.WebhookDeps(**deps))


async def drain(f, rounds=15):
    """Fast-forward deliveries that wait for a later attempt, instead of really waiting minutes."""
    for _ in range(rounds):
        await f.wait_idle()
        db = f.store()._db
        pending = "SELECT 1 FROM events WHERE status IN ('queued','received')"
        if db.execute(pending).fetchone() is None:
            return
        db.execute("UPDATE deliveries SET next_at=0 WHERE status='retry'")
        db.execute("UPDATE events SET next_at=0 WHERE status IN ('queued','received')")
        f._kick()


# Child processes: the hook, token, body and key travel in MX_* variables, so the scripts are fixed.
CHILD_PRELUDE = """
import asyncio
import json
import os
from pathlib import Path

import webhook_triggers as wt

state = Path(os.environ['NAOTA_STATE_DIR'])
hook_id = os.environ['MX_HOOK']
token = os.environ['MX_TOKEN']
payload = os.environ['MX_BODY'].encode()
idem_key = os.environ['MX_KEY']


async def idle_model(*args, **kwargs):
    return 'ok', ''


async def quiet_send(*args, **kwargs):
    return True, ''


def deps(**extra):
    return wt.WebhookDeps(
        state_dir=lambda: state,
        run_task=idle_model,
        run_workflow=idle_model,
        send=quiet_send,
        base_url=lambda request: '',
        **extra,
    )
"""

ACCEPT_ONLY = (
    CHILD_PRELUDE
    + """
feature = wt.WebhookFeature(deps())


async def main():
    code, _reply = await feature.accept(hook_id, token, payload, 'application/json', idem_key)
    print('ACK', code, flush=True)


asyncio.run(main())
"""
)

ACCEPT_WITH_PLUGIN = (
    CHILD_PRELUDE
    + """
jobs_file = state / 'jobs.json'


def take_order(env, ctx):
    jobs = json.loads(jobs_file.read_text()) if jobs_file.exists() else {}
    job = jobs.setdefault(env['delivery_id'], 'job-%d' % (len(jobs) + 1))
    jobs_file.write_text(json.dumps(jobs))  # the job is committed here,
    (state / 'barrier').write_text('committed')  # and the parent can see that it was
    return {'status': 'accepted', 'ref': job}


def plugin(brain, slug, name):
    return {
        'handler': take_order, 'ctx': None, 'min_mode': 'safe',
        'schema': None, 'ai': False, 'idempotent': True,
    }


feature = wt.WebhookFeature(deps(plugin_handler=plugin))


async def main():
    code, reply = await feature.accept(hook_id, token, payload, 'application/json', idem_key)
    print('ACK', code, reply['event_id'], flush=True)
    await feature.wait_idle()


asyncio.run(main())
"""
)


def run_child(script, state, crash_at, hook, token, body, key):
    env = dict(
        os.environ,
        NAOTA_STATE_DIR=str(state),
        PYTHONPATH=str(SERVER),
        NAOTA_WH_CRASH_AT=crash_at,
        MX_HOOK=hook['id'],
        MX_TOKEN=token,
        MX_BODY=body,
        MX_KEY=key,
    )
    argv = [sys.executable, '-c', script]
    return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=120)


def release_store(f):
    """Close the feature's SQLite handle so another process (or feature) can own the folder."""
    f.store().close()
    f._store = None


ORDER = {
    'shop_id': 7,
    'id': 1001,
    'status': 1,
    'bill_full_name': 'Nguyễn Lan',
    'bill_phone_number': '0912345678',
    'items': [{'name': 'Nước mắm'}, {'name': 'Gói TRỢ LÝ AI NAOTA 12 tháng'}],
}
PAID_STATUS = {'path': 'status', 'op': 'eq', 'value': 1}
HAS_PRODUCT = {
    'path': 'items[*].name',
    'op': 'contains',
    'value': 'TRỢ LÝ AI NAOTA',
    'quantifier': 'any',
    'case_sensitive': False,
    'reason': 'product_not_found',
}
SPEC_RULES = {
    'filter': {'all': [PAID_STATUS, HAS_PRODUCT]},
    'dedup': {
        'policy_version': 1,
        'business_paths': ['shop_id', 'id', 'status'],
        'ttl_s': 604800,
        'missing': 'quarantine',
    },
    'correlation': 'id',
}
SCRIPT = 'https://script.google.com/macros/s/AKfycbx_MATRIX_DEPLOYMENT_1/exec'
TO_SHEET = {
    'id': 'to_apps_script',
    'type': 'http_forward',
    'url': SCRIPT,
    'body_mode': 'raw',
    'redirect_profile': 'google_apps_script',
    'retry_safety': 'manual_on_ambiguous',
    'delivery_ref': 'query',
}
TO_ZALO = {
    'id': 'to_poscake_zalo',
    'type': 'plugin',
    'plugin': 'poscake-zalo',
    'handler': 'order_received',
}
POSCAKE_ACTIONS = [TO_SHEET, TO_ZALO]


def next_digest(minute):
    """The coming digest slot (DIGEST_HOUR:minute local): today if it is still ahead, else tomorrow.
    A plain "tomorrow at 08:xx" would sit over a day past the events on a run before 08:00."""
    clock = wt._local(time.time())
    slot = clock.replace(hour=ww.DIGEST_HOUR, minute=minute, second=0, microsecond=0).timestamp()
    if slot <= time.time():
        slot += 86400
    return slot


def body_of(payload):
    return json.dumps(payload, ensure_ascii=False).encode()


def temp_state(tag):
    return Path(tempfile.mkdtemp(prefix=f'mx-{tag}-'))


def task_hook(f, name, text='x', **opts):
    """A hook whose single job is an AI task (the legacy shape)."""
    return f.create('/b1', name=name, target='task', text=text, **opts)


def action_hook(f, name, actions, level='full', brain='/b1', **opts):
    """A hook that only runs the given actions (no AI task)."""
    return f.create(brain, name=name, target='', text='', level=level, actions=actions, **opts)


def http_action(action_id, url, **extra):
    return dict({'id': action_id, 'kind': 'http', 'url': url}, **extra)


async def push(f, hook, token, body=b'{}', key='', ctype=JSON, **kwargs):
    return await f.accept(hook['id'], token, body, ctype, key, **kwargs)


def event(st, ref):
    """Look an event up by its id or by the reply that accept() gave for it."""
    return st.get(ref['event_id'] if isinstance(ref, dict) else ref)


def branch_states(ev):
    return {branch['action_id']: branch['status'] for branch in ev['branches']}


def hits_to(host):
    return sum(1 for hit in HITS if hit['host'] == host)


def asgi_client(f):
    app = FastAPI()
    app.include_router(f.router)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t')


def key_kept(st, idem_key):
    sql = 'SELECT 1 FROM dedup WHERE idem_key=?'
    return st._db.execute(sql, ('h:' + idem_key,)).fetchone() is not None


def mac_hex(key, msg):
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def stripe_header(stamp, *signatures):
    return {'stripe-signature': f't={stamp},' + ','.join(f'v1={s}' for s in signatures)}


# ================================================================================================
async def matrix():
    f = make()
    st = f.store()

    # ---- §15 Lưu bền: the worker dies between the commit and the 202 ----
    durable_dir = temp_state('durable')
    first = make(durable_dir)
    hook_a, token_a, _ = task_hook(first, 'Bền')
    release_store(first)
    proc = run_child(ACCEPT_ONLY, durable_dir, 'after_commit', hook_a, token_a, '{"o": 1}', 'dur-1')
    reborn = make(durable_dir)
    rows = reborn.store()._db.execute('SELECT id, status FROM events').fetchall()
    again_code, again = await push(reborn, hook_a, token_a, b'{"o": 1}', 'dur-1')
    await reborn.wait_idle()
    check(
        '§15 Lưu bền: a death after commit but before the 202 loses nothing; the retry from the '
        'sender lands on that same event',
        (proc.returncode, 'ACK' in proc.stdout, len(rows), again_code) == (77, False, 1, 200)
        and again['event_id'] == rows[0][0]
        and event(reborn.store(), rows[0][0])['status'] == 'done',
        (proc.returncode, rows, again),
    )

    # ---- §15 Lưu bền: the worker dies before the commit; the disk is full ----
    early_dir = temp_state('durable2')
    early = make(early_dir)
    hook_b, token_b, _ = task_hook(early, 'Trước commit')
    release_store(early)
    proc = run_child(ACCEPT_ONLY, early_dir, 'before_commit', hook_b, token_b, '{"o": 1}', 'dur-1')
    raw_db = sqlite3.connect(str(early_dir / 'webhook_events.sqlite3'))
    stored_events = raw_db.execute('SELECT COUNT(*) FROM events').fetchone()[0]
    stored_keys = raw_db.execute('SELECT COUNT(*) FROM dedup').fetchone()[0]
    raw_db.close()
    check(
        '§15 Lưu bền: a death before the commit leaves no 202, no event and no delivery key behind',
        proc.returncode == 77
        and 'ACK' not in proc.stdout
        and (stored_events, stored_keys) == (0, 0),
        (proc.returncode, stored_events, stored_keys),
    )
    saved_reserve = ws.DISK_RESERVE
    ws.DISK_RESERVE = 1 << 62
    try:
        hook_full, token_full, _ = task_hook(f, 'Đầy')
        full_code, full_reply = await push(f, hook_full, token_full, key='full-1')
    finally:
        ws.DISK_RESERVE = saved_reserve
    check(
        '§15 Lưu bền: with the disk reserve hit the answer is 503 store_full plus Retry-After, and '
        'neither an event nor a key stays',
        full_code == 503
        and full_reply['code'] == 'store_full'
        and full_reply['retry_after']
        and not key_kept(st, 'full-1'),
    )

    # ---- §15 Phục hồi: restart over pending, retry_wait and running; one worker per delivery ----
    recover_dir = temp_state('recover')
    before = make(recover_dir)
    crm = http_action('crm', 'https://crm.example/a', retry_safety='idempotent')
    sheet = http_action('sheet', 'https://sheet.example/a')
    hook_r, token_r, _ = before.create(
        '/b1', name='Phục hồi', target='', text='', level='full', actions=[crm, sheet]
    )
    ids = []
    for n in range(3):
        (_, reply), _ = await asyncio.gather(
            push(before, hook_r, token_r, key=f'rc{n}'), asyncio.sleep(0)
        )
        ids.append(reply['event_id'])
    await before.wait_idle()
    # Rewind the three events to what a crash leaves: pending, waiting to retry, and dispatched
    # with an expired lease.
    now = time.time()
    rewind = [
        ("UPDATE events SET status='queued', next_at=0, finished_at=0 WHERE id=?", (ids[0],)),
        (
            "UPDATE deliveries SET status='pending', dispatched_at=0, tries=0 WHERE event_id=?",
            (ids[0],),
        ),
        ("UPDATE events SET status='queued', next_at=0, finished_at=0 WHERE id=?", (ids[1],)),
        ("UPDATE deliveries SET status='retry', next_at=0, tries=1 WHERE event_id=?", (ids[1],)),
        (
            "UPDATE events SET status='running', lease_until=?, dispatched_at=?, finished_at=0 "
            'WHERE id=?',
            (now - 1, now - 5, ids[2]),
        ),
        (
            "UPDATE deliveries SET status='running', dispatched_at=? WHERE event_id=?",
            (now - 5, ids[2]),
        ),
        ("UPDATE deliveries SET safe=1 WHERE event_id=? AND action_id='crm'", (ids[2],)),
    ]
    for sql, params in rewind:
        before.store()._db.execute(sql, params)
    before.store().close()
    HITS.clear()
    worker_a, worker_b = make(recover_dir), make(recover_dir)
    await asyncio.gather(worker_a.sweep(), worker_b.sweep())
    await asyncio.gather(worker_a.wait_idle(), worker_b.wait_idle())
    recovered = worker_a.store()
    calls_by_host = {}
    for hit in HITS:
        calls_by_host[hit['host']] = calls_by_host.get(hit['host'], 0) + 1
    lost_lease = recovered.get(ids[2])
    check(
        '§15 Phục hồi: after a restart the pending and the retry_wait events each run once; an '
        'expired running delivery is sent again only if retry-safe (crm) and is unknown otherwise '
        '(sheet); the two workers never doubled a delivery',
        [recovered.get(i)['status'] for i in ids[:2]] == ['done', 'done']
        and branch_states(lost_lease) == {'crm': 'completed', 'sheet': 'unknown'}
        and (calls_by_host.get('crm.example'), calls_by_host.get('sheet.example')) == (3, 2),
        (calls_by_host, lost_lease['branches']),
    )

    # ---- §15 Chống trùng: a 429, then the same key once the limit has passed ----
    hook_q, token_q, _ = task_hook(f, '429', limits={'per_minute': 1})
    code_1, _ = await push(f, hook_q, token_q, key='first')
    code_2, _ = await push(f, hook_q, token_q, b'{"o":2}', 'k-429')
    st._db.execute('UPDATE events SET received_at=received_at-120 WHERE hook_id=?', (hook_q['id'],))
    code_3, reply_3 = await push(f, hook_q, token_q, b'{"o":2}', 'k-429')
    await f.wait_idle()
    check(
        '§15 Chống trùng: the old 429 bug: once the limit clears, the retry is a real new receipt '
        '(202) and not taken for a duplicate',
        (code_1, code_2, code_3) == (202, 429, 202) and event(st, reply_3)['status'] == 'done',
        (code_2, code_3, reply_3),
    )

    # ---- §15 Chống trùng: ten requests at once that share one event id ----
    hook_c, token_c, _ = action_hook(f, 'Đồng thời', POSCAKE_ACTIONS[1:])
    burst = await asyncio.gather(*(push(f, hook_c, token_c, key='same-id') for _ in range(10)))
    await f.wait_idle()
    winner = next(reply['event_id'] for code, reply in burst if code == 202)
    delivery_count = 'SELECT COUNT(*) FROM deliveries WHERE event_id=?'
    check(
        '§15 Chống trùng: ten simultaneous requests sharing an event id make one event with one set '
        'of deliveries',
        sorted(code for code, _ in burst) == [200] * 9 + [202]
        and len({reply['event_id'] for _, reply in burst}) == 1
        and st._db.execute(delivery_count, (winner,)).fetchone()[0] == 1,
    )

    # ---- §15 Chống trùng: typed composite key, missing part, TTL, other hook, other status ----
    keyed = task_hook(f, 'Khoá', rules=SPEC_RULES)
    keyed_twin = task_hook(f, 'Khoá 2', rules=SPEC_RULES)

    async def send_order(hook_pair, order, key):
        _, reply = await push(f, hook_pair[0], hook_pair[1], body_of(order), key)
        await f.wait_idle()
        return event(st, reply)

    no_id = {name: value for name, value in ORDER.items() if name != 'id'}
    outcome = {
        'first': await send_order(keyed, ORDER, 'o1'),
        'resend': await send_order(keyed, dict(ORDER, note='resend'), 'o2'),
        'twin': await send_order(keyed_twin, ORDER, 'o3'),
        'status2': await send_order(keyed, dict(ORDER, status=2, items=ORDER['items']), 'o4'),
        'no_id': await send_order(keyed, no_id, 'o5'),
        'text_shop': await send_order(keyed, dict(ORDER, shop_id='7'), 'o6'),
    }
    seen = {name: ev['status'] for name, ev in outcome.items()}
    check(
        '§15 Chống trùng: one (shop, order, status) twice on a hook is a duplicate but not across '
        'hooks; a key with a part missing goes to quarantine; the text "7" differs from 7',
        (seen['first'], seen['resend'], seen['twin'], seen['text_shop'])
        == ('done', 'duplicate', 'done', 'done')
        and outcome['no_id']['state'] == 'quarantined'
        and outcome['no_id']['reasons'] == ['missing_key_field'],
        (seen['first'], seen['resend'], seen['twin'], outcome['no_id']['state'], seen['text_shop']),
    )
    check(
        '§15 Chống trùng: a new status of one order makes a new key, yet the spec filter (status 1) '
        'drops it',
        seen['status2'] == 'filtered' and outcome['status2']['reasons'] == ['status_mismatch'],
    )
    versioned = task_hook(
        f,
        'Phiên bản',
        rules={'dedup': {'business_paths': ['id', 'status', 'version'], 'ttl_s': 600}},
    )
    by_version = [
        await send_order(versioned, dict(ORDER, version=1), 'v1'),
        await send_order(versioned, dict(ORDER, version=2), 'v2'),
    ]
    st._db.execute(
        'UPDATE biz_keys SET expires_at=? WHERE hook_id=?', (time.time() - 1, versioned[0]['id'])
    )
    by_version.append(await send_order(versioned, dict(ORDER, version=2), 'v3'))
    check(
        '§15 Chống trùng: an honest update with an unchanged status runs when the key includes the '
        'source version, and the same key runs again once its TTL is over',
        [ev['status'] for ev in by_version] == ['done'] * 3,
    )

    # ---- §15 Filter: number vs text, items, empty list, null/missing, Unicode, deep JSON ----
    filtered = task_hook(f, 'Lọc', rules={'filter': SPEC_RULES['filter']})
    MODEL['calls'] = 0
    no_status = {name: value for name, value in ORDER.items() if name != 'status'}
    filter_cases = [
        ('match', ORDER, 'done'),
        ('string status', dict(ORDER, status='1'), 'filtered'),
        ('no item', dict(ORDER, items=[{'name': 'Nước mắm'}]), 'filtered'),
        ('empty array', dict(ORDER, items=[]), 'filtered'),
        ('null status', dict(ORDER, status=None), 'filtered'),
        ('missing status', no_status, 'filtered'),
        ('unicode case', dict(ORDER, items=[{'name': 'trợ lý ai naota'}]), 'done'),
    ]
    got = {}
    for label, order, _ in filter_cases:
        got[label] = (await send_order(filtered, order, '')).get('status')
    nested = b'{"status": 1, "x": ' + b'[' * 70 + b']' * 70 + b'}'
    _, deep_reply = await push(f, filtered[0], filtered[1], nested)
    await f.wait_idle()
    check(
        '§15 Filter: number against text status, item found or not, empty list, null and absent '
        'field, case folded Unicode, JSON nested past 64 levels',
        got == {label: want for label, _, want in filter_cases}
        and event(st, deep_reply)['state'] == 'quarantined',
        got,
    )
    check(
        '§16.2: payloads that do not match cost no model call (only the 2 matching orders ran one)',
        MODEL['calls'] == 2,
        MODEL['calls'],
    )

    # ---- §15 Filter: a broken rule never matches everything; skipped events start nothing ----
    _, _, save_error = task_hook(
        f, 'Sai', rules={'filter': {'path': 'items[*].name', 'op': 'contains', 'value': 'x'}}
    )
    extra_actions = [
        {'id': 'tool', 'kind': 'tool', 'tool': 'zalo_send_message', 'approve': False},
        {'id': 'ai', 'kind': 'ai'},
    ]
    hook_arr, token_arr, arr_error = task_hook(
        f,
        'Mảng',
        level='full',
        rules={'filter': {'path': 'tags', 'op': 'contains', 'value': 'vip'}},
        actions=POSCAKE_ACTIONS + extra_actions,
    )
    MODEL['calls'] = 0
    HITS.clear()
    TOOL_CALLS.clear()
    jobs_before = len(PLUGIN_JOBS)
    assert hook_arr, arr_error
    _, as_list = await push(f, hook_arr, token_arr, body_of({'tags': ['vip']}))
    _, as_text = await push(f, hook_arr, token_arr, body_of({'tags': 'regular'}))
    await f.wait_idle()
    check(
        '§15 Filter: saving a broken rule is refused; a rule that cannot apply at run time '
        'quarantines instead of matching all; ignored or quarantined events start no AI, tool, '
        'plugin or HTTP call',
        'quantifier' in save_error
        and (event(st, as_list)['state'], event(st, as_text)['state']) == ('quarantined', 'ignored')
        and (MODEL['calls'], len(HITS), len(TOOL_CALLS)) == (0, 0, 0)
        and len(PLUGIN_JOBS) == jobs_before,
        (save_error, event(st, as_list)['state']),
    )

    # ---- §15 Nhận body: stream past the cap, lying or absent Content-Length, raw bytes, forms ----
    cl = asgi_client(f)
    hook_body, token_body, _ = action_hook(
        f,
        'Body',
        [http_action('raw', 'https://raw.example/in', body='raw')],
        limits={'body_kb': 4},
    )
    door = f"/hooks/{hook_body['id']}"
    bearer = {'Authorization': f'Bearer {token_body}'}

    def with_bearer(**more):
        return dict(bearer, **more)

    async def kilobytes(count):
        for _ in range(count):
            yield b'x' * 1024

    too_long = await cl.post(door, content=kilobytes(8), headers=bearer)
    lying = await cl.post(
        door, content=b'x' * 8000, headers=with_bearer(**{'content-length': '10'})
    )
    unsized = await cl.post(
        door, content=kilobytes(2), headers=with_bearer(**{'content-type': 'text/plain'})
    )
    latin = 'Lan đã mua'.encode('latin-1', 'replace') + b'\xff'
    as_latin = await cl.post(
        door, content=latin, headers=with_bearer(**{'content-type': 'text/plain'})
    )
    form_body = b'name=Lan&phone=0912'
    form_type = {'content-type': 'application/x-www-form-urlencoded'}
    as_form = await cl.post(door, content=form_body, headers=with_bearer(**form_type))
    HITS.clear()
    await f.wait_idle()
    raw_bodies = [hit['body'] for hit in HITS if hit['host'] == 'raw.example']
    check(
        '§15 Nhận body: a stream longer than the cap is stopped there (413), a false Content-Length '
        'does not sneak past it, and a missing one is accepted',
        too_long.status_code == 413
        and lying.status_code in (400, 413)
        and unsized.status_code == 202,
        (too_long.status_code, lying.status_code, unsized.status_code),
    )
    check(
        '§15 Nhận body: bytes that are not UTF-8 and an old style form are kept as they came and '
        'forwarded unchanged',
        (as_latin.status_code, as_form.status_code) == (202, 202)
        and bytes(st.get(as_latin.json()['event_id'], True)['body']) == latin
        and latin in raw_bodies
        and form_body in raw_bodies,
        [b[:20] for b in raw_bodies],
    )

    # ---- §15 Xác thực: bad or missing header, one byte off, rotation, stale stamp, compare ----
    secret = 'gh-matrix-secret-1'
    hook_gh, token_gh, _ = task_hook(f, 'GitHub', verify={'provider': 'github', 'secret': secret})
    payload = b'{"zen":"ok"}'
    signed = 'sha256=' + mac_hex(secret.encode(), payload)
    off_by_one = signed[:-1] + ('1' if signed[-1] == '0' else '0')

    async def github(headers):
        return await push(f, hook_gh, token_gh, payload, headers=headers)

    def gh_headers(signature, delivery):
        return {'x-hub-signature-256': signature, 'x-github-delivery': delivery}

    no_header, _ = await github({})
    wrong_byte, _ = await github({'x-hub-signature-256': off_by_one})
    fresh_code, fresh_reply = await github(gh_headers(signed, 'gd-1'))
    f.update(
        hook_gh['id'],
        {'verify': {'provider': 'github', 'secret': 'gh-matrix-secret-2', 'overlap_h': 1}},
    )
    overlap_code, overlap_reply = await github(gh_headers(signed, 'gd-2'))
    saved = f._find_hook(hook_gh['id'])
    expired_verify = dict(saved['verify'], previous_until=time.time() - 1)
    new_config = dict(st._config_of(saved), verify=expired_verify)
    st._db.execute('UPDATE hooks SET config=? WHERE id=?', (json.dumps(new_config), hook_gh['id']))
    stale_code, _ = await github(gh_headers(signed, 'gd-3'))
    rotated = 'sha256=' + mac_hex(b'gh-matrix-secret-2', payload)
    current_code, current_reply = await github(gh_headers(rotated, 'gd-4'))
    await f.wait_idle()
    auth_source = (SERVER / 'webhook_auth.py').read_text(encoding='utf-8')
    answered = (no_header, wrong_byte, fresh_code, overlap_code, stale_code, current_code)
    check(
        '§15 Xác thực: no header, or a signature off by one byte, is 401; after a rotation the old '
        'key works only within its overlap, and the event notes which key it matched',
        answered == (401, 401, 202, 202, 401, 202)
        and event(st, overlap_reply)['key_version'] == 'previous'
        and event(st, current_reply)['key_version'] == 'current'
        and event(st, fresh_reply)['verified_at'] > 0,
        answered,
    )
    hour_ago = str(int(time.time()) - 3600)
    stripe_body = b'{"id":"evt_m1","type":"invoice.paid"}'
    old_sig = mac_hex(b'whsec_matrix', hour_ago.encode() + b'.' + stripe_body)
    stale_ok = wau.verify(
        {'provider': 'stripe'}, 'whsec_matrix', stripe_header(hour_ago, old_sig), stripe_body
    )[0]
    check(
        '§15 Xác thực: a Stripe stamp an hour old is refused, and the code compares in constant '
        'time (hmac.compare_digest)',
        not stale_ok and 'hmac.compare_digest' in auth_source and '== got' not in auth_source,
    )

    # ---- §15 Provider: each vendor's signature shape ----
    shopify = base64.b64encode(hmac.new(b'shp', b'raw body', hashlib.sha256).digest()).decode()
    stamp = str(int(time.time()))
    stripe_sig = mac_hex(b'whsec_matrix', stamp.encode() + b'.' + stripe_body)
    systeme_body = '{"n": "Trợ lý", "u": "https://a/b"}'.encode()
    forms = wau.systeme_forms(systeme_body)
    github_hex = mac_hex(b'k' * 8, b'x')
    vendor_cases = [
        ('github', 'k' * 8, {'x-hub-signature-256': 'sha256=' + github_hex}, b'x', True),
        ('github', 'k' * 8, {'x-hub-signature-256': github_hex}, b'x', False),
        ('shopify', 'shp', {'x-shopify-hmac-sha256': shopify}, b'raw body', True),
        ('shopify', 'shp', {'x-shopify-hmac-sha256': shopify}, b'raw body ', False),
        ('stripe', 'whsec_matrix', stripe_header(stamp, '00', stripe_sig), stripe_body, True),
    ]
    vendor_ok = all(
        bool(wau.verify({'provider': vendor}, key, headers, raw)[0]) is expected
        for vendor, key, headers, raw, expected in vendor_cases
    )
    systeme_header = {'x-webhook-signature': mac_hex(b'sys', forms['php_default'])}
    matched_form = wau.verify_ex({'provider': 'systeme_io'}, 'sys', systeme_header, systeme_body)[3]
    check(
        '§15 Provider: GitHub hex behind sha256=, Shopify base64 of the raw body, Stripe with more '
        'than one v1, Systeme.io escaping of Unicode and slashes (with the matching form noted)',
        vendor_ok
        and matched_form == 'php_default'
        and b'\\u1ee3' in forms['php_default']
        and b'\\/' in forms['php_default'],
    )

    # ---- §15 Chuyển tiếp: bytes untouched, no cookie or token passed on, private targets ----
    hook_fw, token_fw, _ = action_hook(
        f, 'Chuyển', [http_action('fw', 'https://fw.example/in', body='raw')]
    )
    HITS.clear()
    forwarded = '{"a": "Trợ lý", "b":[1,2]}'.encode()
    sent_with = {
        'Authorization': f'Bearer {token_fw}',
        'Cookie': 'session=OWNER',
        'content-type': 'application/json; charset=utf-8',
    }
    fw_reply = await cl.post(f"/hooks/{hook_fw['id']}", content=forwarded, headers=sent_with)
    await f.wait_idle()
    fw_hit = next(hit for hit in HITS if hit['host'] == 'fw.example')
    fw_headers = fw_hit['headers']
    check(
        '§15 Chuyển tiếp: the raw bytes and their content type go out as received; the cookie and '
        "the sender's token stay behind",
        fw_reply.status_code == 202
        and fw_hit['body'] == forwarded
        and fw_headers['content-type'].startswith('application/json')
        and 'cookie' not in fw_headers
        and token_fw not in json.dumps(fw_headers)
        and fw_headers['x-naota-event-id'] == fw_reply.json()['event_id'],
        fw_headers,
    )
    rebind = wa.validate([http_action('x', 'https://rebind.example/h')])[0]
    ctx = {
        'event_id': 'ev_m',
        'hook_id': 'wh_m',
        'action_id': 'x',
        'received_at': 1.0,
        'delivery_id': 'dlv_m',
        'fields': {},
        'payload': {},
        'body': b'{}',
        'content_type': JSON,
    }
    lookups = iter([[PUBLIC_IP], ['127.0.0.1']])
    rebound = await wa.run_http(rebind, ctx, None, lambda host: next(lookups))
    metadata = await wa.run_http(
        rebind, ctx, httpx.MockTransport(record_request), lambda host: ['169.254.169.254']
    )
    HITS.clear()
    to_private = httpx.MockTransport(
        lambda req: httpx.Response(302, headers={'Location': 'http://10.0.0.1/admin'})
    )
    redirected = await wa.run_http(rebind, ctx, to_private, lambda host: [PUBLIC_IP])

    def dns_down(host):
        raise OSError('temporary failure in name resolution')

    no_dns = await wa.run_http(rebind, ctx, httpx.MockTransport(record_request), dns_down)
    check(
        '§8: a name that cannot be resolved (DNS down) is retried with nothing sent; a private '
        'address is still refused',
        no_dns.status == 'retry' and not no_dns.maybe_acted and metadata.status == 'failed',
        no_dns,
    )
    check(
        '§15 Chuyển tiếp: DNS rebinding (public for the check, private for the connect) goes '
        'nowhere; the metadata address is refused; a redirect into a private range is not followed',
        (rebound.status, metadata.status, redirected.status) == ('failed', 'failed', 'unknown')
        and 'private' in rebound.detail
        and not HITS,
        (rebound, metadata, redirected),
    )

    # ---- §15 Apps Script: the redirect dance of a Google web app ----
    script_mode = {'mode': 'ok'}
    sheet_rows = {}

    def apps_script(req):
        query = dict(httpx.QueryParams(req.url.query))
        if req.url.host != 'script.google.com':
            # The echo page the redirect points at.
            if query.get('lose'):
                raise httpx.ReadTimeout('receipt lost')
            if script_mode['mode'] == 'html':
                return httpx.Response(200, text='<html>Lỗi: TypeError in doPost</html>')
            if script_mode['mode'] == 'refuse':
                return httpx.Response(200, json={'ok': False, 'error': 'sheet locked'})
            receipt = {
                'ok': True,
                'delivery_id': query.get('d'),
                'duplicate': query.get('k') == 'dup',
            }
            return httpx.Response(200, json=receipt)
        delivery = query.get('naota_delivery')
        repeat = delivery in sheet_rows
        sheet_rows.setdefault(delivery, len(sheet_rows) + 1)
        flag = 'dup' if repeat else 'new'
        echo = f'https://script.googleusercontent.com/macros/echo?k={flag}&d={delivery}'
        if script_mode['mode'] == 'lose' and not repeat:
            return httpx.Response(302, headers={'Location': echo + '&lose=1'})
        if script_mode['mode'] == 'login':
            login = 'https://accounts.google.com/ServiceLogin?continue=x'
            return httpx.Response(302, headers={'Location': login})
        return httpx.Response(302, headers={'Location': echo})

    fg = make(http_transport=httpx.MockTransport(apps_script))
    hook_gas, token_gas, _ = action_hook(fg, 'Sheet', POSCAKE_ACTIONS[:1])
    per_mode = {}
    for mode in ('ok', 'login', 'refuse', 'lose', 'html'):
        script_mode['mode'] = mode
        _, reply = await push(fg, hook_gas, token_gas, body_of(ORDER))
        await fg.wait_idle()
        per_mode[mode] = (event(fg.store(), reply)['branches'][0], reply['event_id'])
    script_mode['mode'] = 'ok'
    lost_event = per_mode['lose'][1]
    rows_before = len(sheet_rows)
    retried, _ = fg.store().retry(lost_event)
    fg._kick()
    await fg.wait_idle()
    after_retry = fg.store().get(lost_event)['branches'][0]
    seen_modes = {mode: pair[0]['status'] for mode, pair in per_mode.items()}
    check(
        '§15 Apps Script: a proper redirect with a receipt is a success; the Google sign-in page '
        'blocks; 200 carrying ok:false is dead; a POST that ran and lost its receipt, or whose echo '
        'is no receipt, is unknown and is not sent again on its own',
        seen_modes
        == {
            'ok': 'completed',
            'login': 'blocked',
            'refuse': 'failed',
            'lose': 'unknown',
            'html': 'unknown',
        }
        and 'sheet locked' in per_mode['refuse'][0]['detail'],
        seen_modes,
    )
    check(
        "§15 Apps Script: the owner's retry carries the old delivery id (in the query, where doPost "
        'can read it) and the script reports a duplicate, so no second row is written',
        retried
        and after_retry['status'] == 'completed'
        and 'had it already' in after_retry['detail']
        and len(sheet_rows) == rows_before == 5,
        (after_retry, sheet_rows),
    )

    # ---- §15 Retry: fixed RNG and clock; 1/5/30 min, jitter, Retry-After, unknown not resent ----
    fq = make()
    fq.rng = random.Random(7)
    plain = {'retry': {}}
    base = 1_000_000.0
    waits = [fq._backoff(attempt, plain, 0, 0, base) - base for attempt in (1, 2, 3)]
    windows = [(48, 72), (240, 360), (1440, 2160)]
    check(
        '§15 Retry: waits of 1, 5 and 30 minutes, each within 20 % jitter (seeded RNG), and no '
        'fifth call (4 in total)',
        all(low <= wait <= high for wait, (low, high) in zip(waits, windows))
        and fq._backoff(4, plain, 0, 0, base) == 0,
        waits,
    )
    fq.rng = random.Random(1)
    steady = {'retry': {'jitter_ratio': 0}}
    no_hint = fq._backoff(1, steady, 0, 0, base) - base
    with_hint = fq._backoff(1, steady, 900, 0, base) - base
    past_deadline = fq._backoff(1, steady, 900, base + 600, base)
    check(
        '§15 Retry: a valid Retry-After lengthens the wait, but never beyond the delivery deadline',
        (no_hint, with_hint, past_deadline) == (60, 900, 0),
        (no_hint, with_hint, past_deadline),
    )
    HTTP['by_host']['amb.example'] = 504
    hook_amb, token_amb, _ = action_hook(f, 'Mơ hồ', [http_action('x', 'https://amb.example/h')])
    HITS.clear()
    _, reply = await push(f, hook_amb, token_amb)
    await drain(f)
    check(
        '§15 Retry: a 5xx from a receiver that never said it was idempotent is unknown and is NOT '
        'repeated automatically',
        event(st, reply)['branches'][0]['status'] == 'unknown' and hits_to('amb.example') == 1,
    )
    HTTP['by_host']['busy.example'] = 429
    hook_busy, token_busy, _ = action_hook(f, 'Bận', [http_action('x', 'https://busy.example/h')])
    HITS.clear()
    _, reply = await push(f, hook_busy, token_busy)
    await drain(f)
    busy = event(st, reply)['branches'][0]
    check(
        '§15 Retry: a receiver stuck on 429 is called 4 times in all and then the delivery is dead',
        (busy['status'], busy['tries'], hits_to('busy.example')) == ('failed', 4, 4),
        busy,
    )

    # ---- §15 Fan-out: forward done, plugin failed: the retry only touches the plugin ----
    HTTP['plugin_fail'] = True
    hook_fan, token_fan, _ = action_hook(
        f, 'Hai nhánh', [http_action('fw', 'https://fo.example/h'), POSCAKE_ACTIONS[1]]
    )
    HITS.clear()
    _, fan_reply = await push(f, hook_fan, token_fan, body_of(ORDER))
    await f.wait_idle()
    halfway = branch_states(event(st, fan_reply))
    HTTP['plugin_fail'] = False
    await drain(f)
    settled = branch_states(event(st, fan_reply))
    check(
        '§15 Fan-out: with the forward done and the plugin failed, only the plugin is tried again '
        'and the forward is not repeated',
        halfway == {'fw': 'completed', 'to_poscake_zalo': 'retry'}
        and settled == {'fw': 'completed', 'to_poscake_zalo': 'accepted'}
        and hits_to('fo.example') == 1,
        (halfway, settled),
    )

    # ---- §15 Plugin: job committed, crash before the receipt: same delivery, same job ----
    plugin_dir = temp_state('plugin')
    fp = make(plugin_dir)
    hook_pl, token_pl, _ = action_hook(fp, 'Plugin', [POSCAKE_ACTIONS[1]])
    release_store(fp)
    jobs_file = plugin_dir / 'jobs.json'
    proc = run_child(
        ACCEPT_WITH_PLUGIN, plugin_dir, 'after_dispatch', hook_pl, token_pl, '{}', 'pj'
    )
    acks = [line.split() for line in proc.stdout.splitlines() if line.startswith('ACK')]
    crashed_event = acks[0][2]
    jobs_at_crash = json.loads(jobs_file.read_text())
    second_look = {}

    def take_order_again(env, ctx):
        jobs = json.loads(jobs_file.read_text())
        job = jobs.setdefault(env['delivery_id'], f'job-{len(jobs) + 1}')
        jobs_file.write_text(json.dumps(jobs))
        second_look['job'] = job
        return {'status': 'accepted', 'ref': job}

    survivor = make(
        plugin_dir, plugin_handler=lambda b, s, n: plugin_spec(take_order_again, 'safe')
    )
    survivor.store()._db.execute('UPDATE events SET lease_until=0 WHERE id=?', (crashed_event,))
    await survivor.sweep()
    await drain(survivor)
    branch = survivor.store().get(crashed_event)['branches'][0]
    first_job = next(iter(jobs_at_crash.values()))
    check(
        '§15 Plugin: the plugin had committed its job when the worker died before the receipt; '
        'recovery hands it the SAME delivery again (the idempotent contract) and it answers with '
        'the SAME job, never a second one',
        proc.returncode == 77
        and (plugin_dir / 'barrier').exists()
        and (len(jobs_at_crash), len(json.loads(jobs_file.read_text()))) == (1, 1)
        and second_look.get('job') == first_job
        and branch['status'] == 'accepted'
        and branch['receipt']['ref'] == second_look.get('job'),
        (proc.returncode, jobs_at_crash, second_look, branch),
    )

    # ---- §15 Plugin: missing, wrong schema, slow callback, other brain; never broadcast ----
    hook_bad, token_bad, _ = action_hook(
        f,
        'Plugin lỗi',
        [
            {'id': 'gone', 'kind': 'plugin', 'plugin': 'not-installed', 'handler': 'x'},
            {'id': 'typed', 'kind': 'plugin', 'plugin': 'poscake-zalo', 'handler': 'typed'},
        ],
    )
    _, reply = await push(f, hook_bad, token_bad)
    await f.wait_idle()
    by_action = {branch['action_id']: branch for branch in event(st, reply)['branches']}
    hook_b2, token_b2, _ = action_hook(f, 'Brain khác', [POSCAKE_ACTIONS[1]], brain='/b2')
    jobs_before = len(PLUGIN_JOBS)
    _, other_brain = await push(f, hook_b2, token_b2)
    await f.wait_idle()
    check(
        '§15 Plugin: an uninstalled or disabled plugin is blocked; an event outside the handler '
        'schema is dead and the handler is not called; a plugin from another brain is never found '
        'and nothing is broadcast',
        (by_action['gone']['status'], by_action['typed']['status']) == ('blocked', 'failed')
        and 'schema' in by_action['typed']['detail']
        and event(st, other_brain)['branches'][0]['status'] == 'blocked'
        and len(PLUGIN_JOBS) == jobs_before,
    )
    release_slow = threading.Event()
    slow_calls = []

    def slow_plugin(env, ctx):
        slow_calls.append(env['delivery_id'])
        release_slow.wait(10)
        return {'status': 'completed'}

    saved_timeout = wa.PLUGIN_TIMEOUT_S
    wa.PLUGIN_TIMEOUT_S = 0.2
    fs = make(plugin_handler=lambda b, s, n: plugin_spec(slow_plugin, 'readonly', idempotent=False))
    hook_slow, token_slow, _ = action_hook(
        fs, 'Chậm', [{'id': 'p', 'kind': 'plugin', 'plugin': 'poscake-zalo', 'handler': 'slow'}]
    )
    _, reply = await push(fs, hook_slow, token_slow)
    await fs.wait_idle()
    slow_store = fs.store()
    timed_out = event(slow_store, reply)['branches'][0]
    slow_store.retry(reply['event_id'])
    fs._kick()
    await fs.wait_idle()
    retried_slow = event(slow_store, reply)['branches'][0]
    release_slow.set()
    wa.PLUGIN_TIMEOUT_S = saved_timeout
    await asyncio.sleep(0.3)
    check(
        "§15 Plugin: a callback past its timeout is unknown; the owner's retry does not start next "
        'to the call that is still running (one call in flight per delivery)',
        timed_out['status'] == 'unknown'
        and len(slow_calls) == 1
        and retried_slow['status'] == 'retry'
        and 'still running' in retried_slow['detail'],
        (timed_out['status'], retried_slow, slow_calls),
    )

    # ---- §15 Tool: schema, min_mode and readiness go through the dispatcher ----
    zalo_args = {
        'threadId': '{{payload.thread}}',
        'message': 'Đơn {{payload.id}} đã nhận',
        'items': '{{payload.items}}',
    }
    zalo = {
        'id': 'zalo',
        'kind': 'tool',
        'tool': 'zalo_send_message',
        'approve': False,
        'args': zalo_args,
    }
    hook_tool, token_tool, _ = action_hook(f, 'Tool', [zalo], level='auto')
    TOOL_CALLS.clear()
    sneaky = {'thread': 't-1', 'id': 55, 'items': [1, 2], 'tool': 'naota_run_tool', 'level': 'full'}
    await push(f, hook_tool, token_tool, body_of(sneaky))
    _, missing_field = await push(f, hook_tool, token_tool, body_of({'id': 56}))
    await f.wait_idle()
    meta_error = ''
    meta_tool = {
        'id': 't',
        'kind': 'tool',
        'tool': 'naota_run_tool',
        'args': {'name': '{{payload.tool}}'},
    }
    try:
        wa.validate([meta_tool])
    except wa.ActionError as exc:
        meta_error = str(exc)
    check(
        "§15 Tool: the call goes through the dispatcher at the hook's level; {{payload.x}} keeps "
        'its type; a missing field stops the call; the payload can neither pick the tool nor lift '
        'the level; meta-tools are refused',
        len(TOOL_CALLS) == 1
        and (TOOL_CALLS[0]['name'], TOOL_CALLS[0]['level']) == ('zalo_send_message', 'auto')
        and TOOL_CALLS[0]['args']
        == {'threadId': 't-1', 'message': 'Đơn 55 đã nhận', 'items': [1, 2]}
        and event(st, missing_field)['branches'][0]['status'] == 'failed'
        and 'name the tool itself' in meta_error,
        (TOOL_CALLS, event(st, missing_field)['branches']),
    )

    # ---- §15 AI: quota makes it wait; a lost dispatch never runs twice; partial is not done ----
    hook_ai, token_ai, _ = task_hook(f, 'AI', ai_per_hour=1)
    MODEL['calls'] = 0
    await push(f, hook_ai, token_ai)
    _, over_quota = await push(f, hook_ai, token_ai)
    await f.wait_idle()
    waiting = event(st, over_quota)['branches'][0]
    check(
        '§15 AI / §16.4: beyond the AI quota the event waits: accepted, kept, and not sent to the '
        'model',
        MODEL['calls'] == 1
        and (waiting['status'], waiting['dispatched_at']) == ('retry', 0)
        and event(st, over_quota)['state'] == 'processing',
    )
    MODEL['answer'] = ('Đã làm một nửa', 'engine stopped')
    hook_half, token_half, _ = task_hook(f, 'Một phần')
    _, half = await push(f, hook_half, token_half)
    await f.wait_idle()
    MODEL['answer'] = ('Đã xử lý.', '')
    check(
        '§15 AI: a partial answer that came with an error is not done; it is unknown for the owner',
        event(st, half)['status'] == 'unknown'
        and 'partial' in event(st, half)['branches'][0]['detail'],
    )
    # The worker died after giving the AI branch to the engine and its lease ran out. Two workers
    # pick it up together; an AI run is never retry-safe, so neither starts it again and the
    # branch waits as unknown.
    lost_dir = temp_state('ai-lost')
    fai = make(lost_dir)
    hook_lost, token_lost, _ = task_hook(fai, 'AI mất')
    _, lost = await push(fai, hook_lost, token_lost, key='ai-lost')
    await fai.wait_idle()
    now = time.time()
    lost_store = fai.store()
    lost_store._db.execute(
        "UPDATE events SET status='running', lease_until=?, dispatched_at=?, finished_at=0 "
        'WHERE id=?',
        (now - 1, now - 5, lost['event_id']),
    )
    lost_store._db.execute(
        "UPDATE deliveries SET status='running', dispatched_at=? WHERE event_id=?",
        (now - 5, lost['event_id']),
    )
    lost_store.close()
    calls_before = MODEL['calls']
    worker_a, worker_b = make(lost_dir), make(lost_dir)
    await asyncio.gather(worker_a.sweep(), worker_b.sweep())
    await asyncio.gather(worker_a.wait_idle(), worker_b.wait_idle())
    dup_code, dup_reply = await push(worker_a, hook_lost, token_lost, key='ai-lost')
    await worker_a.wait_idle()
    lost_branch = event(worker_a.store(), lost)['branches'][0]
    check(
        '§15 AI: neither two workers recovering a lost dispatch together nor a sender retry with '
        'the same key starts a second task; the branch stays unknown for the owner',
        MODEL['calls'] == calls_before
        and lost_branch['status'] == 'unknown'
        and dup_code == 200
        and dup_reply['event_id'] == lost['event_id'],
        (MODEL['calls'] - calls_before, lost_branch, dup_code),
    )

    # ---- §15 Chờ chủ: things that need the owner wait ----
    MODEL['wf'] = ('Anh chọn mẫu A hay B?', '', True)
    hook_ask, token_ask, _ = f.create('/b1', name='Hỏi', target='workflow', workflow='wf')
    _, asked = await push(f, hook_ask, token_ask)
    needs_ok = {'id': 'zalo', 'kind': 'tool', 'tool': 'zalo_send_message', 'args': {'m': 'hi'}}
    hook_appr, token_appr, _ = action_hook(f, 'Duyệt', [needs_ok])
    TOOL_CALLS.clear()
    _, approval = await push(f, hook_appr, token_appr)
    await f.wait_idle()
    MODEL['wf'] = ('ok', '', False)
    asked_ev = event(st, asked)
    check(
        '§15 Chờ chủ: a workflow waiting on a decision is never done, and a tool that needs '
        'approval waits without running',
        (asked_ev['status'], asked_ev['state']) == ('waiting', 'waiting')
        and event(st, approval)['branches'][0]['state'] == 'waiting_approval'
        and not TOOL_CALLS,
    )

    # ---- §15 Không AI / §16.2: filter plus forward/plugin, errors and digest, no model call ----
    MODEL['calls'] = 0
    INCIDENTS.clear()
    HTTP['by_host']['down.example'] = 500
    hook_pos, token_pos, _ = action_hook(
        f,
        'POSCake',
        [http_action('fw', 'https://down.example/h'), POSCAKE_ACTIONS[1]],
        rules=SPEC_RULES,
        notify='daily_digest',
    )
    orders = (ORDER, dict(ORDER, id=1002), dict(ORDER, status=3))
    for n, order in enumerate(orders):
        await push(f, hook_pos, token_pos, body_of(order), f'na{n}')
    await f.wait_idle()
    digest_at = next_digest(30)
    f.clock = lambda: digest_at
    await f._digest()
    await f.deliver_notifications()
    f.clock = time.time
    digest_sent = any(m['kind'] == 'digest' and 'POSCake' in m['text'] for m in SENT)
    check(
        '§15 Không AI / §16.2: filter, forward and plugin, with failures and the daily digest, '
        'make no model call and open no incident triage (no AI action here, triage off)',
        MODEL['calls'] == 0 and not INCIDENTS and digest_sent,
        (MODEL['calls'], INCIDENTS),
    )

    # ---- §15 Replay: retry keeps the success, replay shows the new config first ----
    HTTP['by_host'].update({'rp.example': 200, 'rp2.example': 500})
    replay_a = http_action('a', 'https://rp.example/h')
    hook_rp, token_rp, _ = action_hook(
        f, 'Replay', [replay_a, http_action('b', 'https://rp2.example/h')]
    )
    HITS.clear()
    _, replayed = await push(f, hook_rp, token_rp, b'{"o": 1}')
    await f.wait_idle()
    HTTP['by_host']['rp2.example'] = 200
    st.retry(replayed['event_id'])
    f._kick()
    await f.wait_idle()
    first_a_calls = hits_to('rp.example')
    f.update(hook_rp['id'], {'level': 'suggest'})
    code_suggest, preview_suggest = f.replay_preview(replayed['event_id'])
    f.update(hook_rp['id'], {'level': 'full', 'actions': [replay_a]})
    _, preview_full = f.replay_preview(replayed['event_id'])
    code_confirm, confirmed = f.replay_confirm(replayed['event_id'])
    await f.wait_idle()
    replay_ev = event(st, replayed)
    check(
        '§15 Replay: a retry never runs the action that already worked; a replay on the new config '
        'shows the new generation, the current level and which actions would act again, then runs '
        'with fresh delivery ids',
        first_a_calls == 1
        and (code_suggest, code_confirm) == (200, 200)
        and (preview_suggest['level'], preview_suggest['generation']) == ('suggest', 2)
        and preview_full['may_repeat'] == ['a']
        and replay_ev['generation'] == 2
        and replay_ev['branches'][0]['delivery_id'] == wa.delivery_id(replayed['event_id'], 'a', 2)
        and hits_to('rp.example') == 2,
        (preview_suggest, preview_full, confirmed),
    )

    # ---- §15 UI (API side): two tabs, masked data, simulate leaves no trace ----
    hook_ui, token_ui, _ = task_hook(f, 'Hai tab')
    revision = f._find_hook(hook_ui['id'])['revision']
    saves = [
        await cl.post(
            '/webhooks/update', json={'id': hook_ui['id'], 'name': tab, 'revision': revision}
        )
        for tab in ('Tab 1', 'Tab 2')
    ]
    _, masked = await push(f, hook_ui, token_ui, body_of(ORDER))
    await f.wait_idle()
    shown = (await cl.get(f"/webhooks/events/{masked['event_id']}")).json()['event']['payload']
    count_events = 'SELECT COUNT(*) FROM events'
    events_before = st._db.execute(count_events).fetchone()[0]
    simulated = await cl.post('/webhooks/simulate', json={'id': keyed[0]['id'], 'payload': ORDER})
    sim = simulated.json()
    check(
        '§15 UI: when two tabs edit one hook the second save gets 409 and overwrites nothing; '
        'customer data is masked in the event view; simulate changes nothing',
        [r.status_code for r in saves] == [200, 409]
        and f._find_hook(hook_ui['id'])['name'] == 'Tab 1'
        and 'Nguyễn Lan' not in shown
        and '0912345678' not in shown
        and st._db.execute(count_events).fetchone()[0] == events_before
        and sim['ok'],
        tuple(r.status_code for r in saves),
    )

    # ---- §15 Thông báo: a failing notice is retried alone; one digest per period ----
    send_tries = {'n': 0}

    async def flaky_send(chat_id, text, viec=None, web='', brain='', dedup=''):
        send_tries['n'] += 1
        if send_tries['n'] > 2:
            return True, ''
        return False, 'down'

    fnt = make(send=flaky_send)
    HTTP['by_host']['nt.example'] = 400
    hook_nt, token_nt, _ = action_hook(fnt, 'Báo lỗi', [http_action('x', 'https://nt.example/h')])
    HITS.clear()
    _, noticed = await push(fnt, hook_nt, token_nt)
    await fnt.wait_idle()
    for step in range(1, 5):
        later_by = time.time() + 4000 * step
        fnt.clock = lambda moment=later_by: moment
        await fnt.sweep()
    fnt.clock = time.time
    check(
        '§15 Thông báo: a notice that fails to send is retried by itself; the action does not run '
        'again because of it',
        hits_to('nt.example') == 1
        and send_tries['n'] == 3
        and fnt.store().notifications(event_id=noticed['event_id'])[0]['status'] == 'sent',
    )
    digest_dir = temp_state('digest')
    before_restart = make(digest_dir)
    hook_dg, token_dg, _ = task_hook(before_restart, 'Tóm tắt', notify='daily_digest')
    await push(before_restart, hook_dg, token_dg)
    await before_restart.wait_idle()
    slot = next_digest(10)
    SENT.clear()
    before_restart.clock = lambda: slot
    await before_restart._digest()
    before_restart.store().close()
    after_restart = make(digest_dir)
    after_restart.clock = lambda: slot + 60
    await after_restart._digest()
    await after_restart.deliver_notifications()
    if after_restart._store:
        # Same again with the per-day marker gone.
        after_restart.store().meta_del(f"digest_day:{hook_dg['id']}")
    await after_restart._digest()
    await after_restart.deliver_notifications()
    digests = [m for m in SENT if m['kind'] == 'digest' and 'Tóm tắt' in m['text']]
    check(
        '§15 Thông báo: a restart never sends two digests for the same period (one outbox key a day)',
        len(digests) == 1,
        SENT,
    )

    # ---- §15 Tải: no starving, backlog bytes, SQL busy, retention ----
    slow_gate = asyncio.Event()

    async def gated_task(brain, text, level):
        MODEL['calls'] += 1
        if 'SLOWHOOK' in text:
            await slow_gate.wait()
        return 'ok', ''

    fl = make(run_task=gated_task)
    hook_stuck, token_stuck, _ = task_hook(fl, 'Chậm', text='SLOWHOOK')
    hook_quick, token_quick, _ = task_hook(fl, 'Nhanh', text='fast')
    for _ in range(3):
        await push(fl, hook_stuck, token_stuck)
    clock_start = time.monotonic()
    quick = [await push(fl, hook_quick, token_quick) for _ in range(5)]

    def quick_all_done():
        return all(event(fl.store(), reply)['status'] == 'done' for _, reply in quick)

    for _ in range(100):
        if quick_all_done():
            break
        await asyncio.sleep(0.02)
    waited = time.monotonic() - clock_start
    slow_gate.set()
    await fl.wait_idle()
    check(
        '§15 Tải: one hook held up by a slow run does not starve another (its 5 events finish '
        'while the first one waits)',
        quick_all_done() and waited < 2,
        waited,
    )
    hook_bytes, token_bytes, _ = task_hook(f, 'Byte', limits={'backlog_mb': 1})
    f.pause(hook_bytes['id'], True)
    codes = []
    for _ in range(7):
        code, _ = await push(f, hook_bytes, token_bytes, b'x' * 200_000, ctype='text/plain')
        codes.append(code)
    f.pause(hook_bytes['id'], False)
    await f.wait_idle()
    check(
        '§15 Tải: once the backlog byte quota is reached the answer is 429, before anything is saved',
        codes[:5] == [202] * 5 and 429 in codes,
        codes,
    )
    blocker = sqlite3.connect(
        str(STATE / 'webhook_events.sqlite3'), timeout=1, isolation_level=None
    )
    blocker.execute('BEGIN EXCLUSIVE')
    busy_start = time.monotonic()
    busy_code, busy_reply = await push(f, hook_bytes, token_bytes, key='busy-1')
    blocker.execute('ROLLBACK')
    blocker.close()
    check(
        '§15 Tải: an SQL lock held past the bounded timeout gives 503 (try later) and stores nothing',
        busy_code == 503
        and busy_reply['code'] == 'store_busy'
        and time.monotonic() - busy_start < 15
        and not key_kept(st, 'busy-1'),
        (busy_code, busy_reply),
    )
    old_store = ws.Store(temp_state('ret') / 'e.sqlite3')
    long_ago = time.time() - 400 * 86400
    insert_event = (
        'INSERT INTO events(id, hook_id, received_at, body, body_sha, status, finished_at) '
        'VALUES(?,?,?,?,?,?,?)'
    )
    kept_states = ['queued', 'unknown', 'waiting', 'blocked', 'received']
    for status in kept_states + ['done']:
        finished = long_ago if status == 'done' else 0
        old_store._db.execute(
            insert_event, (f'ev_{status}', 'wh_r', long_ago, b'x', '', status, finished)
        )
    old_store.prune(keep_days={'wh_r': 1})
    remaining = sorted(row[0] for row in old_store._db.execute('SELECT status FROM events'))
    check(
        '§15 Tải: retention never removes events that are pending, unknown, waiting or blocked',
        remaining == sorted(kept_states),
        remaining,
    )

    # ---- §15 Tương thích: old hooks migrate and keep working; rollback ----
    legacy_dir = temp_state('migrate')
    legacy_hook = {
        'id': 'wh_legacy',
        'name': 'Lead cũ',
        'brain': '/b1',
        'target': 'task',
        'text': 'Gọi lại',
        'level': 'suggest',
        'chat_id': 'web:1',
        'enabled': True,
        'token_hash': wt.hash_token('legacy-tok'),
        'created_at': 1,
        'seen_keys': ['k-old'],
        'history': [{'run_id': 'x', 'status': 'done'}],
    }
    legacy_file = legacy_dir / 'webhooks.json'
    legacy_text = json.dumps({'hooks': [legacy_hook]})
    legacy_file.write_text(legacy_text, encoding='utf-8')
    migrated = make(legacy_dir)
    first_pass = migrated._find_hook('wh_legacy')
    first_revision = first_pass['revision']
    migrated.store().meta_del('hooks_migrated')
    legacy_file.write_text(legacy_text, encoding='utf-8')
    migrated._store.close()
    migrated._store = None
    fm2 = make(legacy_dir)
    second_pass = fm2._find_hook('wh_legacy')
    MODEL['calls'] = 0
    legacy_code, legacy_reply = await fm2.accept('wh_legacy', 'legacy-tok', b'{"a":1}', JSON, '')
    await fm2.wait_idle()
    cl2 = asgi_client(fm2)
    via_query = await cl2.post('/hooks/wh_legacy?token=legacy-tok', content=b'{}')
    await fm2.wait_idle()
    same_hook = (
        first_pass['token_hash'] == second_pass['token_hash'] == wt.hash_token('legacy-tok')
        and (second_pass['brain'], second_pass['level'], second_pass['chat_id'])
        == ('/b1', 'suggest', 'web:1')
        and second_pass['revision'] == first_revision
    )
    check(
        '§15 Tương thích: two migrations keep the id, token, brain, level, chat and history; the '
        'old hook still works (with its ?token= URL as well) and stays one AI action with no '
        'filter added',
        same_hook
        and (legacy_code, via_query.status_code, MODEL['calls']) == (202, 202, 2)
        and not second_pass.get('rules')
        and (await fm2.accept('wh_legacy', 'legacy-tok', b'{}', JSON, 'k-old'))[0] == 200,
    )
    hook_new, token_new, _ = task_hook(fm2, 'Mới')
    new_by_query = await cl2.post(f"/hooks/{hook_new['id']}?token={token_new}", content=b'{}')
    check(
        '§10: a hook created NOW refuses a token in the URL (?token= is kept for older hooks only)',
        new_by_query.status_code == 401,
    )
    listing = await cl2.get('/webhooks')
    check(
        '§15 Tương thích: the old admin API keeps answering (list, update, rotate, test)',
        listing.status_code == 200
        and (await cl2.post('/webhooks/rotate', json={'id': 'wh_legacy'})).status_code == 200
        and (await cl2.post('/webhooks/test', json={'id': 'wh_legacy'})).status_code == 200,
    )
    await cl2.aclose()
    fm2.store()._db.execute(
        "UPDATE events SET status='running', lease_until=? WHERE id=?",
        (time.time() + 600, legacy_reply['event_id']),
    )
    while_leased = rb.run(legacy_dir)
    fm2.store()._db.execute(
        "UPDATE events SET status='unknown', lease_until=0 WHERE id=?",
        (legacy_reply['event_id'],),
    )
    release_store(fm2)
    rolled = rb.run(legacy_dir)
    exported = json.loads(legacy_file.read_text(encoding='utf-8'))
    fm3 = make(legacy_dir)
    backlog = Path(rolled['out_dir']) / 'backlog.jsonl'
    check(
        '§15 Tương thích / §13: the rollback tool refuses while a lease is live; with the server '
        'down it backs the store up, exports the backlog and writes the legacy webhooks.json (any '
        'hook on new features turned off), and the next start migrates it again; the new build '
        'never runs the old config next to its store',
        not while_leased['ok']
        and rolled['ok']
        and Path(rolled['backup']).exists()
        and backlog.read_text().count(legacy_reply['event_id']) == 1
        and any(h['id'] == 'wh_legacy' and h['enabled'] for h in exported['hooks'])
        and fm3._find_hook('wh_legacy') is not None
        and not legacy_file.exists(),
        (while_leased, rolled),
    )

    # ---- §16.1 / §16.5: after a restart every accepted event is there and explained ----
    accepted_sql = "SELECT event_id FROM receipts WHERE result='accepted'"
    accepted = [row[0] for row in st._db.execute(accepted_sql)]
    release_store(f)
    fz = make()
    settled_states = {
        'received',
        'queued',
        'running',
        'done',
        'silent',
        'waiting',
        'blocked',
        'failed',
        'unknown',
        'dead',
        'cancelled',
        'filtered',
        'invalid',
        'duplicate',
    }
    lost = [
        eid for eid in accepted if (fz.store().get(eid) or {}).get('status') not in settled_states
    ]
    check(
        '§16.1: after a restart every event that got a 202 is found, each in a final or waiting state',
        len(accepted) > 50 and not lost,
        (len(accepted), lost[:5]),
    )
    first_item = next(iter(fz.store().page(hook_id=hook_fan['id'])['items']))
    steps = wt.timeline(fz.store().get(first_item['id']))

    def has_step(name, needle=''):
        return any(s['step'] == name and (not needle or needle in s['detail']) for s in steps)

    check(
        '§16.5: the timeline tells why the event ran and which handler took it (job id included)',
        has_step('received') and has_step('receipt', 'job-') and has_step('result'),
        steps,
    )
    await cl.aclose()


# ---- §16.7: the real host app; only /hooks/ is public, admin, raw and replay need a login ----
os.environ['NAOTA_REQUIRE_LOGIN'] = '1'
import main  # noqa: E402


async def host():
    reached = {'n': 0}

    def model_tripwire(*args, **kwargs):
        reached['n'] += 1
        raise AssertionError('FAIL-FAST: a real model path was reached')

    main.webhook_feature.deps.run_task = model_tripwire
    main.webhook_feature.deps.run_workflow = model_tripwire
    main.incident_desk.deps.ask = model_tripwire
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url='http://127.0.0.1:8000') as client:
        guarded = [
            await client.get('/webhooks'),
            await client.get('/webhooks/events/ev_x', params={'raw': 1}),
            await client.post('/webhooks/events/replay', json={'id': 'ev_x', 'confirm': True}),
            await client.get('/webhooks/events/export', params={'body': 1, 'raw': 1}),
        ]
        public = await client.post('/hooks/wh_unknown', content=b'{}')
    codes = [r.status_code for r in guarded] + [public.status_code]
    check(
        '§16.7: behind the login gate an anonymous caller is refused on admin, raw view, replay '
        'and export; the public /hooks/ door still answers (401 for an unknown hook) and no model '
        'path is touched',
        all(code in (401, 403) for code in codes[:4]) and codes[4] == 401 and reached['n'] == 0,
        tuple(codes),
    )


if __name__ == '__main__':
    asyncio.run(matrix())
    asyncio.run(host())
    if fails:
        print(f'\nFAIL {len(fails)}: ' + ', '.join(fails))
        sys.exit(1)
    print('\nOK - test_webhook_spec_matrix: all pass')
