"""Pack channels plug into the core through optional module hooks, with no per-channel `if` there.

    python tests/run.py channel_module_hooks

Offline. A throwaway pack adds a channel called `demo` to a temp state dir and is approved in the
pack ledger. The real routes then exercise each hook: `prepare_token` (it can rewrite the token or
refuse it, and runs before verify), the `meta` and `code` that verify passes back, `PUBLIC_META`,
`clean_settings` on a channel whose key is not generated, and `webhook_info`. On the
chatbot_runtime side it pins `webhook_active`, `naota_bot_id` and `_defer_delivery`.
"""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: E402,F401
import json
import os
import tempfile
from pathlib import Path

STATE = tempfile.mkdtemp(prefix='naota-chan-hooks-')
os.environ['NAOTA_STATE_DIR'] = STATE

import main  # noqa: E402
import packs  # noqa: E402
import channels  # noqa: E402
import channel_accounts  # noqa: E402
import chatbot_runtime  # noqa: E402
from plugins_host import _digest_thu_muc  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

failed_checks = []


def check(name, cond, extra=''):
    line = ('ok   ' if cond else 'FAIL ') + name
    if extra and not cond:
        line += '  [' + str(extra)[:400] + ']'
    print(line)
    if not cond:
        failed_checks.append(name)


# The channel module the pack ships. Tokens are "prepared" into the form "P:<id>"; the old token's
# id must match the new one on edit; "bad" and "reject" trigger the two refusal paths.
DEMO_MODULE = """import json
from channels import KenhSpec

SPEC = KenhSpec(kind='bot', id='demo', nhan='Demo')
PUBLIC_META = ('platform', 'who')
SETTINGS_FORM = [{'key': 'pause', 'nhan': 'Pause', 'min': 1, 'max': 60, 'default': 1}]


class Transport:
    pass


def _refuse(message, code):
    return {'ok': False, 'error': message, 'code': code}


def prepare_token(sent, stored=None):
    if sent == 'bad':
        return _refuse('no good', 'missing_api_key')
    if stored is not None and stored.split(':')[1] != sent.split(':')[0]:
        return _refuse('other id', 'provider_identity_changed')
    return {'ok': True, 'token': sent if sent.startswith('P') else 'P:' + sent}


async def verify_token(prepared):
    if prepared[:2] != 'P:':
        return _refuse('not prepared', 'not_prepared')
    who = prepared[2:]
    if who == 'reject':
        return _refuse('provider said no', 'provider_no')
    meta = {'platform': 'x', 'who': who, 'secret_note': 'hide'}
    return {'ok': True, 'username': who, 'meta': meta}


def account_settings_spec():
    return SETTINGS_FORM


def clean_settings(raw):
    pause = json.loads(raw or '{}').get('pause', 1)
    if isinstance(pause, int):
        return {'pause': pause}, ''
    return None, 'pause must be a number'


async def webhook_info(base_url, query):
    if query.get('fail'):
        return {'ok': False, 'error': 'upstream', 'status': 502}
    return {'webhook_url': f'{base_url}/ext/demo/webhook', 'ws': query.get('ws', '')}
"""

PACK_MANIFEST = (
    'format: naota-pack\nspec: 1\nid: demo-pack\nversion: 1.0.0\nname: {vi: D, en: D}\n'
    'description: {vi: D}\ncompat: {app: ">=0.1.0"}\nprovides:\n  channels: [channels/demo.py]\n'
)


def install_demo_pack():
    pack_dir = Path(STATE) / 'packs' / 'demo-pack'
    (pack_dir / 'channels').mkdir(parents=True)
    (pack_dir / 'naota-pack.yaml').write_text(PACK_MANIFEST, encoding='utf-8')
    (pack_dir / 'channels' / 'demo.py').write_text(DEMO_MODULE, encoding='utf-8')
    ledger = {'demo-pack': {'enabled': True, 'code_digest': _digest_thu_muc(pack_dir)}}
    packs.LEDGER.write_text(json.dumps(ledger))
    packs.invalidate()
    channels.reload_registry()


def refused_with(resp, code):
    return resp.status_code == 400 and resp.json().get('code') == code


