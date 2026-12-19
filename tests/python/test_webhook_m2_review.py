"""Regression checks for the independent review of webhook platform M2 (rules and business keys).
Every check here was red before its fix. No network and no model are used; run the file directly
or through tests/run.py.

P1-1 a huge exponent (1e999999) stalled the event loop and answered 500 for good;
P1-2 a payload that broke the evaluator (overflow, deep nesting) ran UNFILTERED;
P2-1 a retried event that may have acted handed its business key back when it later died, and a
     retried dead event ran without its key;
P2-2 mapped fields over 16 000 characters were cut mid-JSON and quietly turned into {};
P2-3 several processes upgrading one old store together: one failed with "duplicate column";
P2-4 inf/NaN broke the JSON routes, and big numbers collided as business keys;
P3   business_key.field went unchecked, long keys were cut, the TTL could end before the holder
     ran, the idempotency key was kept for ignored events, ignored events were evicted last, the
     card history was flooded, simulate could probe another brain, the schema marker could be
     lowered, ttl_s 0 and a required null were accepted, the rule size was not counted in bytes,
     and the Test button text.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import decimal
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

STATE = Path(tempfile.mkdtemp(prefix='naota-wh-m2r-'))
os.environ['NAOTA_STATE_DIR'] = str(STATE)
os.environ['NAOTA_NO_REAL_JUDGE_ENGINE'] = '1'
os.environ['NAOTA_WH_NO_NETWORK'] = '1'
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import webhook_rules as wr  # noqa: E402
import webhook_store as ws  # noqa: E402
import webhook_triggers as wt  # noqa: E402

failures = []
JSON = 'application/json'
FAST_S = 0.2
ID_KEY_RULES = {'business_key': {'entity': 'o', 'path': 'id'}}
PAID_FILTER = {'filter': {'path': 'event', 'op': 'eq', 'value': 'order.paid'}}
DEEP_BODY = '{"event":' + '[' * 1200 + ']' * 1200 + ',"id":"A1"}'
RETRY_HOOK = {'id': 'wh_r', 'brain': '/b'}

# Run in child processes so several of them touch one store file at the same moment.
UPGRADE_SCRIPT = (
    'import webhook_store as ws, sys\n'
    'try:\n'
    "    ws.Store(sys.argv[1]).close(); print('OK')\n"
    'except Exception as e:\n'
    "    print('ERR', type(e).__name__, e)\n"
)
SHARED_KEY_SCRIPT = (
    'import webhook_store as ws, sys\n'
    'st = ws.Store(sys.argv[1])\n'
    "pre = {'decision': 'run', 'business_key': {'shared': 'shop', 'policy': 1, 'hash': 'order:P', 'ttl_s': 3600}}\n"
    "code, info = st.ingest({'id': 'wh_' + sys.argv[2], 'brain': '/b'}, b'1', '', 'h:k' + sys.argv[2])\n"
    "print(202 if st.triage_commit(info['event_id'], pre, []) == 'queued' else 200)\n"
)
TEST_TEXT_SCRIPT = """
const W = require(process.argv[1]);
console.log(JSON.stringify([W.testText({ok: true, ignored: 'filtered'}), W.testText({ok: true, accepted: true}),
  W.testText({ok: false, error: 'invalid', reason: 'schema: id: missing'}), W.testText({ok: true, duplicate: true, reason: 'business_key'})]));
