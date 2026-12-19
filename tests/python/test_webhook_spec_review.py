"""Pins every finding from the independent reviews of the spec work (M1-M2, M3-M4, M5, whole chain).

    python tests/run.py webhook_spec_review

Check labels start with the finding they hold in place: R1 is the store and rules review, R2 the
delivery and security review, R3 the operations, UI and whole-chain review, and R4 onwards the
reviews of the fixes. The harness is borrowed from the spec matrix: the real feature and router on
a temporary SQLite store, with fake HTTP, plugins, tools and model runners and a guard on models.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import collections
import hashlib
import hmac
import json
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

import test_webhook_spec_matrix as mx  # noqa: E402  (the harness; its main() runs only as a script)
import httpx  # noqa: E402
from fastapi import FastAPI  # noqa: E402
import webhook_actions as wa  # noqa: E402
import webhook_lazy as wl  # noqa: E402
import webhook_rollback as wrb  # noqa: E402
import webhook_rules as wr  # noqa: E402
import webhook_store as ws  # noqa: E402
import webhook_triggers as wt  # noqa: E402
import webhook_worker as ww  # noqa: E402

fails = []
JSON = 'application/json'


def check(label, passed, detail=''):
    mark = 'ok  ' if passed else 'FAIL'
    extra = f'  [{detail}]' if detail and not passed else ''
    print(f'{mark} {label}{extra}')
    if not passed:
        fails.append(label)


def fresh():
    return mx.make(Path(tempfile.mkdtemp(prefix='wh-review-')))


def body(payload):
    return json.dumps(payload, ensure_ascii=False).encode()


def http(action_id, url, **extra):
    return dict({'id': action_id, 'kind': 'http', 'url': url}, **extra)


def plugin_action(slug, **extra):
    return dict({'id': 'p', 'kind': 'plugin', 'plugin': slug, 'handler': 'h'}, **extra)


def plugin_entry(handler, ai=False):
    """What a plugin lookup hands back for one handler (read-only, idempotent)."""
    return {
        'handler': handler,
        'ctx': None,
        'min_mode': 'readonly',
        'schema': None,
        'ai': ai,
        'idempotent': True,
    }


def task_hook(f, name, **opts):
    return f.create('/b1', name=name, target='task', text='x', **opts)


def action_hook(f, name, actions, level='full', **opts):
    return f.create('/b1', name=name, target='', text='', level=level, actions=actions, **opts)


async def push(f, hook, token, payload=b'{}', key='', ctype=JSON, **kwargs):
    return await f.accept(hook['id'], token, payload, ctype, key, **kwargs)


def event(st, ref):
    return st.get(ref['event_id'] if isinstance(ref, dict) else ref)


def states(ev):
    return {branch['action_id']: branch['status'] for branch in ev['branches']}


def hits_to(host):
    return [hit for hit in mx.HITS if hit['host'] == host]


def client(f):
    app = FastAPI()
    app.include_router(f.router)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t')


def scalar(st, sql, *params):
    return st._db.execute(sql, params).fetchone()[0]


def quarantine_notices():
    return [m for m in mx.SENT if 'cách ly' in m['text'] or 'quarantined' in m['text']]


def leaf(path, op, *value, **extra):
    """One filter condition; the value is optional because ops like `exists` take none."""
    condition = {'path': path, 'op': op}
    if value:
        condition['value'] = value[0]
    condition.update(extra)
    return condition


def decide(rules, text):
    return wr.evaluate(wr.validate(rules), text.encode(), JSON)


def leaked(text, needles):
    return [needle for needle in needles if needle in text]


def dedup_rules(*paths, **extra):
    return {
        'dedup': dict({'policy_version': 1, 'business_paths': list(paths), 'ttl_s': 86400}, **extra)
    }


def quarantine_rules():
    return dedup_rules('shop_id', ttl_s=60, missing='quarantine')


async def rules_and_triage():
    # R1 P1: one lone surrogate must not halt triage for every hook.
    f = fresh()
    mapped, mapped_token, _ = task_hook(
        f, 'A', rules={'mapping': {'id': 'id'}, 'correlation': 'id'}
    )
    plain, plain_token, _ = task_hook(f, 'B')
    bad_code, bad = await push(f, mapped, mapped_token, b'{"id": "\\ud800"}')
    _, good = await push(f, plain, plain_token, b'{"ok": 1}')
    await f.wait_idle()
    st = f.store()
    bad_ev, good_ev = event(st, bad), event(st, good)
    check(
        'R1 P1: a lone surrogate in the payload sends it to quarantine (bad UTF-8) while the '
        'next event of a different hook still runs',
        bad_code == 202
        and bad_ev['status'] == 'invalid'
        and 'utf8' in (bad_ev['error'] or '')
        and good_ev['status'] == 'done',
        (bad_ev['status'], bad_ev['error'], good_ev['status']),
    )
    # When triage itself blows up, only that row suffers.
    real_triage = f._triage_one

    async def faulty_triage(store, row):
        if row['hook_id'] == mapped['id']:
            raise RuntimeError('triage fault')
        return await real_triage(store, row)

    f._triage_one = faulty_triage
    _, broken = await push(f, mapped, mapped_token, b'{"id": 1}')
    _, fine = await push(f, plain, plain_token, b'{"ok": 2}')
    await f.wait_idle()
    f._triage_one = real_triage
    broken_ev = event(st, broken)
    check(
        'R1 P1: an event whose triage throws is quarantined naming the fault, and the events '
        'after it keep running',
        broken_ev['status'] == 'invalid'
        and 'triage_error' in broken_ev['error']
        and event(st, fine)['status'] == 'done',
    )

    # R1 P2-3: `not` is no match when the field is absent or of another type.
    def not_status_4():
        return {'filter': {'not': leaf('status', 'eq', 4)}}

    absent = decide(not_status_4(), '{}')
    as_text = decide({'filter': {'not': leaf('total', 'gt', 100)}}, '{"total": "500"}')
    other_value = decide(not_status_4(), '{"status": 1}')
    same_value = decide(not_status_4(), '{"status": 4}')
    check(
        'R1 P2-3: not(eq) over an absent field and not(gt) over text are filtered (missing_field, '
        'type_mismatch); a real other value runs; the value itself is filtered with a reason',
        (absent['decision'], absent['reason']) == ('filtered', 'missing_field')
        and (as_text['decision'], as_text['reason']) == ('filtered', 'type_mismatch')
        and other_value['decision'] == 'run'
        and same_value['decision'] == 'filtered'
        and same_value['reason'],
        (absent['reason'], as_text['reason'], other_value['decision'], same_value['reason']),
    )
    either = decide({'filter': {'any': [leaf('a', 'eq', 1), leaf('b', 'eq', 2)]}}, '{"b": 2}')
    check(
        'R1 P2-3: any() runs as soon as one branch matches, even with the other field absent',
        either['decision'] == 'run',
    )
    not_exists = decide({'filter': {'not': leaf('a', 'exists')}}, '{}')
    check(
        'R1 P2-3: not(exists) over an absent field is a true match (presence is always known)',
        not_exists['decision'] == 'run',
    )

    # R1 P2-4: empty and not_empty under a [*] path honour the quantifier.
    all_empty = '{"items": [{"note": ""}, {"note": null}]}'
    one_filled = '{"items": [{"note": ""}, {"note": "gói quà"}]}'

    def over_notes(op, quantifier):
        return {'filter': leaf('items[*].note', op, quantifier=quantifier)}

    expected = [
        (('empty', 'all'), all_empty, 'run'),
        (('empty', 'all'), one_filled, 'filtered'),
        (('empty', 'any'), one_filled, 'run'),
        (('not_empty', 'any'), one_filled, 'run'),
        (('not_empty', 'any'), all_empty, 'filtered'),
    ]
    check(
        'R1 P2-4: [*] with empty all, empty any and not_empty any follows the items',
        all(decide(over_notes(*shape), text)['decision'] == want for shape, text, want in expected),
    )
    negated = decide({'filter': {'not': over_notes('empty', 'all')['filter']}}, all_empty)
    check(
        'R1 P2-4: not([*] empty all) has stopped matching everything',
        negated['decision'] == 'filtered',
    )

    # R1 P3: number edge cases and Unicode forms.
    huge = decide({'filter': leaf('a', 'eq', '1e999')}, '{"a": 1e999}')
    check(
        'R1 P3: 1e999 is never equal to the text "1e999" (the payload goes to quarantine as '
        'number_out_of_range)',
        (huge['decision'], huge['reason']) == ('invalid', 'number_out_of_range'),
    )

    def key_hash(literal):
        verdict = decide({'dedup': {'business_paths': ['id']}}, '{"id": ' + literal + '}')
        return verdict['business_key']['hash']

    check(
        'R1 P3: 1 and 1.0 share one business key (as eq treats them), while "1" gets its own',
        key_hash('1') == key_hash('1.0') != key_hash('"1"'),
    )
    # Composed "ó" next to decomposed letters (O + horn + dot below, Y + acute): an NFD mix.
    mixed_form = '{"items": [{"name": "Gói TRO\u031b\u0323 LY\u0301 AI NAOTA"}]}'
    nfd = decide(
        {'filter': leaf('items[*].name', 'contains', 'TRỢ LÝ AI NAOTA', quantifier='any')},
        mixed_form,
    )
    check(
        'R1 P3: decomposed Unicode text (NFD) matches the composed value, since both sides are '
        'compared as NFC',
        nfd['decision'] == 'run',
        nfd,
    )


async def receiving():
    f = fresh()
    cl = client(f)
    # R2 P2-5: a hook checked by its provider takes a genuine delivery that has no Naota token.
    gh, gh_token, gh_error = task_hook(
        f, 'GitHub', verify={'provider': 'github', 'secret': 'gh-secret-1'}
    )
    assert gh, gh_error
    raw = b'{"action": "opened"}'
    signature = 'sha256=' + hmac.new(b'gh-secret-1', raw, hashlib.sha256).hexdigest()
    gh_door = f"/hooks/{gh['id']}"
    delivery_headers = {
        'X-Hub-Signature-256': signature,
        'X-GitHub-Delivery': 'd-1',
        'X-GitHub-Event': 'pull_request',
        'Content-Type': JSON,
    }
    signed = await cl.post(gh_door, content=raw, headers=delivery_headers)
    forged = {'X-Hub-Signature-256': signature[:-1] + '0', 'Content-Type': JSON}
    bad_signature = await cl.post(gh_door, content=raw, headers=forged)
    token_only = {'X-Naota-Token': gh_token, 'X-Hub-Signature-256': 'sha256=00'}
    token_bad_sig = await cl.post(gh_door, content=raw, headers=token_only)
    plain, plain_token, _ = task_hook(f, 'Thường')
    door = f"/hooks/{plain['id']}"

    async def knock(headers=None):
        return await cl.post(door, content=b'{}', headers=headers)

    no_token = await knock()
    check(
        'R2 P2-5: a signed GitHub delivery with no Naota token gets in (202); a wrong signature is '
        '401 even next to the token; a hook with no provider still wants its token',
        [r.status_code for r in (signed, bad_signature, token_bad_sig, no_token)]
        == [202, 401, 401, 401],
        (
            signed.status_code,
            signed.text[:200],
            bad_signature.status_code,
            token_bad_sig.status_code,
        ),
    )
    # R3 P2-3: junk arriving from many addresses never shuts out a sender holding a valid token.
    for n in range(700):
        await knock({'X-Forwarded-For': f'203.0.113.{n % 250}', 'X-Naota-Token': 'junk'})
    good = await knock({'X-Naota-Token': plain_token, 'X-Forwarded-For': '203.0.113.7'})
    for _ in range(40):
        await knock({'X-Forwarded-For': '198.51.100.9'})
    noisy = await knock({'X-Forwarded-For': '198.51.100.9'})
    other = await knock({'X-Forwarded-For': '198.51.100.10'})
    check(
        'R3 P2-3: after 700 junk requests a valid token still gets 202 (even from an address that '
        'failed); one address over 30 failures a minute gets 429 while another still gets 401',
        (good.status_code, noisy.status_code, other.status_code) == (202, 429, 401),
        (good.status_code, noisy.status_code, other.status_code),
    )
    f.update(plain['id'], {'enabled': False})
    for _ in range(40):
        await knock({'X-Naota-Token': plain_token, 'X-Forwarded-For': '192.0.2.5'})
    f.update(plain['id'], {'enabled': True})
    after = await knock({'X-Forwarded-For': '192.0.2.5'})
    check(
        'R3 P2-3: 401s caused by a hook that stopped receiving are not held against the sender',
        after.status_code == 401,
        after.status_code,
    )

    def fake_request(peer, forwarded):
        headers = {'x-forwarded-for': forwarded} if forwarded else {}
        return types.SimpleNamespace(client=types.SimpleNamespace(host=peer), headers=headers)

    proxies = [
        (('172.18.0.2', '1.2.3.4, 9.9.9.9'), '9.9.9.9'),
        (('8.8.4.4', '1.2.3.4'), '8.8.4.4'),
        (('127.0.0.1', ''), '127.0.0.1'),
    ]
    check(
        'R3 P2-3: the forwarded address counts only when the peer is a local or private proxy',
        all(f.client_ip(fake_request(*peer)) == want for peer, want in proxies),
    )
    await f.wait_idle()
    await cl.aclose()


async def store_and_delivery():
    codes = mx.HTTP['by_host']
    # R3 P1-1: retention keeps a failed event's body, so a retry sends it and never an empty one.
    f = fresh()
    st = f.store()
    kept_hook, kept_token, _ = action_hook(
        f, 'Lỗi', [http('crm', 'https://keep.example/in', body='raw')]
    )
    codes['keep.example'] = 400
    _, failed = await push(f, kept_hook, kept_token, b'{"order": 9}')
    await f.wait_idle()
    failed_id = failed['event_id']
    month_ago = time.time() - 40 * 86400
    st._db.execute(
        'UPDATE events SET received_at=?, finished_at=?, notified_at=? WHERE id=?',
        (month_ago, month_ago, month_ago, failed_id),
    )
    st.prune()
    kept = st.get(failed_id, True)
    codes['keep.example'] = 200
    mx.HITS.clear()
    retried, reason = st.retry(failed_id)
    f._kick()
    await f.wait_idle()
    resent = hits_to('keep.example')
    check(
        "R3 P1-1: retention holds on to a failed event and its body; the owner's retry sends the "
        'very same bytes',
        kept is not None
        and bytes(kept['body']) == b'{"order": 9}'
        and retried
        and resent
        and resent[0]['body'] == b'{"order": 9}',
        (kept and kept['status'], retried, reason, [hit['body'] for hit in resent]),
    )
    st._db.execute("UPDATE events SET status='failed', body=x'' WHERE id=?", (failed_id,))
    retried_empty, why_empty = st.retry(failed_id)
    check(
        'R3 P1-1: once the body is gone the retry is refused (body_pruned) instead of going out empty',
        not retried_empty and why_empty == 'body_pruned',
    )
    deleted, _ = st.delete_event(failed_id)
    check(
        'the owner may delete a settled event (with an audit row) and its delivery key leaves too',
        deleted
        and st.get(failed_id) is None
        and any(row['action'] == 'delete_event' for row in st.audit_rows(kept_hook['id'])),
    )

    # R2 P2-1 / R3 P2-7: a replay uses the configuration as it is NOW.
    replay_hook, replay_token, _ = action_hook(f, 'Replay', [http('a', 'https://old.example/in')])
    _, replayed = await push(f, replay_hook, replay_token)
    await f.wait_idle()
    new_targets = [http('a', 'https://new.example/in'), http('b', 'https://new.example/b')]
    f.update(replay_hook['id'], {'actions': new_targets})
    mx.HITS.clear()
    code, answer = f.replay_confirm(replayed['event_id'])
    f._kick()
    await f.wait_idle()
    replay_ev = event(st, replayed)
    check(
        'R2 P2-1: a replay after a URL change and an added action sends both to the NEW targets',
        code == 200
        and states(replay_ev) == {'a': 'completed', 'b': 'completed'}
        and sorted(hit['url'] for hit in mx.HITS)
        == ['https://new.example/b', 'https://new.example/in'],
        (code, answer, [(b['action_id'], b['status'], b['detail']) for b in replay_ev['branches']]),
    )

    def a_then_b(host):
        return [http('a', f'https://{host}/a'), http('b', f'https://{host}/b', depends_on=['a'])]

    # R2 P2-2: the owner's retry reruns a step that was cancelled because its dependency failed.
    dep_hook, dep_token, _ = action_hook(f, 'Chuỗi', a_then_b('dep.example'))
    codes['dep.example'] = 404
    _, chained = await push(f, dep_hook, dep_token)
    await f.wait_idle()
    before_retry = states(event(st, chained))
    codes['dep.example'] = 200
    st.retry(chained['event_id'])
    f._kick()
    await f.wait_idle()
    after_retry = states(event(st, chained))
    check(
        "R2 P2-2: when a fails, b is cancelled; the owner's retry then runs a and after it b",
        before_retry == {'a': 'failed', 'b': 'cancelled'}
        and after_retry == {'a': 'completed', 'b': 'completed'},
        (before_retry, after_retry),
    )

    # R2 P2-3: Mark done frees a step that waits behind a receiver which only accepted the work.
    acc_hook, acc_token, _ = action_hook(f, 'Nhận', a_then_b('acc.example'))
    codes['acc.example'] = 202
    _, accepted = await push(f, acc_hook, acc_token)
    await f.wait_idle()
    held_status = event(st, accepted)['status']
    codes['acc.example'] = 200
    resolved, why_resolved = st.resolve(accepted['event_id'], 'done')
    f._kick()
    await f.wait_idle()
    final = event(st, accepted)
    check(
        'R2 P2-3: a step held by a receiver that only accepted waits, and Mark done lets it run',
        held_status == 'waiting'
        and resolved
        and final['status'] == 'done'
        and states(final) == {'a': 'completed', 'b': 'completed'},
        (
            held_status,
            resolved,
            why_resolved,
            final['status'],
            [(b['action_id'], b['status']) for b in final['branches']],
        ),
    )

    # R1 P2-6: running short of disk never drops delivery keys still inside their keep time.
    key_hook, key_token, _ = task_hook(f, 'Khoá')
    _, original = await push(f, key_hook, key_token, key='stripe-evt-1')
    await f.wait_idle()
    two_days_ago = time.time() - 2 * 86400
    st._db.execute(
        'UPDATE dedup SET created_at=? WHERE idem_key=?', (two_days_ago, 'h:stripe-evt-1')
    )
    saved_cap = ws.DB_MAX_BYTES
    ws.DB_MAX_BYTES = 1
    try:
        st.make_room(0)
    finally:
        ws.DB_MAX_BYTES = saved_cap
    repeat_code, repeat = await push(f, key_hook, key_token, key='stripe-evt-1')
    check(
        'R1 P2-6: a delivery key two days old survives disk pressure, so the retry from the '
        'provider is still a duplicate',
        repeat_code == 200 and repeat['event_id'] == original['event_id'],
        (repeat_code, repeat),
    )


async def rollback_cycle():
    state_dir = Path(tempfile.mkdtemp(prefix='wh-rb-'))
    f = mx.make(state_dir)
    v2, v2_token, _ = action_hook(f, 'V2', [http('crm', 'https://rb.example/in')])
    legacy, _, _ = task_hook(f, 'Cũ')
    paused, _, _ = task_hook(f, 'Tạm dừng')
    f.pause(paused['id'], True)
    st = f.store()
    st._db.execute('UPDATE hooks SET enabled=1')
    _, queued = await push(f, v2, v2_token, b'{"o": 1}')
    st._db.execute(
        "UPDATE events SET status='queued', next_at=? WHERE id=?",
        (time.time() + 3600, queued['event_id']),
    )
    st.close()
    f._store = None
    result = wrb.run(state_dir)
    legacy_file = state_dir / 'webhooks.json'
    written = json.loads(legacy_file.read_text(encoding='utf-8'))
    exported = {hook['id']: hook for hook in written['hooks']}
    # While the older build runs, it deletes the legacy hook.
    written['hooks'] = [hook for hook in written['hooks'] if hook['id'] != legacy['id']]
    legacy_file.write_text(json.dumps(written), encoding='utf-8')
    mx.HITS.clear()
    upgraded = mx.make(state_dir)
    st2 = upgraded.store()
    upgraded._kick()
    await upgraded.wait_idle()
    now_v2, now_legacy, now_paused = (st2.hook_get(h['id']) for h in (v2, legacy, paused))
    after_ev = st2.get(queued['event_id'])
    check(
        'R1 P2-2 / R3 P1-2: the rollback hands the older build the v2 and the paused hooks '
        'switched off, and the upgrade gives each its own switches back (v2 on, paused still '
        'paused)',
        result['ok']
        and exported[v2['id']]['enabled'] is False
        and exported[paused['id']]['enabled'] is False
        and now_v2['enabled']
        and now_paused['enabled']
        and now_paused['paused'],
        (exported[v2['id']]['enabled'], now_v2['enabled'], now_paused),
    )
    check(
        'R1 P2-2: a hook the older build removed no longer receives after the upgrade (kept and '
        'audited)',
        not now_legacy['enabled']
        and any(
            row['action'].startswith('rollback:deleted') for row in st2.audit_rows(legacy['id'])
        ),
    )
    check(
        'R3 P1-2: an event exported during the rollback is held as unknown and does not run after '
        'the upgrade',
        after_ev['status'] == 'unknown'
        and 'rollback' in after_ev['error']
        and not hits_to('rb.example'),
        (after_ev['status'], after_ev['error']),
    )


async def privacy_and_ops():
    f = fresh()
    st = f.store()
    cl = client(f)
    # R1 P2-5: contact details from Systeme.io never land in the stored trace; rules can still read them.
    fixtures_file = ROOT / 'tests/fixtures/webhooks/signatures.json'
    fixtures = json.loads(fixtures_file.read_text(encoding='utf-8'))['fixtures']
    sample = next(x for x in fixtures if x['name'] == 'systeme_io_synthetic_php_default')
    sys_hook, _, sys_error = task_hook(
        f,
        'Systeme',
        verify={'provider': 'systeme_io', 'secret': sample['secret']},
        rules={'filter': leaf('_event.contact.email', 'contains', '@')},
    )
    assert sys_hook, sys_error
    delivered = await cl.post(
        f"/hooks/{sys_hook['id']}",
        content=sample['body'].encode(),
        headers=dict(sample['headers'], **{'Content-Type': JSON}),
    )
    await f.wait_idle()
    trace, trace_status = st._db.execute(
        'SELECT trace, status FROM events WHERE id=?', (delivered.json()['event_id'],)
    ).fetchone()
    check(
        "R1 P2-5: the stored trace keeps the Systeme.io ids and type but never the contact's "
        'email or name; the rule on _event.contact still matched',
        delivered.status_code == 202
        and not leaked(trace, ('lan@example.com', 'Trợ lý', '"contact"'))
        and trace_status == 'done',
        (delivered.status_code, (trace, trace_status)),
    )

    # R3 P2-5 / P2-6: masked by default in every view; raw only when asked for, and audited.
    person, person_token, _ = task_hook(f, 'Khách', rules={'mapping': {'phone': 'phone'}})
    mx.MODEL['answer'] = ('Đã gọi chị Lan số 0912345678, email lan@example.com', '')
    _, reply = await push(
        f, person, person_token, body({'phone': '0912345678', 'email': 'lan@example.com'})
    )
    await f.wait_idle()
    mx.MODEL['answer'] = ('Đã xử lý.', '')
    eid = reply['event_id']
    views = [
        ('view', f'/webhooks/events/{eid}'),
        ('page', f"/webhooks/events?hook={person['id']}"),
        ('export', f"/webhooks/events/export?hook={person['id']}&body=1"),
        ('list', '/webhooks'),
    ]
    shown = {}
    for label, url in views:
        shown[label] = (await cl.get(url)).text
    leaks = {
        label: '0912345678' in text or 'lan@example.com' in text for label, text in shown.items()
    }
    check(
        'R3 P2-5: phone and email (in the AI answer, the fields and the payload) are masked in '
        'the event view, the log page, the masked export and the hook list',
        not any(leaks.values()),
        leaks,
    )
    audits_0 = len(st.audit_rows(person['id']))
    raw_export = (await cl.get(f"/webhooks/events/export?hook={person['id']}&raw=1")).text
    masked_sim = (
        await cl.post('/webhooks/simulate', json={'id': person['id'], 'event': eid})
    ).json()
    audits_1 = len(st.audit_rows(person['id']))
    raw_request = {'id': person['id'], 'event': eid, 'raw': True}
    raw_sim = (await cl.post('/webhooks/simulate', json=raw_request)).json()
    audits_2 = len(st.audit_rows(person['id']))
    check(
        'R3 P2-6: a raw export without bodies leaves an audit row; simulating a logged event is '
        'masked, and asking for its raw form is audited',
        '0912345678' in raw_export
        and audits_1 == audits_0 + 1
        and '0912345678' not in json.dumps(masked_sim, ensure_ascii=False)
        and '0912345678' in json.dumps(raw_sim, ensure_ascii=False)
        and audits_2 == audits_1 + 1,
        (audits_0, audits_1, audits_2),
    )

    # R3 P2-4: under errors_only, blocked and unknown events share one incident.
    mx.SENT.clear()
    blocked_hook, blocked_token, _ = action_hook(
        f,
        'Chặn',
        [http('crm', 'https://blk.example/in')],
        level='suggest',
        notify='errors_only',
    )
    for n in range(5):
        await push(f, blocked_hook, blocked_token, body({'i': n}))
    await f.wait_idle()
    told = [m for m in mx.SENT if 'Chặn' in m['text']]
    listed = st.page(hook_id=blocked_hook['id'])['items']
    seen = [st.get(row['id'])['status'] for row in listed]
    check(
        'R3 P2-4: five blocked events under errors_only bring one notice, not five',
        seen.count('blocked') == 5 and len(told) == 1,
        (seen, len(told)),
    )

    # R2 P3 / R1 P3: a retry-safe delivery found running after crashes is not resent past its attempts.
    safe_hook, safe_token, _ = action_hook(
        f, 'An toàn', [http('crm', 'https://safe.example/in', retry_safety='idempotent')]
    )
    _, safe = await push(f, safe_hook, safe_token)
    await f.wait_idle()
    now = time.time()
    st._db.execute(
        "UPDATE events SET status='running', lease_until=?, dispatched_at=?, finished_at=0 "
        'WHERE id=?',
        (now - 1, now - 5, safe['event_id']),
    )
    st._db.execute(
        "UPDATE deliveries SET status='running', tries=4 WHERE event_id=?", (safe['event_id'],)
    )
    st.recover(now)
    check(
        'R2 P3: a retry-safe delivery that has used all 4 attempts is unknown after a crash and '
        'is not sent again',
        event(st, safe)['branches'][0]['status'] == 'unknown',
    )

    # R3 P3: Stop receiving still works when the hook's workflow has been removed.
    wf_hook, _, _ = f.create('/b1', name='WF', target='workflow', workflow='wf')
    f.deps.workflow_exists = lambda brain, slug: False
    off_hook, off_error, off_code = f.update(wf_hook['id'], {'enabled': False})
    f.deps.workflow_exists = lambda brain, slug: True
    check(
        'R3 P3: Stop receiving is saved even with the workflow already gone',
        off_code == 200 and not off_hook['enabled'],
        (off_code, off_error),
    )
    # R1 P3: a hook turned off between the token check and the commit stores nothing.
    racing, _, _ = task_hook(f, 'Tắt giữa chừng')
    st.hook_set(racing['id'], enabled=0)
    race_code, race_reply = await f.accept_body(dict(racing, enabled=True), b'{}', JSON, '')
    check(
        'R1 P3: a hook turned off after its token was checked stores nothing (401)',
        race_code == 401 and not st.page(hook_id=racing['id'])['items'],
        (race_code, race_reply),
    )
    # R2 P3: the token header may not be one that Naota keeps with the event.
    _, _, header_error = task_hook(f, 'Hdr', token_header='X-Request-Id')
    check(
        'R2 P3: a token header that shares its name with a stored header (X-Request-Id) is refused',
        'store' in (header_error or ''),
        header_error,
    )
    await cl.aclose()


async def plugin_fairness():
    f = fresh()
    st = f.store()
    release = threading.Event()
    calls = {'fast': 0}

    def hang(env, ctx):
        release.wait(20)
        return {'status': 'completed'}

    def quick(env, ctx):
        calls['fast'] += 1
        return {'status': 'completed'}

    handlers = {'slow': hang, 'fast': quick}
    previous = f.deps.plugin_handler

    def plugins(brain, slug, name):
        handler = handlers.get(slug)
        return plugin_entry(handler) if handler else None

    f.deps.plugin_handler = plugins
    saved_timeout = wa.PLUGIN_TIMEOUT_S
    wa.PLUGIN_TIMEOUT_S = 0.3
    try:
        stuck = [action_hook(f, f'slow{n}', [plugin_action('slow')])[:2] for n in range(4)]
        for hook, token in stuck:
            await push(f, hook, token)
        await f.wait_idle()
        fast_hook, fast_token, _ = action_hook(f, 'fast', [plugin_action('fast')])
        _, reply = await push(f, fast_hook, fast_token)
        await f.wait_idle()
        branch = event(st, reply)['branches'][0]
        check(
            'R2 P2-4: four stuck calls to one plugin do not hold up a different plugin: it runs '
            'right away, on its first attempt',
            calls['fast'] == 1 and branch['status'] == 'completed' and int(branch['tries']) == 1,
            (calls, branch['status'], branch['tries']),
        )
    finally:
        release.set()
        wa.PLUGIN_TIMEOUT_S = saved_timeout
        f.deps.plugin_handler = previous
        await asyncio.sleep(0.3)


async def second_round():
    """What the review of the first fixes (R4) found."""
    f = fresh()
    st = f.store()
    # R4 P2-1: a plugin whose calls hang does not keep its other deliveries past their deadline.
    release = threading.Event()

    def hang(env, ctx):
        release.wait(20)
        return {'status': 'completed'}

    f.deps.plugin_handler = lambda b, slug, n: plugin_entry(hang) if slug == 'hang' else None
    saved_timeout = wa.PLUGIN_TIMEOUT_S
    wa.PLUGIN_TIMEOUT_S = 0.2
    try:
        hung = [action_hook(f, f'hang{n}', [plugin_action('hang')])[:2] for n in range(3)]
        event_ids = []
        for hook, token in hung:
            _, reply = await push(f, hook, token)
            event_ids.append(reply['event_id'])
        await f.wait_idle()

        def first_branch(eid):
            return st.get(eid)['branches'][0]

        def describe(eid):
            branch = first_branch(eid)
            attempts = [
                (a.get('outcome'), a.get('detail')) for a in st.get(eid).get('attempts', [])
            ]
            return (eid, branch['status'], branch['tries'], branch['detail'], attempts)

        # PLUGIN_PER_SLUG lets two calls of one plugin run together. The one left waiting is the
        # last claimed, which is not always the third: claims across hooks have no fixed order.
        unsent = [eid for eid in event_ids if int(first_branch(eid)['tries'] or 0) == 0]
        check(
            "R4 P2-1 (setup): two hung calls fill the plugin's slots and one delivery waits unsent",
            len(unsent) == 1,
            [describe(eid) for eid in event_ids],
        )
        late = unsent[0] if unsent else event_ids[2]
        st._db.execute(
            'UPDATE deliveries SET deadline=?, next_at=0 WHERE event_id=?', (time.time() - 1, late)
        )
        st._db.execute('UPDATE events SET next_at=0 WHERE id=?', (late,))
        f._kick()
        await f.wait_idle()
        branch = first_branch(late)
        check(
            'R4 P2-1: a delivery that waited on a hung plugin until past its deadline fails without '
            'being sent, instead of waiting for ever',
            branch['status'] == 'failed'
            and 'deadline' in branch['detail']
            and int(branch['tries'] or 0) == 0,
            (branch['status'], branch['detail'], branch['tries']),
        )
    finally:
        release.set()
        wa.PLUGIN_TIMEOUT_S = saved_timeout
        await asyncio.sleep(0.3)
    # R4 P2-2: failed events can be closed one at a time or all together, so kept bodies never
    # jam the quota.
    f2 = fresh()
    st2 = f2.store()
    wedge, wedge_token, _ = action_hook(
        f2,
        'Đầy',
        [http('crm', 'https://wedge.example/in', body='raw')],
        limits={'backlog_mb': 1, 'body_kb': 512},
    )
    mx.HTTP['by_host']['wedge.example'] = 400
    big = b'{"pad": "' + b'x' * 400000 + b'"}'
    first_codes = []
    for _ in range(2):
        code, _ = await push(f2, wedge, wedge_token, big)
        first_codes.append(code)
    await f2.wait_idle()
    refused, _ = await push(f2, wedge, wedge_token, big)
    ids = [row['id'] for row in st2.page(hook_id=wedge['id'])['items']]
    closed_one, _ = st2.resolve(ids[0], 'done', 'fixed by hand')
    closed_rest = st2.close_failed(wedge['id'])
    mx.HTTP['by_host']['wedge.example'] = 200
    again, _ = await push(f2, wedge, wedge_token, big)
    check(
        'R4 P2-2: kept failed bodies fill the byte quota (429); Close settles one, Close all the '
        'others, and the hook takes events again',
        first_codes[:2] == [202, 202]
        and refused == 429
        and closed_one
        and closed_rest >= 1
        and again == 202
        and st2.get(ids[0])['status'] == 'done',
        (first_codes, refused, closed_one, closed_rest, again),
    )
    deleted, why_not = st2.delete_event(ids[0])
    check(
        'R4 P3: a done event cannot be deleted by hand, because its delivery key has to stay',
        not deleted and why_not == 'not_deletable',
    )
    # R4 P2-3: simulating a logged event shows no value unless raw is asked for.
    cl = client(f2)
    named, named_token, _ = task_hook(
        f2, 'Tên', rules={'filter': leaf('customer.full', 'exists'), 'correlation': 'email'}
    )
    customer = {'customer': {'full': 'Nguyễn Văn Bình'}, 'email': 'binh@example.com'}
    _, named_reply = await push(f2, named, named_token, body(customer))
    await f2.wait_idle()
    sim_request = {'id': named['id'], 'event': named_reply['event_id']}
    simulated = (await cl.post('/webhooks/simulate', json=sim_request)).json()
    sim_text = json.dumps(simulated, ensure_ascii=False)
    check(
        'R4 P2-3: simulating a logged event shows no customer value, neither in the trace nor in '
        'the correlation',
        not leaked(sim_text, ('Nguyễn Văn Bình', 'binh@example.com')),
        sim_text[:300],
    )
    view = (await cl.get(f"/webhooks/events/{named_reply['event_id']}")).text
    check(
        'R4 P2-3: the masked event view hides all text under a customer block (customer.full)',
        not leaked(view, ('Nguyễn Văn Bình', 'Bình')),
        view[:300],
    )
    # R4 P3: the retry window stays the same width however often the owner retries.
    window_hook, window_token, _ = action_hook(
        f2, 'Cửa sổ', [http('crm', 'https://win.example/in')]
    )
    mx.HTTP['by_host']['win.example'] = 400
    _, window_reply = await push(f2, window_hook, window_token)
    await f2.wait_idle()
    hours_left = []
    for _ in range(3):
        st2.retry(window_reply['event_id'])
        f2._kick()
        await f2.wait_idle()
        deadline = scalar(
            st2, 'SELECT deadline FROM deliveries WHERE event_id=?', window_reply['event_id']
        )
        hours_left.append(round((deadline - time.time()) / 3600))
    check(
        'R4 P3: every owner retry gets the same 24 h window, never a longer one',
        hours_left == [24, 24, 24],
        hours_left,
    )
    # R4 P3: the Stop receiving shortcut reads text values like the normal path does.
    switch, _, _ = task_hook(f2, 'Công tắc')
    switched, _, _ = f2.update(switch['id'], {'enabled': 'false'})
    check('R4 P3: {"enabled": "false"} turns receiving OFF', not switched['enabled'])
    # R5 (review of the route change): an infinite number gives no 500; a text/plain body is ignored.
    odd_limits = (
        '/webhooks/events?limit=inf',
        '/webhooks/audit?limit=1e400',
        '/webhooks/events/export?raw=inf',
    )
    limit_codes = []
    for url in odd_limits:
        limit_codes.append((await cl.get(url)).status_code)
    plain_delete = await cl.post(
        '/webhooks/delete',
        content=json.dumps({'id': switch['id']}),
        headers={'content-type': 'text/plain'},
    )
    check(
        'R5 P3: limit=inf or 1e400 falls back to the default (200) and never gives a 500',
        limit_codes == [200, 200, 200],
        limit_codes,
    )
    check(
        'R5 P3: a text/plain POST (cross-origin, no preflight) is not read, so the hook stays',
        plain_delete.json().get('ok') is False and f2._find_hook(switch['id']) is not None,
        plain_delete.text,
    )
    await cl.aclose()


def keyed_actions(value, host='keys.example'):
    return [http('crm', f'https://{host}/in', headers={'X-Key': value})]


async def whole_chain():
    """What the review of the whole chain (R6) found."""
    f = fresh()
    st = f.store()
    cl = client(f)
    # R6 P2-1: an edit refused for an old revision never swaps the live keys.
    keys_hook, _, _ = action_hook(f, 'Khoá', keyed_actions('old'))
    vault_name = f"{keys_hook['id']}/a/crm/X-Key"
    _, err_new, code_new = f.update(
        keys_hook['id'], {'actions': keyed_actions('new'), 'revision': 1}
    )
    _, err_stale, code_stale = f.update(
        keys_hook['id'], {'actions': keyed_actions('stale'), 'revision': 1}
    )
    check(
        'R6 P2-1: a save from an out-of-date tab is refused (409) and the live key remains the '
        'last one saved',
        (code_new, code_stale) == (200, 409) and f.vault.get(vault_name) == 'new',
        (code_new, err_new, code_stale, err_stale),
    )
    # R6 P2-3: a plugin's AI grant has to hold both when the event came in AND now.
    ai_calls = []

    def ai_handler(env, ctx):
        ai_calls.append(env['delivery_id'])
        return {'status': 'completed'}

    previous = f.deps.plugin_handler

    def with_ai_plugin(brain, slug, name):
        if slug == 'ai-plug':
            return plugin_entry(ai_handler, ai=True)
        return previous(brain, slug, name)

    f.deps.plugin_handler = with_ai_plugin

    def ai_plugin(allow):
        return [plugin_action('ai-plug', allow_ai=allow)]

    ai_hook, ai_token, _ = action_hook(f, 'AI plugin', ai_plugin(True))
    st.hook_set(ai_hook['id'], paused=1)
    _, ai_reply = await push(f, ai_hook, ai_token)
    _, revoke_error, revoke_code = f.update(ai_hook['id'], {'actions': ai_plugin(False)})
    st.hook_set(ai_hook['id'], paused=0)
    f._kick()
    await f.wait_idle()
    ai_branch = event(st, ai_reply)['branches'][0]
    check(
        'R6 P2-3: an AI grant withdrawn after the event arrived blocks the plugin call (the old '
        'grant is never used)',
        revoke_code == 200 and ai_branch['status'] == 'blocked' and not ai_calls,
        (revoke_code, revoke_error, ai_branch['status'], ai_branch['detail'], ai_calls),
    )
    # R6 P2-4: a block cleared outside the hook (the plugin is back) reruns from one audited button.
    installed = {'on': False}

    def late_plugin(brain, slug, name):
        if slug != 'later-plug':
            return previous(brain, slug, name)
        if not installed['on']:
            return None
        return plugin_entry(lambda env, ctx: {'status': 'completed'})

    f.deps.plugin_handler = late_plugin
    late_hook, late_token, _ = action_hook(f, 'Plugin tắt', [plugin_action('later-plug')])
    _, late_reply = await push(f, late_hook, late_token)
    await f.wait_idle()
    blocked_status = event(st, late_reply)['status']
    installed['on'] = True
    rerun = await cl.post('/webhooks/events/retry_blocked', json={'hook': late_hook['id']})
    rerun_answer = rerun.json()
    await f.wait_idle()
    after = event(st, late_reply)
    audit = st._db.execute(
        'SELECT action FROM audit WHERE hook_id=?', (late_hook['id'],)
    ).fetchall()
    check(
        'R6 P2-4: Retry all blocked reruns a delivery that a missing plugin blocked, once the '
        'plugin is back (with an audit row)',
        blocked_status == 'blocked'
        and rerun_answer.get('queued') == 1
        and after['status'] == 'done'
        and ('retry_blocked',) in [tuple(row) for row in audit],
        (blocked_status, rerun_answer, after['status'], audit),
    )
    unknown_hook = await cl.post('/webhooks/events/retry_blocked', json={'hook': 'wh_nope'})
    check(
        'R6 P2-4: Retry all blocked for a hook that does not exist is 404',
        unknown_hook.status_code == 404,
    )
    f.deps.plugin_handler = previous
    # R6 P2-5: the correlation value is masked in both the list and the detail view.
    corr_hook, corr_token, _ = task_hook(f, 'Tương quan', rules={'correlation': 'email'})
    _, corr_reply = await push(f, corr_hook, corr_token, body({'email': 'lan@example.com'}))
    await f.wait_idle()
    listing = (await cl.get(f"/webhooks/events?hook={corr_hook['id']}")).text
    detail = (await cl.get(f"/webhooks/events/{corr_reply['event_id']}")).text
    check(
        'R6 P2-5: the correlation (an e-mail address here) is masked in the event list and in the '
        'detail view',
        'lan@example.com' not in listing and 'lan@example.com' not in detail,
        (listing[:200], detail[:200]),
    )
    # R6 P2-6: a replay preview treats an unknown delivery as one that may act again, and the
    # confirm checks the revision.
    mx.HTTP['by_host']['amb6.example'] = 504
    amb_hook, amb_token, _ = action_hook(f, 'Phát lại', [http('crm', 'https://amb6.example/in')])
    _, amb_reply = await push(f, amb_hook, amb_token)
    await mx.drain(f)
    amb_branch = event(st, amb_reply)['branches'][0]
    preview_code, preview = f.replay_preview(amb_reply['event_id'])
    f.update(amb_hook['id'], {'name': 'Phát lại 2'})
    confirm_code, confirmed = f.replay_confirm(amb_reply['event_id'], preview.get('revision'))
    check(
        'R6 P2-6: an unknown delivery shows up in may_repeat (it may have acted and would act again)',
        amb_branch['status'] == 'unknown'
        and preview_code == 200
        and preview['may_repeat'] == ['crm'],
        (amb_branch['status'], preview),
    )
    check(
        'R6 P2-6: confirming a preview once the hook has changed is refused (409: preview again)',
        confirm_code == 409,
        (confirm_code, confirmed),
    )
    mx.HTTP['by_host']['amb6.example'] = 200
    # R6 P2-7: a test event tells the receiver so in a header (a raw body has no room for
    # `_naota.test`).
    test_hook, test_token, _ = action_hook(
        f, 'Thử', [http('crm', 'https://test6.example/in', body='raw')]
    )
    mx.HITS.clear()
    test_code, test_answer = await f.test_send(
        {'id': test_hook['id'], 'payload': {'x': 1}, 'confirm': True}
    )
    await f.wait_idle()
    seen = hits_to('test6.example')
    check(
        'R6 P2-7: a test send reaches the receiver carrying X-Naota-Test: 1',
        test_code == 200 and seen and seen[0]['headers'].get('x-naota-test') == '1',
        (test_code, test_answer, seen[:1]),
    )
    await push(f, test_hook, test_token, b'{"x": 2}')
    await f.wait_idle()
    seen = hits_to('test6.example')
    check(
        'R6 P2-7: a real event has no test header',
        len(seen) == 2 and 'x-naota-test' not in seen[1]['headers'],
    )
    # R6 P2-8: deleting a hook closes its events that wait on the owner, and an ingest racing the
    # delete stores nothing.
    del_hook, del_token, _ = action_hook(f, 'Xoá', [http('crm', 'https://amb6.example/in')])
    mx.HTTP['by_host']['amb6.example'] = 504
    _, del_reply = await push(f, del_hook, del_token)
    await mx.drain(f)
    mx.HTTP['by_host']['amb6.example'] = 200
    before_delete = event(st, del_reply)['status']
    removed = dict(st.hook_get(del_hook['id']))
    f.delete(del_hook['id'])
    after_delete = event(st, del_reply)['status']
    count_events = 'SELECT COUNT(*) FROM events'
    events_before = scalar(st, count_events)
    ingest_code, ingest_reply = st.ingest(removed, b'{}', JSON)
    events_after = scalar(st, count_events)
    check(
        'R6 P2-8: the unknown event of a deleted hook is closed (cancelled) rather than left '
        'waiting where no view lists it',
        (before_delete, after_delete) == ('unknown', 'cancelled'),
        (before_delete, after_delete),
    )
    check(
        'R6 P2-8: an ingest for a hook deleted after its token check stores nothing (401)',
        ingest_code == 401 and events_after == events_before,
        (ingest_code, ingest_reply, events_before, events_after),
    )
    # R6 P2-9: a Naota bug while one delivery runs leaves that one unknown; the rest finish.
    split_hook, split_token, _ = action_hook(
        f,
        'Lỗi trong',
        [http('a', 'https://boom.example/in'), http('b', 'https://fine.example/in')],
    )
    real_run_http = ww.webhook_actions.run_http

    async def crash_on_boom(action, ctx, transport=None, resolve=None):
        if 'boom.example' in action['url']:
            raise RuntimeError('bug')
        return await real_run_http(action, ctx, transport, resolve)

    ww.webhook_actions.run_http = crash_on_boom
    try:
        _, split_reply = await push(f, split_hook, split_token)
        await f.wait_idle()
    finally:
        ww.webhook_actions.run_http = real_run_http
    split = states(event(st, split_reply))
    check(
        'R6 P2-9: a crash inside one delivery marks it unknown (it may have acted) and the other '
        'one completes',
        split == {'a': 'unknown', 'b': 'completed'},
        split,
    )
    # R6 P2-10: AI hooks never take the last worker slot, so a code-only hook runs while they are
    # all busy.
    model_gate = asyncio.Event()

    async def waiting_task(brain, text, level):
        await model_gate.wait()
        return 'xong', ''

    previous_task = f.deps.run_task
    f.deps.run_task = waiting_task
    ai_hooks = [task_hook(f, f'AI {n}')[:2] for n in range(ww.WORKER_MAX)]
    code_hook, code_token, _ = action_hook(f, 'Mã', [http('crm', 'https://code6.example/in')])
    try:
        for hook, token in ai_hooks:
            await push(f, hook, token)
        await asyncio.sleep(0.5)
        _, code_reply = await push(f, code_hook, code_token)
        code_status = ''
        for _ in range(100):
            code_status = event(st, code_reply)['status']
            if code_status == 'done':
                break
            await asyncio.sleep(0.02)
        running = scalar(st, "SELECT COUNT(*) FROM events WHERE status='running'")
        check(
            'R6 P2-10: while every AI hook waits on the model, a code-only hook still runs at once '
            f'(AI events running: {running} of {ww.WORKER_MAX} slots)',
            code_status == 'done' and running == ww.WORKER_MAX - 1,
            (code_status, running),
        )
    finally:
        model_gate.set()
        await f.wait_idle()
        f.deps.run_task = previous_task
    # §4, the proof the README points to: the busy timeout is finite, the WAL counts toward the
    # cap, and it is folded back before anything is refused.
    fw = fresh()
    sw = fw.store()
    wal_hook, wal_token, _ = task_hook(fw, 'WAL')
    sw._db.execute('PRAGMA wal_autocheckpoint=0')
    for n in range(30):
        await push(fw, wal_hook, wal_token, body({'i': n, 'pad': 'y' * 20000}), f'w{n}')
    await fw.wait_idle()
    busy_ms = scalar(sw, 'PRAGMA busy_timeout')
    wal_before, used = sw.wal_bytes(), sw.used_bytes()
    counted = wal_before > 0 and used == sw.size_bytes() + wal_before
    saved_cap = ws.DB_MAX_BYTES
    # Over the cap only because of the WAL.
    ws.DB_MAX_BYTES = sw.size_bytes() + wal_before // 2
    try:
        full_before = sw.space_state()['level'] == 'full'
        sw.make_room()
        wal_after = sw.wal_bytes()
        full_after = sw.space_state()['level'] == 'full'
    finally:
        ws.DB_MAX_BYTES = saved_cap
    check(
        '§4: the busy timeout is finite (5 s), the WAL counts toward the cap, and making room '
        'folds the WAL back first',
        busy_ms == 5000 and counted and full_before and wal_after < wal_before and not full_after,
        (busy_ms, wal_before, used, full_before, wal_after, full_after),
    )
    await cl.aclose()


async def fix_review():
    """What the review of the R6 fixes (R7) found."""
    f = fresh()
    st = f.store()
    cl = client(f)

    def keys7(value):
        return keyed_actions(value, 'keys7.example')

    # R7 P2-1: two saves of one hook at the same time; the losing one leaves neither its key nor
    # the old key in the vault.
    tabs_hook, _, _ = action_hook(f, 'Hai tab', keys7('old'))
    vault_name = f"{tabs_hook['id']}/a/crm/X-Key"
    real_seal = f._seal
    seals = []

    def slow_seal(hook):
        sealed = real_seal(hook)
        # A seals first and commits last, so B (arriving after A sealed but before A committed)
        # would otherwise commit first.
        seals.append(1)
        time.sleep(0.6 if len(seals) == 1 else 0.1)
        return sealed

    f._seal = slow_seal
    saves = {}

    def save(label, value):
        saves[label] = f.update(tabs_hook['id'], {'actions': keys7(value), 'revision': 1})

    tab_a = threading.Thread(target=save, args=('a', 'A'))
    tab_b = threading.Thread(target=save, args=('b', 'B'))
    tab_a.start()
    time.sleep(0.05)
    tab_b.start()
    tab_a.join()
    tab_b.join()
    f._seal = real_seal
    save_codes = sorted(result[2] for result in saves.values())
    winner = 'A' if saves['a'][2] == 200 else 'B'
    check(
        'R7 P2-1: of two saves at once one wins (200) and one is refused (409); the vault keeps '
        "the winner's key",
        save_codes == [200, 409]
        and f.vault.get(vault_name) == winner
        and int(st.hook_get(tabs_hook['id'])['revision']) == 2,
        (save_codes, f.vault.get(vault_name), winner),
    )
    # R7 P2-1: a conflict found at commit time (another process) or a failed commit restores the keys.
    real_update = st.hook_update

    def conflict(*args, **kwargs):
        raise ws.Conflict(9)

    st.hook_update = conflict
    _, _, conflict_code = f.update(tabs_hook['id'], {'actions': keys7('C'), 'revision': 2})
    st.hook_update = real_update
    check(
        'R7 P2-1: a conflict at commit puts back the key that was live before the save',
        conflict_code == 409 and f.vault.get(vault_name) == winner,
        (conflict_code, f.vault.get(vault_name)),
    )
    real_put = f.vault.put
    puts = {'n': 0}

    def fail_second_put(name, value):
        puts['n'] += 1
        if puts['n'] == 2:
            raise OSError('disk full')
        return real_put(name, value)

    f.vault.put = fail_second_put
    two_keys = [http('crm', 'https://keys7.example/in', headers={'X-Key': 'D', 'X-Two': 'E'})]
    _, put_error, put_code = f.update(tabs_hook['id'], {'actions': two_keys})
    f.vault.put = real_put
    check(
        'R7 P3: a seal that breaks half way (disk error) restores the key it had already replaced',
        put_code == 400
        and f.vault.get(vault_name) == winner
        and not f.vault.has(f"{tabs_hook['id']}/a/crm/X-Two"),
        (put_code, put_error, f.vault.get(vault_name)),
    )
    # R7 P2-2: deleting the ONLY hook still turns away an ingest that raced the delete.
    f2 = fresh()
    s2 = f2.store()
    only, _, _ = task_hook(f2, 'Duy nhất')
    snapshot = dict(s2.hook_get(only['id']))
    f2.delete(only['id'])
    ingest_code, _ = s2.ingest(snapshot, b'{}', JSON)
    check(
        'R7 P2-2: an ingest racing the delete of the last hook stores nothing (401)',
        ingest_code == 401 and scalar(s2, 'SELECT COUNT(*) FROM events') == 0,
        ingest_code,
    )
    # R7 P2-3: an event still queued when its hook is deleted is cancelled, and retention removes
    # it with its data.
    queued_hook, queued_token, _ = task_hook(f2, 'Đang chờ')
    s2.hook_set(queued_hook['id'], paused=1)
    _, queued = await push(f2, queued_hook, queued_token, body({'email': 'chi.lan@example.com'}))
    f2.delete(queued_hook['id'])
    queued_status = event(s2, queued)['status']
    s2.prune(time.time() + (ws.KEEP_DAYS + 2) * 86400)
    remaining = scalar(s2, 'SELECT COUNT(*) FROM events WHERE id=?', queued['event_id'])
    check(
        'R7 P2-3: a queued event of a deleted hook is cancelled and later removed by retention (no '
        'customer data kept for ever)',
        (queued_status, remaining) == ('cancelled', 0),
        (queued_status, remaining),
    )
    # R7 P2-4: a Naota fault BEFORE sending is retried (nothing left), not parked as "may have acted".
    pre_hook, pre_token, _ = action_hook(f, 'Lỗi trước', [http('crm', 'https://pre7.example/in')])
    real_breaker = st.breaker_open_until
    breaker_calls = {'n': 0}

    def locked_once(*args, **kwargs):
        breaker_calls['n'] += 1
        if breaker_calls['n'] == 1:
            raise RuntimeError('database is locked')
        return real_breaker(*args, **kwargs)

    st.breaker_open_until = locked_once
    mx.HITS.clear()
    _, pre_reply = await push(f, pre_hook, pre_token)
    await f.wait_idle()
    first = event(st, pre_reply)['branches'][0]
    sent_first = len(hits_to('pre7.example'))
    await mx.drain(f)
    st.breaker_open_until = real_breaker
    later = event(st, pre_reply)['branches'][0]
    check(
        'R7 P2-4: an internal fault before sending leaves the delivery waiting for a retry '
        '(nothing went out), and then it runs',
        first['status'] == 'retry' and sent_first == 0 and later['status'] == 'completed',
        (first['status'], first['detail'], sent_first, later['status']),
    )
    # R7 P3: the replay confirm has to carry the previewed revision; a bad value is 400, not 500.
    _, plain_reply = await push(f, pre_hook, pre_token)
    await f.wait_idle()
    replay_url = '/webhooks/events/replay'
    no_revision = await cl.post(replay_url, json={'id': plain_reply['event_id'], 'confirm': True})
    bad_revision = await cl.post(
        replay_url, json={'id': plain_reply['event_id'], 'confirm': True, 'revision': 'abc'}
    )
    check(
        'R7 P3: a replay confirm missing the previewed revision, or with a broken one, is refused '
        '(400)',
        (no_revision.status_code, bad_revision.status_code) == (400, 400),
        (no_revision.status_code, no_revision.text, bad_revision.status_code, bad_revision.text),
    )
    # R7 P3: a correlation on a name field is masked the way that field is.
    name_hook, name_token, _ = task_hook(f, 'Tên', rules={'correlation': 'customer.name'})
    _, name_reply = await push(
        f, name_hook, name_token, body({'customer': {'name': 'Trần Thị Mai'}})
    )
    await f.wait_idle()
    pages = []
    for url in (
        f"/webhooks/events?hook={name_hook['id']}",
        f"/webhooks/events/{name_reply['event_id']}",
        f"/webhooks/events/export?hook={name_hook['id']}",
    ):
        pages.append((await cl.get(url)).text)
    check(
        'R7 P3: a correlation on customer.name is masked in the list, the detail and the export',
        all(not leaked(text, ('Trần Thị Mai', 'Mai')) for text in pages),
        (pages[0][:200], pages[2][:200]),
    )
    # R7 P3: an Apps Script test event says so in the query even when the delivery id travels in
    # a header.
    script = {'kind': 'apps_script', 'url': 'https://script.google.com/macros/s/X/exec'}
    test_ctx = {'delivery_id': 'dlv_1', 'event_id': 'ev_1', 'source': 'test'}
    test_url = wa.target_url(script, test_ctx)
    real_url = wa.target_url(script, dict(test_ctx, source='http'))
    check(
        'R7 P3: an Apps Script test event carries naota_test=1 with no delivery_ref query; a real '
        'event does not',
        test_url.endswith('?naota_test=1') and 'naota_test' not in real_url,
        (test_url, real_url),
    )
    # R7 P3: plugins that may use AI are counted with the AI hooks (they can run long).
    previous = f.deps.plugin_handler

    def with_ai7(brain, slug, name):
        if slug == 'ai7':
            return plugin_entry(lambda env, ctx: {'status': 'completed'}, ai=True)
        return previous(brain, slug, name)

    f.deps.plugin_handler = with_ai7
    ai7_hook, _, _ = action_hook(f, 'AI plugin 7', [plugin_action('ai7', allow_ai=True)])
    check(
        'R7 P3: a hook whose plugin may use AI is kept to the AI share of the worker slots',
        ai7_hook['id'] in f._ai_hook_ids() and pre_hook['id'] not in f._ai_hook_ids(),
    )
    f.deps.plugin_handler = previous
    await cl.aclose()


async def chain_review_two():
    """What the second whole-chain review at ac47dac1 (R8: M1-M3 and M4-M5) found."""
    f = fresh()
    st = f.store()
    cl = client(f)
    count_attempts = 'SELECT COUNT(*) FROM attempts WHERE event_id=?'
    # R8 P1 (M1-M3): a step behind a delivery that will retry later does not spin the event.
    mx.HTTP['by_host']['slow8.example'] = 503
    slow_chain = [
        http('a', 'https://slow8.example/in', retry_safety='idempotent'),
        http('b', 'https://after8.example/in', depends_on=['a']),
    ]
    chain_hook, chain_token, _ = action_hook(f, 'Chuỗi', slow_chain)
    _, chain_reply = await push(f, chain_hook, chain_token)
    await asyncio.sleep(2.0)
    claims = scalar(st, count_attempts, chain_reply['event_id'])
    chain_ev = event(st, chain_reply)
    check(
        'R8 P1: a step waiting on a delivery in retry leaves the event queued for later, with no '
        'claim loop',
        claims <= 2
        and chain_ev['status'] == 'queued'
        and float(chain_ev['next_at']) > time.time() + 20,
        (claims, chain_ev['status']),
    )
    st._db.execute("UPDATE events SET status='cancelled' WHERE id=?", (chain_reply['event_id'],))
    mx.HTTP['by_host']['slow8.example'] = 200
    # R8 P2-1: a replay keeps the business dedup.
    rules = {'filter': leaf('status', 'eq', 1), **dedup_rules('shop_id', 'id')}
    rep_hook, rep_token, _ = action_hook(
        f, 'Phát lại 8', [http('crm', 'https://rep8.example/in')], rules=rules
    )
    mx.HITS.clear()
    first_order = body({'shop_id': 7, 'id': 1, 'status': 1})
    _, holder = await push(f, rep_hook, rep_token, first_order, 'k1')
    _, copy = await push(f, rep_hook, rep_token, first_order, 'k2')
    await f.wait_idle()
    copy_status = event(st, copy)['status']
    _, preview = f.replay_preview(copy['event_id'])
    confirm_code, _ = f.replay_confirm(copy['event_id'], preview.get('revision'))
    await f.wait_idle()
    rep_calls = len(hits_to('rep8.example'))
    check(
        "R8 P2-1: replaying a duplicate names the event that holds the order's key and is "
        'refused; nothing goes out twice',
        copy_status == 'duplicate'
        and preview.get('duplicate_of') == holder['event_id']
        and (confirm_code, rep_calls) == (409, 1),
        (copy_status, preview.get('duplicate_of'), confirm_code, rep_calls),
    )
    second_order = body({'shop_id': 7, 'id': 2, 'status': 4})
    _, skipped = await push(f, rep_hook, rep_token, second_order, 'k3')
    await f.wait_idle()
    looser = dict(rules, filter={'path': 'status', 'op': 'in', 'value': [1, 4]})
    f.update(rep_hook['id'], {'rules': looser})
    _, skipped_preview = f.replay_preview(skipped['event_id'])
    loose_code, _ = f.replay_confirm(skipped['event_id'], skipped_preview.get('revision'))
    await f.wait_idle()
    _, next_copy = await push(f, rep_hook, rep_token, second_order, 'k4')
    await f.wait_idle()
    check(
        "R8 P2-1: a filtered event replayed under looser rules takes the order's key, so the next "
        'copy from the source is a duplicate',
        loose_code == 200 and event(st, next_copy)['status'] == 'duplicate',
        (loose_code, event(st, next_copy)['status']),
    )
    # R8 P2-2: deleting a partly failed event keeps its keys, so the part that worked never repeats.
    mx.HTTP['by_host']['half8b.example'] = 400
    half_hook, half_token, _ = action_hook(
        f,
        'Nửa',
        [http('fwd', 'https://half8a.example/in'), http('fwd2', 'https://half8b.example/in')],
        rules=dedup_rules('id'),
    )
    mx.HITS.clear()
    _, half = await push(f, half_hook, half_token, body({'id': 9}), 'h1')
    await f.wait_idle()
    half_deleted, _ = st.delete_event(half['event_id'])
    resend_code, _ = await push(f, half_hook, half_token, body({'id': 9}), 'h1')
    _, other_key = await push(f, half_hook, half_token, body({'id': 9}), 'h2')
    await f.wait_idle()
    worked_calls = len(hits_to('half8a.example'))
    check(
        'R8 P2-2: after a partly failed event is deleted, the same delivery and the same order are '
        'both duplicates; the part that worked ran only once',
        half_deleted
        and resend_code == 200
        and event(st, other_key)['status'] == 'duplicate'
        and worked_calls == 1,
        (half_deleted, resend_code, worked_calls),
    )
    mx.HTTP['by_host']['half8b.example'] = 200
    # R8 P2-3: a quarantined event is reported (grouped) and kept with its body until the owner acts.
    q_hook, q_token, _ = action_hook(
        f,
        'Cách ly',
        [http('crm', 'https://q8.example/in')],
        notify='errors_only',
        rules=dedup_rules('shop_id', 'id', missing='quarantine'),
    )
    mx.SENT.clear()
    quarantined = []
    for n in range(3):
        _, reply = await push(f, q_hook, q_token, body({'shopId': 7, 'id': n}), f'q{n}')
        quarantined.append(reply['event_id'])
    await f.wait_idle()
    told = [m for m in mx.SENT if 'Cách ly' in m['text'] or 'cách ly' in m['text']]
    st.prune(time.time() + (ws.BODY_KEEP_DAYS + 2) * 86400)
    st.make_room()
    kept = [st.get(eid, True) for eid in quarantined]
    # R9 (review of R8): kept beyond the 7-day body strip of finished events, but inside the usual
    # 30-day retention and the per-hook row cap, so never without bound.
    check(
        'R8 P2-3: three quarantined orders give one grouped notice under errors_only, and every '
        'body outlives the 7-day body strip',
        len(told) == 1 and all(k and k['status'] == 'invalid' and k.get('body') for k in kept),
        (len(told), [k and k['status'] for k in kept]),
    )
    q_deleted, _ = st.delete_event(quarantined[0])
    check('R8 P2-3: the owner is able to delete a quarantined event', q_deleted)
    # R8 P2-4: three-valued logic over items that are partly known and partly not.
    not_any_price = {'filter': {'not': leaf('items[*].price', 'gt', 100, quantifier='any')}}
    item_lists = ([{'price': 5}, {'price': '900'}], [{'price': 5}, {'price': 7}])
    decisions = [
        wr.evaluate(not_any_price, body({'items': items}), JSON)['decision'] for items in item_lists
    ]
    check(
        'R8 P2-4: not(any price > 100) is unknown (filtered) over [5, "900"] and runs over [5, 7]',
        decisions == ['filtered', 'run'],
        decisions,
    )
    # R8 P3: on a new hook X-Request-ID is not a delivery key.
    req_hook, req_token, _ = task_hook(f, 'Req id')
    same_request = {'content-type': JSON, 'x-naota-token': req_token, 'x-request-id': 'r1'}
    first_try = await cl.post(f"/hooks/{req_hook['id']}", content=b'{}', headers=same_request)
    second_try = await cl.post(f"/hooks/{req_hook['id']}", content=b'{}', headers=same_request)
    check(
        'R8 P3: on a new hook two deliveries sharing an X-Request-ID become two events (it names '
        'one attempt only)',
        (first_try.status_code, second_try.status_code) == (202, 202)
        and first_try.json()['event_id'] != second_try.json()['event_id'],
        (first_try.status_code, second_try.status_code, second_try.text[:120]),
    )
    # R8 P1 (M4-M5): the rollback switches off a hook whose AI action needs approval or a condition.
    gated_ai = {
        'id': 'main',
        'kind': 'ai',
        'approve': True,
        'when': leaf('status', 'eq', 1),
    }
    legacy, reasons = wrb.legacy_hook(
        {
            'id': 'wh_x',
            'name': 'AI duyệt',
            'target': 'task',
            'text': 'x',
            'enabled': True,
            'actions': [gated_ai],
        },
        [],
    )
    check(
        'R8 P1: the rollback writes an AI hook with approval or a condition as switched off for '
        'the older build',
        legacy.get('enabled') is False and any('approve' in r for r in reasons),
        (legacy.get('enabled'), reasons),
    )
    # R8 P2-1 (M4-M5): retrying an event held at rollback before triage runs it through the rules.
    held_hook, held_token, _ = action_hook(
        f,
        'Giữ',
        [http('crm', 'https://held8.example/in')],
        rules={'filter': leaf('status', 'eq', 1)},
    )
    st.hook_set(held_hook['id'], paused=1)
    _, held = await push(f, held_hook, held_token, body({'status': 4}))
    st._db.execute("UPDATE events SET status='received' WHERE id=?", (held['event_id'],))
    st.hold_for_rollback([held['event_id']])
    st.hook_set(held_hook['id'], paused=0)
    mx.HITS.clear()
    held_retried, _ = st.retry(held['event_id'])
    f._kick()
    await f.wait_idle()
    check(
        'R8 P2-1: a retry of an event held before triage applies the rules (status 4 is skipped '
        'and nothing is sent)',
        held_retried and event(st, held)['status'] == 'filtered' and not hits_to('held8.example'),
        (held_retried, event(st, held)['status']),
    )
    # R8 P2-3 (M4-M5): errors_only groups failures by their kind, not by their exact words.
    failure_texts = [
        'order 1001: no Zalo thread',
        'order 1002: no Zalo thread',
        'order 1003: no Zalo thread',
        'HTTP 502 from x',
        'HTTP 504 from x',
        'HTTP 502 from x',
    ]
    told = []
    for n, detail in enumerate(failure_texts):
        storm_event = {
            'id': f'ev_s{n}',
            'hook_id': 'wh_storm',
            'status': 'failed',
            'branches': [{'action_id': 'zalo', 'status': 'failed', 'detail': detail}],
        }
        told.append(f._incident({'id': 'wh_storm'}, storm_event)[0])
    check(
        'R8 P2-3: six failures of two kinds (their ids and HTTP codes vary) bring two notices, '
        'not six',
        told == [True, False, False, True, False, False],
        told,
    )
    # R8 P2-4 (M4-M5): the customer keys a shop payload uses are masked, numbers as well.
    masked = wt.mask(
        {
            'ten_khach_hang': 'Lê Văn An',
            'nguoi_nhan': {'ten': 'Bình'},
            'recipient': 'Chi',
            'buyer': {'full': 'Dũng'},
            'cccd': 123456789012,
            'zalo': 84912345678,
            'shop_id': 7,
            'status': 1,
        }
    )
    flat = json.dumps(masked, ensure_ascii=False)
    customer_values = ('Lê Văn An', 'Bình', 'Chi"', 'Dũng', '123456789012', '84912345678')
    check(
        'R8 P2-4: ten_khach_hang, nguoi_nhan, recipient, buyer, a numeric CCCD and a Zalo id are '
        'masked; ids and the status are not',
        not leaked(flat, customer_values) and (masked['shop_id'], masked['status']) == (7, 1),
        flat,
    )
    # R8 P3 (M4-M5): the key overlap stays bounded whatever the client sends.
    signed_hook, _, _ = task_hook(f, 'Ký', verify={'provider': 'github', 'secret': 's' * 20})
    client_overlap = {
        'provider': 'github',
        'secret': '••••',
        'previous_secret': 'x' * 20,
        'previous_until': 4e9,
    }
    f.update(signed_hook['id'], {'verify': client_overlap})
    verify_now = st.hook_get(signed_hook['id']).get('verify') or {}
    overlap_end = float(verify_now.get('previous_until') or 0)
    check(
        'R8 P3: a previous key and an end time sent by the client are ignored (no overlap lasting '
        'until 2096)',
        overlap_end < time.time() + 169 * 3600,
        overlap_end,
    )
    for n in range(5100):
        address = f'10.0.{n // 250}.{n % 250}'
        f._fails.setdefault(address, collections.deque()).append(time.time() - 120)
    f._fails.setdefault('203.0.113.9', collections.deque()).extend([time.time()] * 5)
    f._auth_failed('203.0.113.10', time.time())
    check(
        'R8 P3: past 5,000 addresses only the finished ones are dropped; a live one keeps its count',
        len(f._fails.get('203.0.113.9') or []) == 5 and len(f._fails) < 5000,
        len(f._fails),
    )
    await cl.aclose()


def approval_chain(tag, *, head_host='a', failing_middle=False):
    """a (held for approval) -> b -> c, or with failing_middle: c waiting on both a and x."""
    head = http('a', f'https://{head_host}{tag}.example/in', approve=True)
    if failing_middle:
        return [
            head,
            http('x', f'https://x{tag}.example/in'),
            http('c', f'https://c{tag}.example/in', depends_on=['a', 'x']),
        ]
    return [
        head,
        http('b', f'https://b{tag}.example/in', depends_on=['a']),
        http('c', f'https://c{tag}.example/in', depends_on=['b']),
    ]


async def fix_review_two():
    """What the review of the R8 fixes (R9) found, plus the paths it noticed were untested."""
    f = fresh()
    st = f.store()
    # R9 P1: a chain running through a delivery held for approval does not spin the event.
    chain_hook, chain_token, _ = action_hook(
        f, 'Chuỗi duyệt', approval_chain('9', head_host='appr')
    )
    _, chain_reply = await push(f, chain_hook, chain_token)
    await asyncio.sleep(2.0)
    claims = scalar(st, 'SELECT COUNT(*) FROM attempts WHERE event_id=?', chain_reply['event_id'])
    check(
        'R9 P1: in a -> b -> c with a awaiting approval the event waits, and there is no claim loop',
        claims <= 2 and event(st, chain_reply)['status'] == 'waiting',
        (claims, event(st, chain_reply)['status']),
    )
    # R9 P2-1: deleting an event that every receiver refused (4xx, so nothing acted) frees the order.
    mx.HTTP['by_host']['ref9.example'] = 400
    refused_hook, refused_token, _ = action_hook(
        f, 'Từ chối', [http('crm', 'https://ref9.example/in')], rules=dedup_rules('id')
    )
    _, refused = await push(f, refused_hook, refused_token, body({'id': 5}), 'd1')
    await f.wait_idle()
    refused_deleted, _ = st.delete_event(refused['event_id'])
    mx.HTTP['by_host']['ref9.example'] = 200
    _, resent = await push(f, refused_hook, refused_token, body({'id': 5}), 'd2')
    await f.wait_idle()
    check(
        'R9 P2-1: once an event that only got 4xx refusals is deleted, the order sent again runs '
        '(it is not a duplicate of the deleted one)',
        refused_deleted and event(st, resent)['status'] == 'done',
        (refused_deleted, event(st, resent)['status']),
    )
    # R9 P2-2: quarantines are grouped in every notify mode, and good events in between do not
    # reopen them.
    qrules = quarantine_rules()
    all_hook, all_token, _ = task_hook(f, 'Q all', rules=qrules)
    mx.SENT.clear()
    for n in range(20):
        await push(f, all_hook, all_token, body({'i': n}), f'qa{n}')
    await f.wait_idle()
    notices = quarantine_notices()
    check(
        'R9 P2-2: 20 quarantined events under notify all produce one notice',
        len(notices) == 1,
        len(notices),
    )
    mix_hook, mix_token, _ = action_hook(
        f, 'Q xen', [http('crm', 'https://mix9.example/in')], notify='errors_only', rules=qrules
    )
    mx.SENT.clear()
    for n in range(5):
        await push(f, mix_hook, mix_token, body({'i': n}), f'qb{n}')
        await push(f, mix_hook, mix_token, body({'shop_id': n}), f'ok{n}')
        await f.wait_idle()
    check(
        'R9 P2-2: quarantines mixed with good orders under errors_only give one notice and no '
        "'runs normally again'",
        len(mx.SENT) == 1,
        [m['text'][:60] for m in mx.SENT],
    )
    # R9 P2-3: quarantined bodies never push out valid orders (they are outside the byte quota)
    # and they stay under the row cap.
    big_hook, big_token, _ = action_hook(
        f,
        'Q to',
        [http('crm', 'https://big9.example/in')],
        rules=qrules,
        limits={'backlog_mb': 1, 'body_kb': 512},
    )
    big = b'{"pad": "' + b'x' * 400000 + b'"}'
    big_codes = []
    for n in range(4):
        code, _ = await push(f, big_hook, big_token, big, f'big{n}')
        big_codes.append(code)
        # Quarantined now, so no longer pending; pending bodies do count, and rightly so.
        await f.wait_idle()
    ok_code, _ = await push(f, big_hook, big_token, body({'shop_id': 1}), 'good')
    check(
        'R9 P2-3: four 400 KB quarantined bodies on a 1 MB hook do not turn away the next valid '
        'order',
        big_codes == [202] * 4 and ok_code == 202,
        (big_codes, ok_code),
    )
    saved_cap = ws.KEEP_IGNORED_PER_HOOK
    ws.KEEP_IGNORED_PER_HOOK = 2
    try:
        # Jump past the window that protects recent events.
        st.prune(time.time() + ws.RECENT_KEEP_S + 60)
    finally:
        ws.KEEP_IGNORED_PER_HOOK = saved_cap
    invalid_left = scalar(
        st, "SELECT COUNT(*) FROM events WHERE hook_id=? AND status='invalid'", big_hook['id']
    )
    check(
        'R9 P2-3: quarantined events stay within the per-hook row cap',
        invalid_left <= 2,
        invalid_left,
    )
    # R9 P3: amounts and counts stay readable while identity numbers are masked.
    masked = wt.mask(
        {
            'shipping_fee': 30000,
            'bill_total': 450000,
            'customer': {'total_orders': 4, 'phone': 912345678},
            'cccd': 123456789012,
        }
    )
    check(
        'R9 P3: shipping_fee, bill_total and a count keep their values; a phone and a CCCD number '
        'are masked',
        (masked['shipping_fee'], masked['bill_total'], masked['customer']['total_orders'])
        == (30000, 450000, 4)
        and not leaked(str(masked), ('912345678', '123456789012')),
        masked,
    )
    # R9 P3: a running event whose hook is deleted mid-run dispatches nothing further.
    mid_hook, mid_token, _ = action_hook(f, 'Xoá giữa', [http('crm', 'https://mid9.example/in')])
    st.hook_set(mid_hook['id'], paused=1)
    _, mid = await push(f, mid_hook, mid_token)
    await f.wait_idle()
    st.hook_set(mid_hook['id'], paused=0)
    st._db.execute("UPDATE events SET status='queued', next_at=0 WHERE id=?", (mid['event_id'],))
    claimed = st.claim('probe')
    if claimed and claimed['id'] != mid['event_id']:
        claimed = None
    branches = None
    if claimed:
        plan = [{'id': 'crm', 'kind': 'http'}]
        branches = st.branches_init(mid['event_id'], claimed['fence'], plan, wa.delivery_id)
    st.forget_hook(mid_hook['id'])
    dispatched = True
    if claimed:
        dispatched = st.branch_dispatch(mid['event_id'], claimed['fence'], 'crm')
    check(
        'R9 P3: once the hook is deleted mid-run, its next delivery is not dispatched',
        claimed and branches is not None and dispatched is False,
        (bool(claimed), dispatched),
    )
    # R9 P3: Retry all blocked clears the dispatch mark on the event.
    missing_hook, missing_token, _ = action_hook(f, 'Chặn 9', [plugin_action('missing9')])
    _, missing = await push(f, missing_hook, missing_token)
    await f.wait_idle()
    st._db.execute('UPDATE events SET dispatched_at=5 WHERE id=?', (missing['event_id'],))
    st.hook_set(missing_hook['id'], paused=1)
    st.unblock(missing_hook['id'])
    mark = scalar(st, 'SELECT dispatched_at FROM events WHERE id=?', missing['event_id'])
    check("R9 P3: Retry all blocked clears the event's dispatch mark", mark == 0, mark)
    # R9 P3: a plugin call that never came back ends as unknown at the deadline, never a silent wait.
    real_busy = ww.webhook_actions.plugin_busy
    ww.webhook_actions.plugin_busy = lambda delivery: True
    try:
        stuck_hook, stuck_token, _ = action_hook(
            f, 'Plugin treo', [plugin_action('poscake-zalo', handler='order_received')]
        )
        _, stuck = await push(f, stuck_hook, stuck_token, body({'id': 1}))
        await f.wait_idle()
        first_status = event(st, stuck)['branches'][0]['status']
        st._db.execute(
            'UPDATE deliveries SET deadline=?, next_at=0 WHERE event_id=?',
            (time.time() - 1, stuck['event_id']),
        )
        st._db.execute('UPDATE events SET next_at=0 WHERE id=?', (stuck['event_id'],))
        f._kick()
        await f.wait_idle()
        final = event(st, stuck)['branches'][0]
    finally:
        ww.webhook_actions.plugin_busy = real_busy
    check(
        'R9 P3: a plugin call that never returned waits (retry) and then ends unknown at the '
        'deadline',
        first_status == 'retry' and final['status'] == 'unknown',
        (first_status, final['status'], final['detail']),
    )
    # R9 P3: the rollback keeps an AI hook on when its extra fields are empty or false.
    legacy, reasons = wrb.legacy_hook(
        {
            'id': 'wh_y',
            'name': 'AI',
            'target': 'task',
            'text': 'x',
            'enabled': True,
            'actions': [{'id': 'main', 'kind': 'ai', 'approve': False, 'when': None}],
        },
        [],
    )
    check(
        'R9 P3: an AI action with approve false and no condition stays on for the older build',
        legacy.get('enabled') is True and not reasons,
        (legacy.get('enabled'), reasons),
    )


async def fix_review_three():
    """What the review of the R9 fixes (R10) found, plus the paths it noticed were untested."""
    f = fresh()
    st = f.store()
    # R10 coverage: approving the held head of a chain runs the rest; a delivery that is doomed
    # AND behind a held one is cancelled rather than left pending.
    chain_hook, chain_token, _ = action_hook(f, 'Chuỗi 10', approval_chain('10'))
    _, chain_reply = await push(f, chain_hook, chain_token)
    await f.wait_idle()
    approved, _ = st.approve(chain_reply['event_id'], 'a', 'approve')
    f._kick()
    await mx.drain(f)
    chain_states = states(event(st, chain_reply))
    check(
        'R10: approving the held head of a -> b -> c runs b and then c',
        approved and chain_states == {'a': 'completed', 'b': 'completed', 'c': 'completed'},
        (approved, chain_states),
    )
    mx.HTTP['by_host']['x10.example'] = 400
    doomed_hook, doomed_token, _ = action_hook(
        f, 'Doomed', approval_chain('10', failing_middle=True)
    )
    _, doomed = await push(f, doomed_hook, doomed_token)
    await mx.drain(f)
    doomed_states = states(event(st, doomed))
    check(
        'R10 P3: a delivery behind one held and one failed delivery is cancelled',
        doomed_states.get('c') == 'cancelled',
        doomed_states,
    )
    mx.HTTP['by_host']['x10.example'] = 200
    # R10 P1: a failed AI run may still have acted, so deleting its event keeps the order's keys.
    by_id = dedup_rules('id')
    ai_hook, ai_token, _ = task_hook(f, 'AI lỗi', rules=by_id)
    saved_answer = mx.MODEL['answer']
    mx.MODEL['answer'] = ('', 'engine timed out mid-turn')
    calls_before = mx.MODEL['calls']
    _, ai_first = await push(f, ai_hook, ai_token, body({'id': 1}), 'ai1')
    await f.wait_idle()
    ai_status = event(st, ai_first)['status']
    ai_deleted, _ = st.delete_event(ai_first['event_id'])
    mx.MODEL['answer'] = saved_answer
    _, ai_again = await push(f, ai_hook, ai_token, body({'id': 1}), 'ai2')
    await f.wait_idle()
    model_calls = mx.MODEL['calls'] - calls_before
    check(
        'R10 P1: a failed AI run counts as maybe acted: once it is deleted, the resent order is a '
        'duplicate and the model is not called a second time',
        ai_status == 'failed'
        and ai_deleted
        and event(st, ai_again)['status'] == 'duplicate'
        and model_calls == 1,
        (ai_status, ai_deleted, event(st, ai_again)['status'], model_calls),
    )
    # R10 P2-2: a delivery dispatched without attempt rows (carried over from an older store)
    # counts as maybe acted.
    mx.HTTP['by_host']['v6.example'] = 400
    v6_hook, v6_token, _ = action_hook(f, 'v6', [http('crm', 'https://v6.example/in')], rules=by_id)
    _, v6_first = await push(f, v6_hook, v6_token, body({'id': 2}), 'v1')
    await f.wait_idle()
    st._db.execute('DELETE FROM delivery_attempts WHERE event_id=?', (v6_first['event_id'],))
    v6_deleted, _ = st.delete_event(v6_first['event_id'])
    mx.HTTP['by_host']['v6.example'] = 200
    _, v6_again = await push(f, v6_hook, v6_token, body({'id': 2}), 'v2')
    await f.wait_idle()
    check(
        'R10 P2-2: a migrated delivery (dispatched, no attempt rows) keeps the keys after its '
        'event is deleted',
        v6_deleted and event(st, v6_again)['status'] == 'duplicate',
        (v6_deleted, event(st, v6_again)['status']),
    )
    # R10 P2-3: a hook id that comes back (imported again) drops its tombstone and runs.
    back_hook, back_token, _ = action_hook(
        f, 'Sống lại', [http('crm', 'https://again10.example/in')]
    )
    stored = dict(st.hook_get(back_hook['id']))
    f.delete(back_hook['id'])
    st.hook_insert(stored)
    mx.HITS.clear()
    back_code, back_reply = await push(f, back_hook, back_token)
    await asyncio.sleep(1.0)
    await f.wait_idle()
    back_attempts = scalar(
        st, 'SELECT COUNT(*) FROM attempts WHERE event_id=?', back_reply['event_id']
    )
    check(
        'R10 P2-3: a re-inserted hook id runs its events (no tombstone and no dispatch loop)',
        back_code == 202
        and event(st, back_reply)['status'] == 'done'
        and back_attempts <= 2
        and hits_to('again10.example'),
        (back_code, event(st, back_reply)['status'], back_attempts),
    )
    # R10 P2-4: a quarantine notice that could not be queued goes out with the next sweep (it is
    # never marked as told while unsent).
    qr = quarantine_rules()
    lost_hook, lost_token, _ = task_hook(f, 'Q mất', rules=qr)
    real_enqueue = f._enqueue
    enqueue_calls = {'n': 0}

    async def enqueue_fails_once(*args, **kwargs):
        enqueue_calls['n'] += 1
        if enqueue_calls['n'] == 1:
            raise RuntimeError('database is locked')
        return await real_enqueue(*args, **kwargs)

    f._enqueue = enqueue_fails_once
    mx.SENT.clear()
    try:
        await push(f, lost_hook, lost_token, body({'x': 1}))
        await f.wait_idle()
    except Exception:
        pass
    await f.sweep()
    f._enqueue = real_enqueue
    notices = quarantine_notices()
    check(
        'R10 P2-4: a quarantine notice whose first queueing failed is sent with the next sweep',
        len(notices) == 1,
        len(notices),
    )
    # R10 P3: new rules close the quarantine incident, so the next break is reported at once.
    f.update(lost_hook['id'], {'rules': dict(qr, mapping={'x': 'x'})})
    mx.SENT.clear()
    await push(f, lost_hook, lost_token, body({'x': 2}))
    await f.wait_idle()
    notices = quarantine_notices()
    check(
        'R10 P3: once the rules change, the next quarantine is reported again',
        len(notices) == 1,
        len(notices),
    )
    # R10 P2-5: numbers inside a person's block are masked unless they are amounts or counts.
    masked = wt.mask(
        {
            'customer': {
                'so_dien_thoai': 912345678,
                'dob': 19900115,
                'total_orders': 4,
                'id_number': 7788,
            },
            'contact': {'number': 84123456},
            'whatsapp': 84999888777,
            'order_number': 1001,
            'bill_total': 50000,
        }
    )
    flat = json.dumps(masked)
    check(
        "R10 P2-5: a phone, a birth date and an id number inside a person's block are masked; "
        'counts, order numbers and totals are not',
        not leaked(flat, ('912345678', '19900115', '7788', '84123456', '84999888777'))
        and masked['customer']['total_orders'] == 4
        and (masked['order_number'], masked['bill_total']) == (1001, 50000),
        flat,
    )
    # R10 P3: filtered events never push quarantined ones out of the row cap.
    busy_hook, busy_token, _ = task_hook(
        f, 'Lọc nhiều', rules=dict(qr, filter=leaf('keep', 'eq', 1))
    )
    _, kept_reply = await push(f, busy_hook, busy_token, body({'keep': 1}), 'qq')
    kept_id = kept_reply['event_id']
    for n in range(4):
        await push(f, busy_hook, busy_token, body({'shop_id': n, 'keep': 0}), f'ff{n}')
    await f.wait_idle()
    saved_cap = ws.KEEP_IGNORED_PER_HOOK
    ws.KEEP_IGNORED_PER_HOOK = 2
    try:
        st.prune(time.time() + ws.RECENT_KEEP_S + 60)
    finally:
        ws.KEEP_IGNORED_PER_HOOK = saved_cap
    kept_status = (st.get(kept_id) or {}).get('status')
    check(
        'R10 P3: four filtered events do not prune the quarantined one under a cap of 2',
        kept_status == 'invalid',
        kept_status,
    )
    # R10 coverage: who holds a business key, as the store sees it: a key past its TTL still
    # holds while its event has not run yet.
    st._db.execute(
        'INSERT OR REPLACE INTO biz_keys(brain, scope, bkey, event_id, hook_id, created_at, '
        "expires_at) VALUES('/b1','hook:x:v1','k10',?, 'x', 0, 1)",
        (chain_reply['event_id'],),
    )
    holders = []
    for status in ('queued', 'done'):
        st._db.execute('UPDATE events SET status=? WHERE id=?', (status, chain_reply['event_id']))
        holders.append(st.biz_key_holder('/b1', 'hook:x:v1', 'k10'))
    check(
        'R10: biz_key_holder keeps an expired key while its event is queued and lets go once it ran',
        holders == [chain_reply['event_id'], ''],
        tuple(holders),
    )


async def fix_review_four():
    """What the review of the R10 fixes (R11) found, and the rounds after it."""
    f = fresh()
    # R11 P2: amount words count only as whole words, so a bank account, a tax code or an ID
    # document number is masked.
    masked = wt.mask(
        {
            'customer': {
                'name': 'An',
                'bank_account': 190312345678,
                'account_number': 1903123456,
                'tax_code': 79201234567,
                'so_giay_to': 79201234568,
                'postcode': 700001,
                'total_orders': 4,
                'shippingCost': 15000,
            },
            'shipping_fee': 30000,
            'order_number': 1001,
        }
    )
    flat = json.dumps(masked)
    hidden = ('190312345678', '1903123456', '79201234567', '79201234568', '700001')
    check(
        'R11 P2: bank_account, account_number, tax_code, so_giay_to and postcode under a person '
        'are masked; total_orders, shippingCost, shipping_fee and order_number are not',
        not leaked(flat, hidden)
        and (masked['customer']['total_orders'], masked['customer']['shippingCost']) == (4, 15000)
        and (masked['shipping_fee'], masked['order_number']) == (30000, 1001),
        flat,
    )
    # R12 P1 (review of R11): an identity key masks every number below it; plain words are not
    # amounts.
    nested = wt.mask(
        {
            'customer': {'custom_fields': [{'name': 'CCCD', 'value': 79123456789}]},
            'contact': {'phone': {'value': 84912345678}},
            'buyer': {'tax_number': 312345678, 'taxNo': 312345679},
            'order': {'bank_fee': 12000, 'hotel_nights': 3, 'hotel': 'Rex'},
            'shop': {'tel': '0912345678'},
        }
    )
    nested_flat = json.dumps(nested, ensure_ascii=False)
    hidden = ('79123456789', '84912345678', '312345678', '312345679', '0912345678')
    order_part = nested['order']
    check(
        "R12 P1: a CCCD in a name/value custom field, a phone's value and tax numbers are masked; "
        'a bank fee and hotel nights are not; `tel` counts as a whole word (hotel is no phone)',
        not leaked(nested_flat, hidden)
        and (order_part['bank_fee'], order_part['hotel_nights'], order_part['hotel'])
        == (12000, 3, 'Rex'),
        nested_flat,
    )
    # R13 (review of R12): payloads are masked by an allowlist; in what a shop really sends only
    # safe values stay readable.
    order = {
        'shop_id': 7,
        'id': 1001,
        'status': 1,
        'status_name': 'Đã xác nhận',
        'inserted_at': '2026-10-19T10:00:00',
        'total_price': 350000,
        'shipping_fee': 30000,
        'tel1': 912345678,
        'telno': 912345679,
        'telefono': 912345670,
        'ma_so_thue': 312345678,
        'custom_fields': [
            {'name': 'CCCD', 'value': 79123456789},
            {'name': 'STK', 'value': 19034567890123},
        ],
        'bank_account': {'owner': 'NGUYEN VAN A', 'number': 1903},
        'customer': {'id': 55, 'name': 'Lê Thị Hoa', 'total_orders': 4},
        'items': [
            {
                'name': 'Nước mắm',
                'sku': 'NM-1',
                'quantity': 2,
                'price': 120000,
                'customer_name': 'Hoa',
            }
        ],
        'note': 'giao giờ hành chính',
        'hotel_nights': 2,
    }
    shown = wt.mask_payload(order)
    shown_flat = json.dumps(shown, ensure_ascii=False)
    secrets = (
        '912345678',
        '912345679',
        '912345670',
        '312345678',
        '79123456789',
        '19034567890123',
        'NGUYEN VAN A',
        'Lê Thị Hoa',
        'giao giờ',
        '"Hoa"',
    )
    leaks = leaked(shown_flat, secrets)
    check(
        "R13 P1: tel1, telno, telefono, ma_so_thue, a name/value custom field, a bank account's "
        'owner, the customer and a customer name inside an item are hidden in the masked payload',
        not leaks,
        leaks,
    )
    top = ('shop_id', 'id', 'status', 'inserted_at', 'total_price', 'shipping_fee')
    item = shown['items'][0]
    check(
        'R13: ids, statuses, times, amounts, counts and product names stay readable',
        [shown[k] for k in top] == [7, 1001, 1, order['inserted_at'], 350000, 30000]
        and shown['customer']['total_orders'] == 4
        and [item[k] for k in ('name', 'sku', 'quantity', 'price')]
        == ['Nước mắm', 'NM-1', 2, 120000],
        shown_flat,
    )
    sys.path.insert(0, str(ROOT / 'tools'))
    import webhook_capture as capture

    scrubbed = capture.scrub(order)
    scrubbed_flat = json.dumps(scrubbed, ensure_ascii=False)
    tool_secrets = (
        '912345678',
        '312345678',
        '79123456789',
        '19034567890123',
        'NGUYEN VAN A',
        'Lê Thị Hoa',
    )
    check(
        'R13 P1: the capture tool hides the same values (keeping shape and types) and keeps the '
        'same safe ones',
        not leaked(scrubbed_flat, tool_secrets)
        and scrubbed['items'][0]['name'] == 'Nước mắm'
        and scrubbed['tel1'] == 0,
        scrubbed_flat,
    )
    # R14 (review of R13): a text that stays still loses any e-mail or phone inside it; bearer
    # links are hidden; a captured fixture keeps the paths the rules read (never an identity
    # path), so it reaches the real event's decision.
    stripe = {
        'data': {
            'object': {
                'client_reference_id': 'jane.doe@gmail.com',
                'mode': 'subscription',
                'hosted_invoice_url': 'https://invoice.stripe.com/i/acct?s=ap',
                'metadata': {'order': 'goi 0912 345 678', 'reference_code': '079123456789'},
            }
        },
        'created_at': '2026-10-19T10:00:00Z',
        'tags': 'wholesale, vip',
        'money_to_collect': 350000,
        'order_status_url': 'https://shop.example/1/orders/abc/authenticate?key=zz',
        'phone': '0912345678',
    }
    stripe_view = json.dumps(wt.mask_payload(stripe), ensure_ascii=False)
    bearer_bits = (
        'jane.doe',
        '0912 345 678',
        '079123456789',
        'authenticate?key',
        'invoice.stripe.com',
    )
    check(
        'R14 P1: an e-mail or a phone inside a kept text is masked, bearer links are hidden and a '
        'timestamp stays whole',
        not leaked(stripe_view, bearer_bits) and '2026-10-19T10:00:00Z' in stripe_view,
        stripe_view,
    )

    def restore(doc, rules):
        paths = capture.rule_paths(rules)
        operands = capture.rule_operands(rules)
        return capture.restore_paths(capture.scrub(doc), doc, paths, operands)

    rules14 = {
        'filter': {
            'all': [
                leaf('data.object.mode', 'eq', 'subscription'),
                leaf('tags', 'contains', 'wholesale'),
                leaf('money_to_collect', 'gt', 0),
                leaf('phone', 'exists'),
            ]
        }
    }
    fixture, kept, refused = restore(stripe, rules14)
    verdict = wr.evaluate(wr.validate(rules14), json.dumps(fixture).encode(), JSON)['decision']
    check(
        'R14 P2: the fixture keeps the rule paths (mode, tags, money_to_collect), refuses the phone '
        'path, and comes to the same decision as the real event',
        verdict == 'run'
        and refused == ['phone']
        and fixture['phone'] != '0912345678'
        and sorted(kept) == ['data.object.mode', 'money_to_collect', 'tags'],
        (verdict, kept, refused),
    )
    # R15 (review of R14): a restore never brings back links, names, e-mails or whole objects;
    # Decimals are masked without crashing; `$.` paths restore.
    raw15 = json.dumps(
        {
            'order_status_url': 'https://s/x/authenticate?key=SECRETKEY',
            'data': {
                'object': {
                    'hosted_invoice_url': 'https://invoice.stripe.com/i/live_abc',
                    'customer_email': 'an@x.com',
                }
            },
            'billing_details': {'name': 'Nguyen Van An'},
            'client_reference_id': 'an.nguyen@gmail.com',
            'shipping_address': {'latitude': 10.7769},
            'tags': 'vip',
            'line_items': [{'name': 'Mắm', 'properties': {'value': 'For Hoa 0912345678'}}],
        }
    ).encode()
    doc15, _ = wr.parse_payload(raw15, JSON)
    rules15 = {
        'mapping': {
            'u': 'order_status_url',
            'i': 'data.object.hosted_invoice_url',
            'n': 'billing_details.name',
        },
        'filter': {
            'all': [leaf('client_reference_id', 'exists'), leaf('$.tags', 'contains', 'vip')]
        },
        'schema': {'fields': {'data.object': {'type': 'object'}, 'line_items': {'type': 'array'}}},
    }
    fixture15, kept15, refused15 = restore(doc15, rules15)
    fixture15_text = json.dumps(fixture15, ensure_ascii=False, default=str)
    never_back = ('SECRETKEY', 'live_abc', 'Nguyen Van An', 'an.nguyen', 'an@x.com', '0912345678')
    check(
        'R15 P1: a restore never writes back a bearer link, a customer name, an e-mail or a whole '
        'object; `$.tags` is restored',
        not leaked(fixture15_text, never_back)
        and fixture15['tags'] == 'vip'
        and '$.tags' in kept15,
        (fixture15_text, kept15, refused15),
    )
    view15 = json.dumps(wt.mask_payload(doc15), ensure_ascii=False, default=str)
    check(
        'R15 P1: a Decimal coordinate under the shipping address is masked in the view and set to '
        'zero in the fixture',
        '10.7769' not in view15 and fixture15['shipping_address']['latitude'] == 0,
        (view15[:200], fixture15['shipping_address']),
    )
    cl = client(f)
    float_hook, float_token, _ = task_hook(f, 'Số thực')
    _, float_reply = await push(f, float_hook, float_token, raw15)
    await f.wait_idle()
    detail = await cl.get(f"/webhooks/events/{float_reply['event_id']}")
    check(
        'R15 P2: the masked detail view of a payload with floats answers 200 (no Decimal crash) '
        'with the coordinate hidden',
        detail.status_code == 200 and '10.7769' not in detail.text,
        (detail.status_code, detail.text[:200]),
    )
    await cl.aclose()
    # R16 (review of R15): camelCase identity keys, a name nested in an item's destination, free
    # text under a safe word, and a restore that the phone masking would change.
    d16 = {
        'nationalId': 79123456789,
        'identityNumber': 7912345678,
        'idCard': 'B1234567',
        'idNumber': 'C7654321',
        'order_id': 55,
        'status': 'paid',
        'order_title': 'Don 5 - Nguyen Van An',
        'note': '',
        'line_items': [
            {
                'name': 'Mắm',
                'price': 100,
                'destination_location': {'name': 'Nguyen Van An'},
                'variation_info': {'name': '500ml', 'barcode': '8936012345678'},
            }
        ],
    }
    masked16 = wt.mask_payload(d16)
    text16 = json.dumps(masked16, ensure_ascii=False)
    first_line = masked16['line_items'][0]
    check(
        'R16 P1: nationalId, identityNumber, idCard, idNumber, the destination name inside an '
        "item and free text under `order` are hidden; ids, statuses and the product's names stay",
        not leaked(text16, ('79123456789', '7912345678', 'B1234567', 'C7654321', 'Nguyen Van An'))
        and (masked16['order_id'], masked16['status']) == (55, 'paid')
        and (first_line['name'], first_line['variation_info']['name']) == ('Mắm', '500ml'),
        text16,
    )
    barcode_path = 'line_items[*].variation_info.barcode'
    rules16 = {
        'filter': {
            'all': [
                leaf(barcode_path, 'eq', '8936012345678', quantifier='any'),
                leaf('note', 'empty'),
            ]
        }
    }
    fixture16, kept16, refused16 = restore(d16, rules16)
    check(
        'R16 P2: a value the phone masking would change (a barcode) is never written, even when '
        "it equals the owner's constant (it could be a customer number the owner listed): it is "
        'reported as not kept; an empty text stays empty',
        barcode_path in refused16
        and fixture16['note'] == ''
        and '8936012345678' not in json.dumps(fixture16),
        (kept16, refused16, fixture16['note']),
    )
    bare, _, bare_refused = capture.restore_paths(capture.scrub(d16), d16, [barcode_path], {})
    check(
        'R16 P2: with no such constant, a value the phone masking would change is reported as not '
        'kept',
        bare_refused == [barcode_path] and '8936012345678' not in json.dumps(bare),
        bare_refused,
    )
    # R17 (review of R16): restores follow the allowlist (Vietnamese form keys), time words keep
    # only times, and card, Facebook and conversation ids are identity.
    form17, _ = wr.parse_payload(
        b'ho_va_ten=Nguyen Thi Linh&ten=Linh&message=Toi ten Linh o 12 Le Loi&status=new',
        'application/x-www-form-urlencoded',
    )
    rules17 = {
        'schema': {'fields': {'ho_va_ten': {'type': 'string', 'required': True}}},
        'mapping': {'ten_khach': 'ho_va_ten', 'ten': 'ten'},
        'filter': {'all': [leaf('message', 'contains', 'Linh'), leaf('status', 'eq', 'new')]},
    }
    fixture17, kept17, refused17 = restore(form17, rules17)
    fixture17_text = json.dumps(fixture17, ensure_ascii=False)
    check(
        'R17 P1: a name under ho_va_ten or ten is never restored (it is listed as not kept); the '
        "customer's message is written as the owner's own constant and never as their words",
        not leaked(fixture17_text, ('Nguyen Thi Linh', '12 Le Loi'))
        and fixture17['message'] == 'Linh'
        and sorted(kept17) == ['message', 'status']
        and sorted(refused17) == ['ho_va_ten', 'ten'],
        (fixture17, kept17, refused17),
    )
    masked17 = wt.mask_payload(
        {
            'time_send': 'Giao sau 5h tai 12 Le Loi',
            'created_at': '2026-10-19 10:00:00 +0700',
            'created_by': 'Nguyen Van A',
            'card': {'exp_month': 12, 'exp_year': 2030},
            'fb_id': 123456789,
            'conversation_id': '1234_5678',
        }
    )
    text17 = json.dumps(masked17, ensure_ascii=False)
    check(
        'R17 P3: a time word keeps only a time; created_by, the card expiry, fb_id and '
        'conversation_id are hidden',
        not leaked(text17, ('12 Le Loi', 'Nguyen Van A', '2030', '123456789', '1234_5678'))
        and masked17['created_at'] == '2026-10-19 10:00:00 +0700',
        text17,
    )

    # R18 (review of R17): a constant is written only when every condition on the path answers
    # the same on it as on the real value, and never one the e-mail or phone masking would change.
    def on_message(op, value):
        return {'path': 'message', 'op': op, 'value': value}

    operand_cases = (
        ('toi muon mua linh chi', [on_message('contains', 'Linh')]),
        ('Toi ten Linh', [on_message('starts_with', 'Linh')]),
        ('Đơn gấp giao chiều', [on_message('starts_with', 'Đơn'), on_message('contains', 'gấp')]),
        ('Linh oi', [on_message('contains', 'Linh'), on_message('ne', 'Linh')]),
        ('an.nguyen@gmail.com', [on_message('in', ['an.nguyen@gmail.com', 'khac'])]),
    )
    operands = [capture._operand_text(raw, conditions) for raw, conditions in operand_cases]
    check(
        'R18 P2: case, starts_with, two conditions and ne either keep the real decision or are '
        'not kept; a listed e-mail is never written',
        all(text not in (None, 'Linh') for text in operands[:2])
        and operands[2] == 'Đơn gấp'
        and operands[3] is None
        and operands[4] is not None
        and '@' not in operands[4],
        operands,
    )
    status_view = wt.mask_payload({'status': 'paid', 'status_reason': 'Toi muon huy vi giao cham'})
    check(
        'R18 P3: a status code is shown while a sentence under a status word is hidden',
        status_view['status'] == 'paid'
        and 'Toi muon huy' not in json.dumps(status_view, ensure_ascii=False),
        status_view,
    )
    # Startup: main registers the webhook routes lazily, and that table has to match the routes
    # of the feature itself.
    feature_routes = [(r.path, sorted(r.methods)[0], r.name) for r in f.router.routes]
    check(
        "startup: webhook_lazy.ROUTES lists the feature's routes with the same order, methods and "
        'names',
        list(wl.ROUTES) == feature_routes,
        [pair for pair in zip(wl.ROUTES, feature_routes) if pair[0] != pair[1]][:3],
    )
    lazy_app = FastAPI()
    lazy = wl.register(lazy_app, {})
    lazy._feat = f
    lazy._endpoints = {r.name: r.endpoint for r in f.router.routes}
    audit_before = len(f.store().audit_rows(limit=1000))
    lazy_transport = httpx.ASGITransport(app=lazy_app)
    async with httpx.AsyncClient(transport=lazy_transport, base_url='http://t') as lazy_client:
        head = await lazy_client.head('/webhooks/events/export', params={'raw': 1})
        listing = await lazy_client.get('/webhooks')
    check(
        'startup P3: HEAD on a lazy GET route answers 405 and writes no audit row, while GET is '
        'answered by the feature',
        head.status_code == 405
        and len(f.store().audit_rows(limit=1000)) == audit_before
        and listing.status_code == 200,
        (head.status_code, listing.status_code),
    )
    # R11 P3: two events of one hook reported at the same moment make one incident notice.
    race_hook, race_token, _ = task_hook(f, 'Đua', rules=quarantine_rules())
    st = f.store()
    race_ids = []
    for n in range(2):
        _, reply = await push(f, race_hook, race_token, body({'i': n}), f'race{n}')
        race_ids.append(reply['event_id'])
    await f.wait_idle()
    st._db.execute('DELETE FROM meta WHERE k=?', (f"qinc:{race_hook['id']}",))
    st._db.execute('DELETE FROM notifications')
    mx.SENT.clear()
    racing = [st.get(eid) for eid in race_ids]
    await asyncio.gather(*(f._notify(dict(ev, fence=None)) for ev in racing))
    notices = quarantine_notices()
    check(
        'R11 P3: two quarantines reported in the same instant make one notice',
        len(notices) == 1,
        len(notices),
    )


async def main():
    for section in (
        rules_and_triage,
        receiving,
        store_and_delivery,
        rollback_cycle,
        privacy_and_ops,
        plugin_fairness,
        second_round,
        whole_chain,
        fix_review,
        chain_review_two,
        fix_review_two,
        fix_review_three,
        fix_review_four,
    ):
        await section()


if __name__ == '__main__':
    asyncio.run(main())
    if fails:
        print(f'\nFAIL {len(fails)}: ' + '; '.join(fails))
        sys.exit(1)
    print('\nOK - test_webhook_spec_review: all pass')
