"""Checks for tools/webhook_capture.py, the bridge to spec §16.6.

A stored delivery is exported as a masked fixture (same shape and value types, with no customer
data and no credential), and a hook configuration can then be checked against such fixtures.
Run the file directly or through tests/run.py.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import re
import sys
import tempfile
from pathlib import Path

import test_webhook_spec_matrix as mx  # noqa: E402  (the harness; its main() runs only as a script)
import webhook_rules as wr  # noqa: E402
import webhook_triggers as wt  # noqa: E402

sys.path.insert(0, str(ROOT / 'tools'))
import webhook_capture as wc  # noqa: E402

failures = []
REAL_ORDER_FIXTURE = (
    ROOT / 'tests' / 'fixtures' / 'webhooks' / 'captured' / 'poscake-order-create.json'
)
CUSTOMER_DETAILS = ('Nguyễn Lan', '0912345678', '0987654321', 'lan@example.com', '12 Lê Lợi')
# Keys whose values belong to staff accounts rather than to the order itself.
STAFF_WORDS = {'editor', 'creator', 'seller', 'care', 'marketer', 'mkter', 'staff', 'user', 'agent'}


def check(name, cond, them=''):
    if cond:
        print('ok   ' + name)
        return
    print('FAIL ' + name + (f'  [{them}]' if them else ''))
    failures.append(name)


async def close_feature(feature):
    """Let queued runs finish, then release the store so its files can be read or removed."""
    await feature.wait_idle()
    feature.store().close()
    feature._store = None


def first_decision(rules, fixture_paths):
    return wc.check(rules, [str(path) for path in fixture_paths])


async def export_and_check():
    workdir = Path(tempfile.mkdtemp(prefix='wh-capture-'))
    feature = mx.make(workdir)
    hook, token, _ = feature.create(
        '/b1', name='POSCake', target='task', text='x', rules=mx.SPEC_RULES
    )
    order = dict(
        mx.ORDER,
        shipping_address={'line1': '12 Lê Lợi', 'phone': '0912345678'},
        total=350000,
        note='giao giờ hành chính, gọi chị Lan 0987654321 hoặc lan@example.com',
    )
    delivery_headers = {
        'content-type': 'application/json',
        'x-request-id': 'req-9',
        'user-agent': 'POSCake-Webhook/1.0',
    }
    body = json.dumps(order, ensure_ascii=False).encode()
    _, reply = await feature.accept(
        hook['id'], token, body, 'application/json', 'cap-1', headers=delivery_headers
    )
    await close_feature(feature)

    exported_path = workdir / 'captured' / 'poscake-order.json'
    exported = wc.export(workdir, reply['event_id'], 'run', exported_path)
    exported_text = exported_path.read_text(encoding='utf-8')
    leaked = [detail for detail in CUSTOMER_DETAILS if detail in exported_text]
    check('export: no customer name, phone, e-mail or address in the fixture', not leaked, leaked)
    payload = exported['payload']
    check(
        'export: the shape and the types the rules read are kept (ids, status, item names, number types)',
        payload['id'] == 1001
        and payload['status'] == 1
        and payload['shop_id'] == 7
        and isinstance(payload['total'], int)
        and [item['name'] for item in payload['items']]
        == [item['name'] for item in mx.ORDER['items']]
        and isinstance(payload['shipping_address']['phone'], str),
        payload,
    )
    kept_headers = exported['headers']
    check(
        'export: the headers are the ones Naota keeps, no token',
        'x-naota-token' not in json.dumps(kept_headers).lower()
        and kept_headers.get('user-agent') == 'POSCake-Webhook/1.0',
        kept_headers,
    )

    config_path = workdir / 'hook.json'
    config_path.write_text(json.dumps({'rules': mx.SPEC_RULES}), encoding='utf-8')
    results = wc.check({'rules': mx.SPEC_RULES}, [exported_path])
    check(
        "check: the captured order gets the decision it expects under the hook's rules",
        results[0]['ok'] and results[0]['decision'] == 'run',
        results,
    )
    mismatched_path = workdir / 'captured' / 'poscake-wrong.json'
    mismatched = dict(json.loads(exported_text), expect='filtered')
    mismatched_path.write_text(json.dumps(mismatched, ensure_ascii=False), encoding='utf-8')
    exit_code = wc.main(
        ['check', '--config', str(config_path), str(exported_path), str(mismatched_path)]
    )
    check('check: a fixture whose expected decision differs fails the run (exit 1)', exit_code == 1)


def staff_values(payload):
    """Every non-blank string found under a staff-related key, as {json path: length}."""
    found = {}

    def visit(value, path, under_staff):
        if isinstance(value, dict):
            for key, child in value.items():
                visit(child, f'{path}.{key}', under_staff or bool(wt._key_words(key) & STAFF_WORDS))
        elif isinstance(value, list):
            for position, child in enumerate(value):
                visit(child, f'{path}[{position}]', under_staff)
        elif under_staff and isinstance(value, str) and value and set(value) != {'x'}:
            found[path] = len(value)

    visit(payload, '$', False)
    return found


def product_filter(name_path):
    return {
        'path': name_path,
        'op': 'contains',
        'value': 'SanPhamMau',
        'quantifier': 'any',
        'case_sensitive': False,
        'reason': 'product_not_found',
    }


def check_real_capture():
    """What the first REAL POSCake delivery (event_type create) taught us, pinned down."""
    staff_id = 'abafe6f1-1708-4eda-896a-e180520504e5'  # an invented staff account id
    masked = wt.mask_payload(
        {
            'id': 739,
            'creator': {'id': staff_id},
            'editor_id': staff_id,
            'assigning_seller_id': staff_id,
            'last_editor': {'id': staff_id},
            'items': [{'assigning_seller': {'id': staff_id}}],
        }
    )
    check(
        'masked view: a staff account id (creator, editor, seller) is hidden, the order id still shows',
        not any(piece in json.dumps(masked) for piece in ('abafe6f', '4eda', '896a'))
        and masked['id'] == 739,
        masked,
    )
    fixture_text = REAL_ORDER_FIXTURE.read_text(encoding='utf-8')
    capture = json.loads(fixture_text)
    check(
        'real capture: POSCake sends no signature and no custom header (content-type and user-agent only)',
        sorted(capture['headers']) == ['content-type', 'user-agent'],
        capture['headers'],
    )
    contact_or_link = re.findall(
        r'[\w.+-]+@[\w-]+\.[\w.]+|\b0\d{9}\b|pke\.gg/\w+|pancake-auth|order_id=\d+', fixture_text
    )
    check(
        'real capture: no e-mail, phone number, payment or tracking link left in the fixture',
        not contact_or_link,
        contact_or_link,
    )
    leftover_staff = staff_values(capture['payload'])
    check(
        'real capture: no staff account id or other value left under editor, creator or seller (review)',
        not leftover_staff,
        leftover_staff,
    )
    real_field_rules = {
        'rules': {
            'filter': {
                'all': [
                    {'path': 'event_type', 'op': 'eq', 'value': 'create'},
                    product_filter('items[*].variation_info.name'),
                ]
            },
            'dedup': {
                'policy_version': 1,
                'business_paths': ['shop_id', 'id', 'status'],
                'ttl_s': 604800,
                'missing': 'quarantine',
            },
            'correlation': 'id',
        }
    }
    results = first_decision(real_field_rules, [REAL_ORDER_FIXTURE])
    check(
        'real capture: rules on the real field names (event_type, items[*].variation_info.name) run the order',
        results[0]['ok'] and results[0]['decision'] == 'run',
        results,
    )
    spec_field_rules = {
        'rules': {
            'filter': {
                'all': [
                    {'path': 'status', 'op': 'eq', 'value': 1},
                    product_filter('items[*].name'),
                ]
            }
        }
    }
    results = first_decision(spec_field_rules, [REAL_ORDER_FIXTURE])
    check(
        "real capture: the spec's illustrative names (status 1, items[*].name) would ignore every real new order",
        results[0]['decision'] == 'filtered',
        results,
    )


async def check_prompt_gets_whole_order():
    """A hook whose prompt decides from the order's fields needs the whole order. The AI run used
    to read only the first 8000 characters of the pretty-printed body, which cut a one-item
    POSCake order before its id and total."""
    order = json.loads(REAL_ORDER_FIXTURE.read_text(encoding='utf-8'))['payload']
    order['items'] = order['items'] * 4  # four items, still well under the body cap
    prompts = []

    async def record_prompt(brain, text, level):
        prompts.append(text)
        return '[SILENT]', ''

    workdir = Path(tempfile.mkdtemp(prefix='wh-prompt-'))
    feature = mx.make(workdir, run_task=record_prompt)
    hook, token, _ = feature.create(
        '/b1', name='Mọi nguồn', target='task', text='Đọc trạng thái đơn rồi làm theo.'
    )
    oversized = {'long_text_0287': 'x' * 70000}
    for key, document in (('p-1', order), ('p-2', oversized)):
        body = json.dumps(document, ensure_ascii=False).encode()
        status, reply = await feature.accept(hook['id'], token, body, 'application/json', key)
        check(f'prompt: event {key} accepted', status == 202, (status, reply))
    await close_feature(feature)

    order_prompt = next((text for text in prompts if '"event_type"' in text), '')
    check(
        'prompt: a four-item POSCake order reaches the AI whole (order id, total, every item, no cut)',
        '"id": 739' in order_prompt
        and '"total_price"' in order_prompt
        and order_prompt.count('"variation_info"') == 4
        and 'đã cắt' not in order_prompt,
        len(order_prompt),
    )
    shared_rules = wr.validate(
        {
            'dedup': {
                'business_paths': ['shop_id', 'id', 'status'],
                'ttl_s': 604800,
                'missing': 'accept',
            },
            'correlation': 'id',
        }
    )
    foreign_event = wr.evaluate(
        shared_rules,
        b'{"type": "contact.subscribed", "data": {"email": "a@example.com"}}',
        'application/json',
    )
    poscake_event = wr.evaluate(shared_rules, json.dumps(order).encode(), 'application/json')
    check(
        "one webhook for every source (guide §3): another platform's event runs, a POSCake order gets its key",
        foreign_event['decision'] == 'run'
        and not foreign_event.get('business_key')
        and poscake_event['decision'] == 'run'
        and bool(poscake_event.get('business_key')),
        (foreign_event['decision'], poscake_event['decision']),
    )
    oversized_prompt = next((text for text in prompts if '"long_text_0287"' in text), '')
    check(
        'prompt: a body past the limit is cut with a note saying so, not silently',
        'đã cắt' in oversized_prompt and len(oversized_prompt) < 45000,
        len(oversized_prompt),
    )


async def run_all():
    await export_and_check()
    check_real_capture()
    await check_prompt_gets_whole_order()


if __name__ == '__main__':
    asyncio.run(run_all())
    if failures:
        print(f'\nFAIL {len(failures)}: ' + '; '.join(failures))
        sys.exit(1)
    print('\nOK - test_webhook_capture: all pass')