"""


def check(name, cond, them=''):
    if cond:
        print('ok   ' + name)
        return
    print('FAIL ' + name + (f'  [{them}]' if them else ''))
    failures.append(name)


def refusal(rules) -> str:
    """The validation error for `rules`, or '' when they are accepted."""
    try:
        wr.validate(rules)
    except wr.RuleError as exc:
        return str(exc) or 'refused'
    return ''


def ingest_pre(st, hook, body, ct, idem, pre=None, now=None):
    """Store an event and then triage it, the two real steps of spec §4.2 (stored first with 202,
    rules decided after the commit). Old tests called a single "decided at ingest" step; this
    replays them. A 200 means the event will not run (ignored or duplicate)."""
    code, info = st.ingest(hook, body, ct, f'h:{idem}' if idem else '', now=now)
    if code != 202:
        return code, info
    triage = dict(pre or {'decision': 'run'})
    legacy_key = triage.get('business_key')
    if legacy_key and 'scope' in legacy_key:
        triage['business_key'] = {
            'shared': legacy_key['scope'],
            'policy': 1,
            'hash': legacy_key['key'],
            'ttl_s': legacy_key['ttl_s'],
        }
    outcome = st.triage_commit(info['event_id'], triage, [], now=now)
    return (202 if outcome == 'queued' else 200), dict(info, status=outcome)


def evaluate(rules, body, ct=JSON):
    raw = body if isinstance(body, bytes) else body.encode()
    return wr.evaluate(wr.validate(rules), raw, ct)


def key_hash(literal):
    return evaluate(ID_KEY_RULES, '{"id": ' + literal + '}')['business_key']['hash']


def scratch_store(prefix):
    return ws.Store(Path(tempfile.mkdtemp(prefix=prefix)) / 'e.sqlite3')


def shop_key(order_key):
    return {'decision': 'run', 'business_key': {'scope': 'shop', 'key': order_key, 'ttl_s': 3600}}


def spawn_store_script(script, *args):
    return subprocess.Popen(
        [sys.executable, '-c', script, *args],
        env=dict(os.environ, PYTHONPATH=str(SERVER)),
        stdout=subprocess.PIPE,
        text=True,
    )


def huge_number_cases():
    started = time.perf_counter()
    result = evaluate(
        {
            'mapping': {
                'total': {'path': 'total', 'type': 'integer'},
                't2': {'path': 'total', 'transform': 'integer'},
            },
            'business_key': {'entity': 'o', 'path': 'total', 'type': 'integer'},
        },
        '{"total": 1e999999}',
    )
    elapsed = time.perf_counter() - started
    check(
        'P1-1: 1e999999 is evaluated at once (stays text, not a million-digit int)',
        elapsed < FAST_S,
        elapsed,
    )
    check(
        'P1-1: and gives a clean decision (type error -> invalid), JSON-safe',
        result['decision'] == 'invalid' and json.dumps(result, allow_nan=False),
        result['reason'],
    )
    started = time.perf_counter()
    result = evaluate(
        {'mapping': {'n': {'path': 'n', 'type': 'integer'}}}, '{"n": ' + '9' * 5000 + '}'
    )
    check(
        'P1-1: a 5000-digit integer literal is not parsed as a number',
        time.perf_counter() - started < FAST_S and result['decision'] == 'invalid',
    )


def evaluator_breaking_cases():
    overflow = evaluate(PAID_FILTER, '{"event": 1e1000000}')
    check(
        'P1-2: an overflowing number in the filtered field is never run (quarantined as number_out_of_range, spec §5)',
        overflow['decision'] == 'invalid' and overflow['reason'] == 'number_out_of_range',
        overflow,
    )
    nested = evaluate(dict(PAID_FILTER, **ID_KEY_RULES), DEEP_BODY)
    check(
        'P1-2: JSON nested 1200 deep is invalid, never run unfiltered',
        nested['decision'] == 'invalid' and 'deeper' in nested['reason'],
        nested,
    )
    check(
        'P1-2: without rules a deep body is only text (nothing to bypass)',
        wr.evaluate({}, DEEP_BODY.encode(), JSON)['decision'] == 'run',
    )
    try:
        wr._parse_float('1e1000000')
        parser_refused = False
    except wr._NumberOutOfRange:
        parser_refused = True
    check(
        'P1-2: an overflowing literal is refused by the parser (never kept as text), and _plain never overflows',
        parser_refused and wr._plain(decimal.Decimal('1E+400')) == '1E+400',
    )


def non_finite_and_key_collision_cases():
    result = evaluate(
        {'filter': {'path': 'total', 'op': 'gte', 'value': 100}, 'mapping': {'t': 'total'}},
        '{"total": 1e400}',
    )
    check(
        'P2-4: 1e400 is never run as a number (quarantined: number_out_of_range), and the result is valid JSON',
        result['decision'] == 'invalid'
        and result['reason'] == 'number_out_of_range'
        and json.dumps(result, allow_nan=False),
    )
    result = evaluate({'mapping': {'a': 'a', 'b': 'b'}}, '{"a": NaN, "b": Infinity}')
    check(
        'P2-4: NaN/Infinity literals are not numbers nor text: quarantined, valid JSON',
        result['decision'] == 'invalid'
        and result['reason'] == 'number_out_of_range'
        and json.dumps(result, allow_nan=False),
    )
    check(
        'P2-4: 12345678901234567.5 and .7 are two keys',
        key_hash('12345678901234567.5') != key_hash('12345678901234567.7'),
        (key_hash('12345678901234567.5'), key_hash('12345678901234567.7')),
    )
    check('P2-4: 1e50 and 1e60 are two keys', key_hash('1e50') != key_hash('1e60'))


def field_size_cases():
    items = [{'sku': f'SKU-{i}', 'name': 'Nước mắm cá cơm ' * 3, 'qty': i} for i in range(200)]
    order = json.dumps({'id': 'A1', 'items': items}, ensure_ascii=False)
    result = evaluate({'mapping': {'order_id': 'id', 'items': 'items'}}, order)
    check(
        'P2-2: a mapped object over the field cap is invalid with the reason, not silently dropped',
        result['decision'] == 'invalid'
        and 'items' in result['reason']
        and 'larger' in result['reason'],
        result['reason'],
    )
    result = evaluate({'mapping': {'order_id': 'id', 'first': 'items[0]'}}, order)
    check(
        'P2-2: a small part of it maps fine',
        result['decision'] == 'run' and result['fields']['first']['sku'] == 'SKU-0',
    )
    store = scratch_store('m2r-')
    big_fields = {f'f{i}': 'x' * 1900 for i in range(30)}
    _, info = ingest_pre(
        store,
        {'id': 'wh_a', 'brain': '/b'},
        b'{}',
        '',
        '',
        pre={'decision': 'run', 'fields': big_fields},
    )
    check(
        'P2-2: stored fields are never cut mid-JSON (57 KB of fields kept whole)',
        store.get(info['event_id'])['fields'] == big_fields,
    )
    check(
        'P2-2: an unstorable value becomes a marker, never broken JSON',
        json.loads(ws._dumps({'x': float('inf')})) == {'_unstorable': True}
        and json.loads(ws._dumps({'x': 'y' * 70000})).get('_truncated') is True,
    )


def fail_after_dispatch(store):
    claimed = store.claim('W')
    store.mark_dispatched(claimed['id'], claimed['fence'])
    store.finish(claimed['id'], claimed['fence'], 'failed', '', 'boom')


def die_on_claim(store, reason):
    claimed = store.claim('W')
    store.finish(claimed['id'], claimed['fence'], 'dead', '', reason)


def retried_key_cases():
    store = scratch_store('m2r-k-')
    _, first = ingest_pre(store, RETRY_HOOK, b'1', '', 'a', pre=shop_key('order:7'))
    fail_after_dispatch(store)
    store.retry(first['event_id'])
    die_on_claim(store, 'hook switched off')
    status, _ = ingest_pre(store, RETRY_HOOK, b'1', '', 'b', pre=shop_key('order:7'))
    check(
        'P2-1: failed, retried, then dead: the key stays (the first attempt may have acted)',
        status == 200,
        status,
    )
    _, second = ingest_pre(store, RETRY_HOOK, b'1', '', 'c', pre=shop_key('order:8'))
    fail_after_dispatch(store)
    store.retry(second['event_id'])
    store.forget_hook(RETRY_HOOK['id'])
    status, _ = ingest_pre(
        store, dict(RETRY_HOOK, id='wh_r2'), b'1', '', 'd', pre=shop_key('order:8')
    )
    check('P2-1: failed, retried, then hook deleted: the key stays', status == 200)
    _, never_ran = ingest_pre(
        store, dict(RETRY_HOOK, id='wh_r3'), b'1', '', 'e', pre=shop_key('order:9')
    )
    die_on_claim(store, 'hook switched off')
    held = store._db.execute("SELECT COUNT(*) FROM biz_keys WHERE bkey='order:9'").fetchone()[0]
    check('P2-1: dead without ever running: the key is given back', held == 0)
    retried, why = store.retry(never_ran['event_id'])
    status, _ = ingest_pre(
        store, dict(RETRY_HOOK, id='wh_r4'), b'1', '', 'f', pre=shop_key('order:9')
    )
    check(
        'P2-1: retrying that dead event takes the key back, so a new copy is a duplicate',
        retried and status == 200,
        (retried, why, status),
    )
    other_store = scratch_store('m2r-k2-')
    _, dead_copy = ingest_pre(
        other_store, dict(RETRY_HOOK, id='wh_r5'), b'1', '', 'g', pre=shop_key('order:10')
    )
    die_on_claim(other_store, 'off')
    status, _ = ingest_pre(
        other_store, dict(RETRY_HOOK, id='wh_r6'), b'1', '', 'h', pre=shop_key('order:10')
    )
    check(
        'P2-1: retry refused while another copy holds the key',
        status == 202 and other_store.retry(dead_copy['event_id']) == (False, 'key_taken'),
    )


def write_v1_store(path):
    """A store as the first schema left it: no biz_keys table yet, marker at version 1."""
    db = sqlite3.connect(str(path))
    db.execute('PRAGMA journal_mode=WAL')
    db.executescript(ws._SCHEMA.split('CREATE TABLE IF NOT EXISTS biz_keys')[0])
    db.execute("INSERT INTO meta(k, v) VALUES('schema_version', '1')")
    db.commit()
    db.close()


def concurrency_cases():
    failed_upgrades = 0
    for _ in range(6):
        store_path = Path(tempfile.mkdtemp(prefix='m2r-mig-')) / 'e.sqlite3'
        write_v1_store(store_path)
        children = [spawn_store_script(UPGRADE_SCRIPT, str(store_path)) for _ in range(6)]
        outputs = [child.communicate(timeout=60)[0].strip() for child in children]
        failed_upgrades += sum(1 for output in outputs if output != 'OK')
    check(
        'P2-3: 6 processes x 6 trials upgrading one v1 file at once: none fails',
        failed_upgrades == 0,
        failed_upgrades,
    )
    newer_path = Path(tempfile.mkdtemp(prefix='m2r-ver-')) / 'e.sqlite3'
    ws.Store(newer_path).close()
    db = sqlite3.connect(str(newer_path))
    db.execute("UPDATE meta SET v='9' WHERE k='schema_version'")
    db.commit()
    db.close()
    check(
        'P3: an older build opening a newer file does not lower the schema marker',
        ws.Store(newer_path).schema_version() == 9,
    )
    shared_path = Path(tempfile.mkdtemp(prefix='m2r-bk-')) / 'e.sqlite3'
    ws.Store(shared_path).close()
    children = [spawn_store_script(SHARED_KEY_SCRIPT, str(shared_path), str(n)) for n in range(5)]
    statuses = sorted(child.communicate(timeout=60)[0].strip() for child in children)
    check(
        '5 processes, 5 hooks, one shared business key decided at once: exactly one runs',
        statuses == ['200'] * 4 + ['202'],
        statuses,
    )


def rule_validation_cases():
    check(
        'P3: business_key.field must name a mapped field',
        'not a mapped field'
        in refusal(
            {
                'mapping': {'order_id': 'id'},
                'business_key': {'entity': 'order', 'field': 'order_idd'},
            }
        ),
    )
    first_hash = evaluate(ID_KEY_RULES, json.dumps({'id': 'A' * 250 + '1'}))['business_key']['hash']
    second_hash = evaluate(ID_KEY_RULES, json.dumps({'id': 'A' * 250 + '2'}))['business_key'][
        'hash'
    ]
    check(
        'P3: two long ids sharing 200 characters stay two keys (hashed, not cut)',
        first_hash != second_hash and len(first_hash) == 64,
        (first_hash, second_hash),
    )
    check(
        'P3: ttl_s 0 is an error, not the 30-day default',
        'ttl_s' in refusal({'business_key': {'entity': 'o', 'path': 'id', 'ttl_s': 0}}),
    )
    required_null = evaluate({'mapping': {'x': {'path': 'x', 'required': True}}}, '{"x": null}')
    check(
        'P3: a required mapped field that is null is missing',
        required_null['decision'] == 'invalid',
    )
    check(
        'P3: the rules size cap counts bytes (Vietnamese text)',
        'larger' in refusal({'mapping': {f'f{i}': {'value': 'ệ' * 140} for i in range(40)}}),
    )


def eviction_order_case():
    store = scratch_store('m2r-room-')
    padding = b'x' * 30000
    with mock.patch.object(ws, 'DB_MAX_BYTES', 3 * 1024 * 1024):
        for index in range(12):
            ingest_pre(store, {'id': f'wh_real{index}', 'brain': '/b'}, padding, '', f'r{index}')
            claimed = store.claim('W')
            store.mark_dispatched(claimed['id'], claimed['fence'])
            store.finish(claimed['id'], claimed['fence'], 'failed', '', 'x')
            store.mark_notified(claimed['id'])
        for index in range(150):
            ignored_hook = {'id': f'wh_ign{index % 20}', 'brain': '/b'}
            ingest_pre(store, ignored_hook, padding, '', '', pre={'decision': 'filtered'})
        kept_failures = store._db.execute(
            "SELECT COUNT(*) FROM events WHERE status='failed' AND length(body)>0"
        ).fetchone()[0]
        check(
            'P3: under disk pressure ignored events are evicted before real (failed) runs and their bodies',
            kept_failures == 12,
            kept_failures,
        )


FEATURE_DIR = Path(tempfile.mkdtemp(prefix='m2r-feat-'))
ai_prompts = []


async def fake_task(brain, text, level):
    ai_prompts.append(text)
    return 'ok', ''


async def no_workflow(*a, **k):
    return '', '', False


async def fake_send(*a, **k):
    return True, ''


async def feature_cases():
    deps = wt.WebhookDeps(
        state_dir=lambda: FEATURE_DIR,
        run_task=fake_task,
        run_workflow=no_workflow,
        send=fake_send,
        base_url=lambda _r: '',
    )
    feature = wt.WebhookFeature(deps)
    hook, token, _ = feature.create(
        '/b1',
        name='Lọc',
        target='task',
        text='x',
        level='full',
        rules={
            **PAID_FILTER,
            'mapping': {'total': {'path': 'total', 'type': 'integer'}, 'id': 'id'},
            'business_key': {'entity': 'order', 'field': 'id'},
        },
    )
    tick_times = []

    async def tick():
        for _ in range(40):
            tick_times.append(time.perf_counter())
            await asyncio.sleep(0.01)

    ticker = asyncio.get_running_loop().create_task(tick())
    status, reply = await feature.accept(
        hook['id'], token, b'{"event":"order.paid","total": 1e999999, "id": "A1"}', JSON, 'x1'
    )
    await ticker
    longest_gap = max(later - earlier for earlier, later in zip(tick_times, tick_times[1:]))
    await feature.wait_idle()
    check(
        'P1-1 end to end: answered 202 (stored), quarantined by the worker, and the event loop never stalled',
        status == 202
        and feature.store().get(reply['event_id'])['status'] == 'invalid'
        and longest_gap < 0.25,
        (status, longest_gap),
    )
    deep_paid = DEEP_BODY.replace('"event":', '"event":"order.paid","x":').encode()
    status, reply = await feature.accept(hook['id'], token, deep_paid, JSON, 'x2')
    await feature.wait_idle()
    check(
        'P1-2 end to end: a deep payload is stored and quarantined, never run',
        status == 202
        and feature.store().get(reply['event_id'])['status'] == 'invalid'
        and not ai_prompts,
    )
    for index in range(30):
        other_event = json.dumps({'event': 'other', 'id': index}).encode()
        await feature.accept(hook['id'], token, other_event, JSON, f'o{index}')
    await feature.accept(
        hook['id'], token, b'{"event":"order.paid","total":5,"id":"A2"}', JSON, 'real'
    )
    await feature.wait_idle()
    history = feature.view(feature._find(feature._load(), hook['id']))['history']
    check(
        'P3: the card history shows real runs, not the flood of filtered events',
        history
        and all(entry['status'] not in ('filtered', 'invalid', 'duplicate') for entry in history),
        [entry['status'] for entry in history][:5],
    )
    status, simulated = feature.simulate(
        {
            'brain': '/b1',
            'rules': {'business_key': {'entity': 'order', 'path': 'id'}},
            'payload': {'id': 'A2'},
        }
    )
    check(
        "P3: simulate without a hook does not look up any brain's keys",
        status == 200 and simulated['decision'] == 'run' and 'duplicate_of' not in simulated,
    )
    status, simulated = feature.simulate(
        {'id': hook['id'], 'payload': {'event': 'order.paid', 'total': 1, 'id': 'A2'}}
    )
    check(
        "simulate with the hook still sees its own brain's key",
        simulated['decision'] == 'duplicate',
    )
    status, simulated = feature.simulate(
        {'id': hook['id'], 'payload': '{"event": 1e400, "total": 1}'}
    )
    from starlette.responses import JSONResponse

    check(
        'P2-4: simulate on 1e400 answers JSON (no inf)',
        status == 200 and JSONResponse(simulated).body,
    )


def button_text_case():
    node = subprocess.run(
        ['node', '-e', TEST_TEXT_SCRIPT, str(ROOT / 'dashboard' / 'webhooks.js')],
        capture_output=True,
        text=True,
    )
    labels = json.loads(node.stdout or '[]')
    check(
        'P3: the Test button says when the rules stopped the sample',
        labels
        == [
            'wh.st_filtered',
            'wh.test_sent',
            'wh.st_invalid: schema: id: missing',
            'wh.st_duplicate',
        ],
        labels,
    )


huge_number_cases()
evaluator_breaking_cases()
non_finite_and_key_collision_cases()
field_size_cases()
retried_key_cases()
concurrency_cases()
rule_validation_cases()
eviction_order_case()
asyncio.run(feature_cases())
button_text_case()

if failures:
    print(f'\nFAIL {len(failures)}: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_webhook_m2_review: all pass')
