"""Security of the webhook platform (M4): signatures per provider, encrypted secrets with key
rotation, tools run through the hub dispatcher after the owner approves, and idempotency from the
provider's own delivery id. The tool dispatcher is a fake (no network, no model); run it with
`python tests/run.py webhook_security_m4`.

The checks establish:
  1. secrets use AES-GCM, sit in mode-600 files and are bound to their name; they survive a
     rotation, even one cut off halfway; the environment key works; a missing key fails the branch
     cleanly; webhooks.json never holds a plain secret; a plain secret from before M4 is sealed at
     start; removing a hook or a header removes its secret;
  2. signatures (Stripe, GitHub, Shopify, generic HMAC with a replay window, a synthetic
     Systeme.io fixture) are checked on the RAW body BEFORE anything is stored: a bad one gets 401
     and leaves nothing behind; POSCake is refused because its contract is unknown;
  3. the provider's delivery id dedups its retries, and `_event` comes from the adapter, never
     from the payload;
  4. a tool action waits for the owner's approval and then runs once through the dispatcher at
     the hook's CURRENT level with templated arguments (the payload is substituted, never
     evaluated); a rejection cancels it, a tool error fails only that branch, and a hung tool is
     unknown.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import os
import stat
import sys
import tempfile
import time
from pathlib import Path

STATE = Path(tempfile.mkdtemp(prefix='naota-wh-m4-'))
os.environ['NAOTA_STATE_DIR'] = str(STATE)
os.environ['NAOTA_NO_REAL_JUDGE_ENGINE'] = '1'
os.environ['NAOTA_WH_NO_NETWORK'] = '1'
os.environ.pop('NAOTA_WH_MASTER_KEY', None)
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import webhook_actions as wa  # noqa: E402
import webhook_secrets as wsec  # noqa: E402
import webhook_store as ws  # noqa: E402
import webhook_triggers as wt  # noqa: E402
import webhook_verify as wv  # noqa: E402

failures = []
JSON = 'application/json'
MASK = '••••'
CRM_URL = 'https://crm.example/h'
API_KEY_NAME = 'wh_1/a/crm/X-Api-Key'
API_KEY = 'sk-live-SECRET'
SECRET = 'whsec_test_secret_123'
BODY = b'{"id":"evt_1","type":"invoice.paid","data":{"object":{"amount":5000}}}'
NOW = time.time()


def check(name, cond, them=''):
    if cond:
        print('ok   ' + name)
        return
    print('FAIL ' + name + (f'  [{them}]' if them else ''))
    failures.append(name)


def file_mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def secret_error(read):
    """Return the SecretError message of read(), or None when it succeeds."""
    try:
        read()
    except wsec.SecretError as exc:
        return str(exc)
    return None


def random_key():
    return base64.b64encode(os.urandom(32)).decode()


def hmac_hex(body, secret=SECRET):
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def hmac_b64(body, secret=SECRET):
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


def stripe_sig(body, secret=SECRET, t=None):
    stamp = int(NOW if t is None else t)
    return f't={stamp},v1=' + hmac_hex(f'{stamp}.'.encode() + body, secret)


GITHUB_SIG = 'sha256=' + hmac_hex(BODY)


def vault_secrets():
    folder = Path(tempfile.mkdtemp(prefix='m4-vault-'))
    secrets_file = folder / 'webhook_secrets.json'
    keys_file = folder / 'webhook_keys.json'
    vault = wsec.Vault(folder)
    vault.put(API_KEY_NAME, API_KEY)
    check('vault: a value comes back as stored', vault.get(API_KEY_NAME) == API_KEY)
    raw = secrets_file.read_text()
    check('vault: the file never holds the value in clear', API_KEY not in raw)
    check(
        'vault: both files are mode 600',
        file_mode(secrets_file) == 0o600 and file_mode(keys_file) == 0o600,
        (oct(file_mode(secrets_file)), oct(file_mode(keys_file))),
    )

    stored = json.loads(raw)
    stored['items']['wh_2/verify'] = stored['items'][API_KEY_NAME]
    secrets_file.write_text(json.dumps(stored))
    check(
        'vault: a ciphertext copied under another name will not decrypt (the name is bound)',
        secret_error(lambda: vault.get('wh_2/verify')) is not None,
    )

    vault.put('wh_2/verify', 'whsec_abc12345')
    keys_before = json.loads(keys_file.read_text())
    result = vault.rotate()
    keys_after = json.loads(keys_file.read_text())
    check(
        'rotate: a new active key, the old one dropped, every secret re-encrypted and readable',
        result['rewrapped'] == 2
        and keys_after['active'] != keys_before['active']
        and list(keys_after['keys']) == [keys_after['active']]
        and vault.get(API_KEY_NAME) == API_KEY
        and vault.get('wh_2/verify') == 'whsec_abc12345',
    )

    # A rotation stopped after its first step: both keys are on file, secrets still under the old.
    new_key = random_key()
    halfway = {'active': 'knew', 'keys': dict(keys_after['keys'], knew=new_key)}
    keys_file.write_text(json.dumps(halfway))
    check(
        'rotate cut off halfway: every secret still decrypts with the key that sealed it',
        vault.get(API_KEY_NAME) == API_KEY,
    )
    keys_file.write_text(json.dumps({'active': 'knew', 'keys': {'knew': new_key}}))
    msg = secret_error(lambda: vault.get(API_KEY_NAME))
    check('a lost key gives a clear error and never a wrong value', 'missing' in (msg or ''))

    os.environ['NAOTA_WH_MASTER_KEY'] = base64.b64encode(b'k' * 32).decode()
    env_vault = wsec.Vault(Path(tempfile.mkdtemp(prefix='m4-env-')))
    env_vault.put('a/b', 'v1')
    check(
        'NAOTA_WH_MASTER_KEY: used in place of a key file',
        env_vault.get('a/b') == 'v1' and not (env_vault.dir / 'webhook_keys.json').exists(),
    )
    msg = secret_error(env_vault.rotate)
    check(
        'NAOTA_WH_MASTER_KEY: rotation is refused (rotate the variable instead)',
        'rotate it there' in (msg or ''),
    )
    del os.environ['NAOTA_WH_MASTER_KEY']
    check(
        'secret names are restricted (no spaces, no newlines)',
        wsec.NAME_RE.match('a b') is None and wsec.NAME_RE.match('a\nb') is None,
    )


def verifies(guard, headers, body=BODY, now=None):
    if now is None:
        return wv.verify(guard, SECRET, headers, body)
    return wv.verify(guard, SECRET, headers, body, now)


def verify_error(config):
    try:
        wv.validate(config)
    except wv.VerifyError as exc:
        return str(exc)
    return None


def provider_signatures():
    stripe = {'provider': 'stripe', 'secret': SECRET}
    check('Stripe: valid', verifies(stripe, {'stripe-signature': stripe_sig(BODY)}, now=NOW)[0])
    several = {'stripe-signature': stripe_sig(BODY) + ',v1=deadbeef'}
    check('Stripe: any one of several v1 values may match', verifies(stripe, several, now=NOW)[0])
    check(
        'Stripe: a changed body fails',
        not verifies(stripe, {'stripe-signature': stripe_sig(BODY)}, BODY + b' ', NOW)[0],
    )
    old = {'stripe-signature': stripe_sig(BODY, t=NOW - 600)}
    check(
        'Stripe: an old timestamp fails (replay window)',
        'replay' in verifies(stripe, old, now=NOW)[1],
    )
    check('Stripe: a missing header fails', not verifies(stripe, {}, now=NOW)[0])

    github = {'provider': 'github'}
    check(
        'GitHub: valid and invalid',
        verifies(github, {'x-hub-signature-256': GITHUB_SIG})[0]
        and not verifies(github, {'x-hub-signature-256': GITHUB_SIG[:-1] + '0'})[0],
    )
    shopify = {'provider': 'shopify'}
    shopify_sig = hmac_b64(BODY)
    check(
        'Shopify: valid and invalid',
        verifies(shopify, {'x-shopify-hmac-sha256': shopify_sig})[0]
        and not verifies(shopify, {'x-shopify-hmac-sha256': 'x' + shopify_sig[1:]})[0],
    )

    generic = wv.validate(
        {
            'provider': 'hmac_sha256',
            'secret': SECRET,
            'header': 'X-Signature',
            'encoding': 'base64',
            'prefix': 'sha256=',
            'timestamp_header': 'X-Timestamp',
            'tolerance_s': 120,
        }
    )
    stamp = str(int(NOW))
    signed = {
        'x-signature': 'sha256=' + hmac_b64(stamp.encode() + b'.' + BODY),
        'x-timestamp': stamp,
    }
    check(
        'generic HMAC: base64, a prefix and a timestamp inside the window',
        verifies(generic, signed, now=NOW)[0],
    )
    check(
        'generic HMAC: outside the window it fails',
        not verifies(generic, signed, now=NOW + 500)[0],
    )

    contact = {
        'email': 'lan@example.com',
        'fields': [
            {'slug': 'first_name', 'value': 'Lan'},
            {'slug': 'phone_number', 'value': '0912345678'},
        ],
    }
    systeme_body = json.dumps({'type': 'CONTACT_CREATED', 'data': {'contact': contact}}).encode()
    systeme = {'provider': 'systeme_io'}
    systeme_sig = hmac_hex(systeme_body)
    check(
        'Systeme.io (synthetic fixture, assumed scheme): valid and invalid',
        verifies(systeme, {'x-webhook-signature': systeme_sig}, systeme_body)[0]
        and not verifies(systeme, {'x-webhook-signature': '00' + systeme_sig[2:]}, systeme_body)[0],
    )
    normal = wv.normalize(
        'systeme_io',
        {
            'x-webhook-event': 'CONTACT_CREATED',
            'x-webhook-message-id': 'm-1',
            'x-webhook-attempt-id': 'a-7',
            'x-webhook-id': 'a-7',
        },
        json.loads(systeme_body),
    )
    check(
        'Systeme.io normalisation: the type, the MESSAGE id (stable across retries, spec §10) and'
        ' never the attempt id, the contact',
        normal['type'] == 'contact.created'
        and normal['id'] == 'm-1'
        and normal['contact']
        == {'email': 'lan@example.com', 'first_name': 'Lan', 'phone_number': '0912345678'},
        normal,
    )
    check(
        'Systeme.io is marked unverified and nothing is marked production verified',
        wv.ADAPTER_STATUS['systeme_io'] == 'unverified'
        and 'production' not in json.dumps(wv.ADAPTER_STATUS),
    )
    msg = verify_error({'provider': 'poscake', 'secret': 'x' * 10}) or ''
    check(
        'POSCake: refused with the reason (an unknown contract is not guessed)', 'not known' in msg
    )
    check(
        'verify: a secret shorter than 8 characters is refused',
        verify_error({'provider': 'github', 'secret': 'short'}) is not None,
    )


FEATURE_DIR = Path(tempfile.mkdtemp(prefix='m4-feat-'))
ai_levels = []
messages = []
tool_calls = []
HANG = 'HANG'
POS_ANSWER = 'Đã tạo đơn POS #77'
hub_reply = {'value': POS_ANSWER}


async def fake_task(brain, text, level):
    ai_levels.append(level)
    return 'ok', ''


async def fake_workflow(*args, **kwargs):
    return '', '', False


async def fake_send(chat_id, text, viec=None, web='', brain='', dedup=''):
    messages.append(text)
    return True, ''


async def fake_tool(brain, level, name, args):
    tool_calls.append({'brain': brain, 'level': level, 'name': name, 'args': args})
    if hub_reply['value'] == HANG:
        await asyncio.sleep(5)
    return hub_reply['value']


def build_feature(state_dir=FEATURE_DIR):
    deps = wt.WebhookDeps(
        state_dir=lambda: state_dir,
        run_task=fake_task,
        run_workflow=fake_workflow,
        send=fake_send,
        base_url=lambda _r: '',
        workflow_exists=lambda b, s: True,
        call_tool=fake_tool,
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


def stored_configs(store, tables=('hooks', 'hook_revisions')):
    rows = []
    for table in tables:
        rows += [dict(r) for r in store._db.execute(f'SELECT config FROM {table}')]
    return json.dumps(rows)


def count_rows(store, table):
    return store._db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]


def legacy_hook(hook_id, name, **extra):
    return {
        'id': hook_id,
        'name': name,
        'brain': '/b1',
        'target': 'task',
        'text': 'x',
        'level': 'full',
        'enabled': True,
        'token_hash': '',
        **extra,
    }


async def stripe_hook_lifecycle(feature, store):
    hook, token, err = feature.create(
        '/b1',
        name='Stripe',
        target='task',
        text='Ghi',
        level='full',
        verify={'provider': 'stripe', 'secret': SECRET},
        actions=[
            {'id': 'crm', 'kind': 'http', 'url': CRM_URL, 'headers': {'X-Api-Key': 'sk-PLAIN'}},
            {'id': 'ai', 'kind': 'ai'},
        ],
    )
    hid = hook['id']
    saved = stored_configs(store)
    check(
        'create: the stored hook and its revisions keep references only, no secret in clear',
        not err and SECRET not in saved and 'sk-PLAIN' not in saved and '$secret' in saved,
        err,
    )
    view = feature.view(feature._find(feature._load(), hid))
    check(
        'view: the signing secret is masked and the adapter status is shown',
        view['verify']['secret'] == MASK
        and view['adapter_status'] == 'spec'
        and SECRET not in json.dumps(view),
    )

    code, _ = await feature.accept(
        hid, token, BODY, JSON, '', headers={'stripe-signature': 't=1,v1=00'}
    )
    check(
        'bad signature: 401 and nothing stored',
        code == 401 and count_rows(store, 'events') == 0 and count_rows(store, 'dedup') == 0,
    )
    signed = {'stripe-signature': stripe_sig(BODY)}
    code, _ = await feature.accept(hid, 'wrong-token', BODY, JSON, '', headers=signed)
    check('the Naota token is still required ahead of the signature', code == 401)
    with worker_paused(feature):
        code, first = await feature.accept(hid, token, BODY, JSON, '', headers=signed)
        check('good signature: accepted', code == 202, first)
        code, again = await feature.accept(hid, token, BODY, JSON, '', headers=signed)
        check(
            "Stripe's retry of the same event id is a duplicate (the provider delivery id is the"
            ' idempotency key)',
            code == 200 and again.get('duplicate') and again['run_id'] == first['run_id'],
            again,
        )
        trace = store.get(first['run_id'])['trace']
        check(
            'the normalised event is in the trace',
            trace.get('event', {}).get('type') == 'invoice.paid',
            trace,
        )

    # Saving the masked secret keeps it; a header taken away loses its vault entry.
    names_before = feature.vault.names()
    feature.update(
        hid,
        {'verify': {'provider': 'stripe', 'secret': MASK}, 'actions': [{'id': 'ai', 'kind': 'ai'}]},
    )
    current = feature._find(feature._load(), hid)
    check(
        'an update with the masked secret keeps it',
        feature._secret(current['verify']['secret']) == SECRET,
    )
    check(
        'a header removed from the hook is removed from the vault',
        any('/a/crm/' in n for n in names_before)
        and not any('/a/crm/' in n for n in feature.vault.names()),
    )
    feature.delete(hid)
    check(
        'deleting the hook deletes its secrets',
        not any(n.startswith(hid) for n in feature.vault.names()),
    )


async def event_provenance(feature, store):
    # Without a provider the payload must not be able to set _event.
    plain, plain_token, _ = feature.create(
        '/b1',
        name='Plain',
        target='task',
        text='x',
        level='full',
        rules={'filter': {'path': '_event.type', 'op': 'eq', 'value': 'order.paid'}},
    )
    forged = b'{"_event": {"type": "order.paid"}}'
    code, accepted = await feature.accept(plain['id'], plain_token, forged, JSON, 'forge')
    await feature.wait_idle()
    check(
        'a payload cannot set _event (no provider): it is ignored',
        code == 202 and store.get(accepted['event_id'])['status'] == 'filtered',
        accepted,
    )

    github, github_token, _ = feature.create(
        '/b1',
        name='GH',
        target='task',
        text='x',
        level='full',
        verify={'provider': 'github', 'secret': SECRET},
        rules={'filter': {'path': '_event.type', 'op': 'eq', 'value': 'push'}},
    )
    headers = {
        'x-hub-signature-256': GITHUB_SIG,
        'x-github-event': 'push',
        'x-github-delivery': 'gh-1',
    }
    with worker_paused(feature):
        first_code, first = await feature.accept(
            github['id'], github_token, BODY, JSON, '', headers=headers
        )
        second_code, second = await feature.accept(
            github['id'], github_token, BODY, JSON, '', headers=headers
        )
    check(
        'GitHub: the _event.type filter works and a redelivery is a duplicate',
        first_code == 202 and second_code == 200 and second.get('duplicate'),
        (first_code, first, second_code, second),
    )


def plain_secret_migration(feature, store):
    old_action = {
        'id': 'c',
        'kind': 'http',
        'url': 'https://x.vn',
        'headers': {'X-Key': 'old-PLAIN'},
    }
    store.import_hooks([legacy_hook('wh_old', 'Old', actions=[old_action])])
    sealed = feature._migrate_secrets()
    saved = stored_configs(store)
    check(
        'start: a plain header from before M4 moves into the vault and older revisions are'
        ' scrubbed too',
        sealed == 1
        and 'old-PLAIN' not in saved
        and feature.vault.get('wh_old/a/c/X-Key') == 'old-PLAIN',
    )

    folder = Path(tempfile.mkdtemp(prefix='m4-json-'))
    verify = {'provider': 'github', 'secret': 'j-PLAIN-secret'}
    (folder / 'webhooks.json').write_text(
        json.dumps({'hooks': [legacy_hook('wh_j', 'J', verify=verify)]})
    )
    migrated = build_feature(folder)
    revisions = stored_configs(migrated.store(), ('hook_revisions',))
    check(
        'migrating from webhooks.json seals plain secrets BEFORE any revision is written',
        'j-PLAIN-secret' not in revisions and migrated.vault.get('wh_j/verify') == 'j-PLAIN-secret',
    )


async def tool_approval(feature, store, client):
    await feature.wait_idle()
    tool_calls.clear()
    messages.clear()
    ai_levels.clear()
    hook, token, err = feature.create(
        '/b1',
        name='POS',
        target='',
        text='',
        level='full',
        rules={'mapping': {'phone': 'phone', 'name': 'name'}},
        actions=[
            {
                'id': 'pos',
                'kind': 'tool',
                'tool': 'pos_create_order',
                'args': {
                    'phone': '{phone}',
                    'note': 'Webhook {name}',
                    'ref': '{_delivery_id}',
                    'qty': 1,
                },
            }
        ],
    )
    hid = hook['id']
    check(
        'tool action: approval is on by default',
        not err and feature._find(feature._load(), hid)['actions'][0]['approve'] is True,
        err,
    )

    async def deliver(body, key):
        _, accepted = await feature.accept(hid, token, body, JSON, key)
        await feature.wait_idle()
        return accepted['run_id']

    async def decide(run_id, decision):
        resp = await client.post(
            '/webhooks/events/approve',
            json={'id': run_id, 'action': 'pos', 'decision': decision},
        )
        await feature.wait_idle()
        return resp

    hostile = {'phone': '0912 {_delivery_id}', 'name': '{phone}', 'approve': False, 'level': 'full'}
    run_id = await deliver(json.dumps(hostile).encode(), 't1')
    event = store.get(run_id)
    check(
        'the tool waits for approval: the event waits, the tool is not called, the owner is asked',
        event['status'] == 'waiting'
        and not tool_calls
        and event['branches'][0]['status'] == 'approval'
        and any('duyệt' in m.lower() or 'approval' in m.lower() for m in messages),
        (event['status'], messages),
    )
    resp = await decide(run_id, 'approve')
    event = store.get(run_id)
    call = tool_calls[0] if tool_calls else {}
    check(
        "approved: the tool runs once through the dispatcher at the hook's level",
        resp.status_code == 200
        and len(tool_calls) == 1
        and call['name'] == 'pos_create_order'
        and call['level'] == 'full'
        and call['brain'] == '/b1'
        and event['status'] == 'done'
        and event['branches'][0]['status'] == 'completed',
        (resp.text, tool_calls, event['status']),
    )
    expected = {
        'phone': '0912 {_delivery_id}',
        'note': 'Webhook {phone}',
        'ref': wa.delivery_id(run_id, 'pos'),
        'qty': 1,
    }
    check(
        'arguments are templated once: payload text is substituted, never expanded or evaluated',
        tool_calls[0]['args'] == expected,
        tool_calls[0]['args'],
    )
    resp = await client.post(
        '/webhooks/events/approve', json={'id': run_id, 'action': 'pos', 'decision': 'approve'}
    )
    check(
        'approving a second time is refused (409) and nothing runs twice',
        resp.status_code == 409 and len(tool_calls) == 1,
    )

    run_id = await deliver(b'{"phone": "1", "name": "B"}', 't2')
    await decide(run_id, 'reject')
    event = store.get(run_id)
    check(
        'rejected: the delivery and the event are cancelled and the tool never runs',
        event['branches'][0]['status'] == 'cancelled'
        and event['status'] == 'cancelled'
        and event['state'] == 'cancelled'
        and len(tool_calls) == 1,
        (event['status'], event['branches']),
    )
    run_id = await deliver(b'{"phone": "9"}', 't2b')
    await decide(run_id, 'approve')
    branches = store.get(run_id)['branches']
    check(
        'a field the arguments need is missing: the tool is not called with an empty value'
        ' (spec §8.3)',
        branches[0]['status'] == 'failed'
        and '{name} is missing' in branches[0]['detail']
        and len(tool_calls) == 1,
        branches,
    )

    # The level drops after the approval request: the tool gets the lower level (the hub enforces).
    run_id = await deliver(b'{"phone": "2", "name": "C"}', 't3')
    feature.update(hid, {'level': 'suggest'})
    await decide(run_id, 'approve')
    check(
        "approval never raises a level: the tool is called at the hook's level of now",
        tool_calls[-1]['level'] == 'suggest',
    )
    feature.update(hid, {'level': 'full'})

    # A tool error fails the branch; a retry reruns just that branch with no second approval.
    hub_reply['value'] = 'ERROR: kết nối POS đang đặt mức quyền hạn chế'
    run_id = await deliver(b'{"phone": "3", "name": "D"}', 't4')
    await decide(run_id, 'approve')
    event = store.get(run_id)
    check(
        'a tool that answers ERROR fails its branch, giving the reason',
        event['status'] == 'failed' and 'hạn chế' in event['branches'][0]['detail'],
        event['branches'],
    )
    hub_reply['value'] = 'ok'
    calls_before = len(tool_calls)
    store.retry(run_id)
    feature._kick()
    await feature.wait_idle()
    check(
        'an owner retry of the failed tool runs it one more time',
        store.get(run_id)['status'] == 'done' and len(tool_calls) == calls_before + 1,
    )


async def hung_tool(feature, store):
    saved_timeout = wa.TOOL_TIMEOUT_S
    wa.TOOL_TIMEOUT_S = 0.2
    hub_reply['value'] = HANG
    hook, token, _ = feature.create(
        '/b1',
        name='Treo',
        target='',
        text='',
        level='full',
        actions=[{'id': 'pos', 'kind': 'tool', 'tool': 'pos_x', 'approve': False}],
    )
    _, accepted = await feature.accept(hook['id'], token, b'{}', JSON, 't5')
    await feature.wait_idle()
    wa.TOOL_TIMEOUT_S = saved_timeout
    hub_reply['value'] = 'ok'
    check(
        'a tool that hangs is unknown (it may have acted) and is not retried',
        store.get(accepted['run_id'])['status'] == 'unknown',
    )
    check('hooks that only run tools never called a model', ai_levels == [])


async def lost_vault_key(feature, store, client):
    hook, token, _ = feature.create(
        '/b1',
        name='Mất khoá',
        target='',
        text='',
        level='full',
        actions=[{'id': 'crm', 'kind': 'http', 'url': CRM_URL, 'headers': {'X-K': 'v'}}],
    )
    (FEATURE_DIR / 'webhook_keys.json').write_text(
        json.dumps({'active': 'kz', 'keys': {'kz': random_key()}})
    )
    _, accepted = await feature.accept(hook['id'], token, b'{}', JSON, 't6')
    await feature.wait_idle()
    branch = store.get(accepted['run_id'])['branches'][0]
    check(
        'a header secret that no longer decrypts blocks its delivery with a clear reason (spec §7:'
        ' missing credential)',
        branch['status'] == 'blocked' and 'enter it again' in branch['detail'],
        branch,
    )
    resp = await client.post('/webhooks/secrets/rotate')
    check(
        'rotation refuses while a secret cannot be read (nothing left half done)',
        resp.status_code == 409,
        resp.text,
    )


async def main():
    from fastapi import FastAPI
    import httpx

    feature = build_feature()
    store = feature.store()
    await stripe_hook_lifecycle(feature, store)
    await event_provenance(feature, store)
    plain_secret_migration(feature, store)

    app = FastAPI()
    app.include_router(feature.router)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t')
    await tool_approval(feature, store, client)
    await hung_tool(feature, store)
    await lost_vault_key(feature, store, client)
    await client.aclose()


def modules_stay_offline():
    banned = ('aux_engine', 'claude_cli', 'anthropic', 'httpx', 'requests.')
    for name in ('webhook_verify.py', 'webhook_auth.py', 'webhook_secrets.py'):
        src = (SERVER / name).read_text(encoding='utf-8')
        check(f'{name}: no model and no network', not any(word in src for word in banned))


vault_secrets()
provider_signatures()
asyncio.run(main())
modules_stay_offline()

if failures:
    print(f'\nFAIL {len(failures)}: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_webhook_security_m4: all pass')