install_demo_pack()
check('demo pack channel loaded', channels.spec('demo') is not None, channels.ids())

client = TestClient(main.app, base_url='http://127.0.0.1:8080')


def add_account(**form):
    return client.post('/channels/accounts', data=form)


def update_account(account_id, **form):
    return client.post(f'/channels/accounts/{account_id}/update', data=form)


# --- creating accounts: prepare_token, verify meta, PUBLIC_META
resp = add_account(channel='demo', token='bad', label='x')
check(
    'prepare_token refusal is a 400 with its code', refused_with(resp, 'missing_api_key'), resp.text
)
resp = add_account(channel='demo', token='reject', label='x', bot_username='forged')
check(
    "verify refusal keeps the module's code, even with a username sent",
    refused_with(resp, 'provider_no'),
    resp.text,
)
resp = add_account(channel='DEMO', token='alice', label='A')
created = resp.json()
check(
    'account created through prepare + verify',
    resp.status_code == 200 and created.get('ok'),
    resp.text,
)
account_id = created.get('id', '')
stored_token = channel_accounts.get_token(account_id)
check('stored token is the prepared one', stored_token == 'P:alice', stored_token)
public_meta = (created.get('account') or {}).get('meta')
check(
    'verify meta stored, but only PUBLIC_META leaves',
    public_meta == {'platform': 'x', 'who': 'alice'},
    public_meta,
)

# --- editing: the identity guard, and settings on a channel without a generated key
resp = update_account(account_id, token='bob')
check(
    'edit to another provider id is refused',
    refused_with(resp, 'provider_identity_changed'),
    resp.text,
)
check('refused edit keeps the old token', channel_accounts.get_token(account_id) == 'P:alice')
resp = update_account(account_id, settings=json.dumps({'pause': 7}))
saved_meta = channel_accounts.get_account(account_id).get('meta') or {}
check(
    'clean_settings applies to a non-generated channel',
    resp.status_code == 200 and saved_meta.get('pause') == 7,
    resp.text,
)
resp = update_account(account_id, settings=json.dumps({'pause': 'x'}))
check('bad settings are a 400', resp.status_code == 400, resp.text)


# --- the webhook_info hook
def webhook_info(**params):
    return client.get('/channels/webhook-info', params=params)


resp = webhook_info(channel='demo', ws='w1')
body = resp.json()
check(
    'webhook_info hook answers',
    resp.status_code == 200
    and body.get('webhook_url', '').endswith('/ext/demo/webhook')
    and body.get('ws') == 'w1'
    and body.get('ok') is True,
    resp.text,
)
resp = webhook_info(channel='demo', fail='1')
check(
    'webhook_info error keeps its status',
    resp.status_code == 502 and 'status' not in resp.json(),
    resp.text,
)
resp = webhook_info(channel='telegram')
check('a channel without the hook still says no webhook', resp.status_code == 400, resp.text)


# --- what chatbot_runtime expects from a transport
class WebhookTransport:
    webhook_active = True
    status = 'polling'
    last_error = ''


poller_state = chatbot_runtime._trang_thai_poller(WebhookTransport())
check(
    'webhook transport with no task counts as running',
    poller_state.get('state') == 'running',
    poller_state,
)
runtime_src = (SERVER / 'chatbot_runtime.py').read_text(encoding='utf-8')
channels_route_src = (SERVER / 'routes' / 'channels.py').read_text(encoding='utf-8')
check(
    'runtime hands the Naota bot id as naota_bot_id (never bot_id)',
    'poller.naota_bot_id = bot_id' in runtime_src and 'poller.bot_id = bot_id' not in runtime_src,
)
check(
    'runtime skips its own receipt when the transport defers it',
    "if meta.get('_defer_delivery'):" in runtime_src,
)
check(
    'no channel-specific branch left for zernio in the core',
    'zernio' not in runtime_src.lower() and 'zernio' not in channels_route_src.lower(),
)

print()
print('FAILED: ' + ', '.join(failed_checks) if failed_checks else 'all ok')
raise SystemExit(1 if failed_checks else 0)
