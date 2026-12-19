"""Connecting a Zalo OA by granting access in Zalo (OAuth v4 with PKCE).

    python tests/run.py zalo_oa_oauth

Offline: an httpx.MockTransport stands in for Zalo's OAuth and OpenAPI hosts. Guarded here:

  1. The permission address is Zalo's v4 one and carries app_id, redirect_uri, state and an S256
     code_challenge matching the verifier that only the server keeps.
  2. The input is checked before Zalo opens: numeric App ID, App secret key and OA secret key present
     (without the OA secret key every webhook event would be silently dropped), an HTTPS callback.
  3. The callback trades code + code_verifier with grant_type=authorization_code, reads the OA, and
     never exposes a token or secret to anything the dashboard reads; reloading the callback page does
     not use the code a second time.
  4. /finish stores a new account, or replaces the pair of the account being reconnected, and rejects
     a grant for an OA other than that account's.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import base64
import hashlib
import json
import os
import sys
import tempfile
from urllib.parse import parse_qs, urlparse

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zalo-oa-oauth-')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402

import zalo_oa_bot as zo  # noqa: E402
import zalo_oa_oauth as zoo  # noqa: E402

failures = []


def check(name, ok, detail=''):
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f'  [{detail}]'))
    if not ok:
        failures.append(name)


APP_ID = '4321987654321098765'
APP_SECRET = 'AbCdEfGhIjKlMnOpQrSt'
OA_SECRET = 'ZyXwVuTsRqPoNmLkJiHg'
OA_ID = '579745863508352884'
REDIRECT = 'https://naota.example.com/zalo-oa/oauth/callback'
KEYS = f'{APP_ID} {APP_SECRET} {OA_SECRET}'

# What the fake Zalo hands out; a reconnect later switches to a fresh pair.
issued = {'access': 'acc_' + 'a' * 80, 'refresh': 'ref_' + 'r' * 120}
fake_zalo_state = {'codes': {}, 'exchanges': 0, 'oa_id': OA_ID}


def s256(text):
    return base64.urlsafe_b64encode(hashlib.sha256(text.encode()).digest()).decode().rstrip('=')


def zalo_error(code, text):
    return httpx.Response(200, json={'error': code, 'error_description': text})


def token_exchange(request):
    form = {key: values[0] for key, values in parse_qs(request.content.decode()).items()}
    if request.headers.get('secret_key') != APP_SECRET or form.get('app_id') != APP_ID:
        return zalo_error(-14014, 'Invalid secret key')
    if form.get('grant_type') != 'authorization_code':
        return zalo_error(-14002, 'grant_type')
    bound_challenge = fake_zalo_state['codes'].pop(form.get('code', ''), None)
    if bound_challenge is None:
        return zalo_error(-14019, 'Invalid code')
    if s256(form.get('code_verifier', '')) != bound_challenge:
        return zalo_error(-14018, 'Invalid code verifier')
    fake_zalo_state['exchanges'] += 1
    pair = {
        'access_token': issued['access'],
        'refresh_token': issued['refresh'],
        'expires_in': '90000',
    }
    return httpx.Response(200, json=pair)


async def fake_zalo(request):
    if request.url.host == 'oauth.zaloapp.com':
        return token_exchange(request)
    if request.headers.get('access_token') != issued['access']:
        return httpx.Response(200, json={'error': -216, 'message': 'Access token is invalid'})
    if request.url.path == '/v2.0/oa/getoa':
        profile = {'oa_id': fake_zalo_state['oa_id'], 'name': 'Nước mắm Cô Ba'}
        return httpx.Response(200, json={'error': 0, 'data': profile})
    return httpx.Response(404, json={'error': -1, 'message': 'not faked'})


async def run_callback(state, code, oa_id='', **options):
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake_zalo)) as client:
        return await zoo.callback(state, code, oa_id, client=client, **options)


def callback(state, code, oa_id='', **options):
    return asyncio.run(run_callback(state, code, oa_id, **options))


def admin_allows(code: str, started: dict) -> None:
    """Zalo's side of the admin pressing Allow: the code is tied to the challenge in the address."""
    query = parse_qs(urlparse(started['url']).query)
    fake_zalo_state['codes'][code] = query['code_challenge'][0]


def pkce_and_address():
    verifier, challenge = zoo.pkce_pair()
    check(
        'the verifier has 43 to 128 unreserved characters',
        43 <= len(verifier) <= 128 and all(c.isalnum() or c in '-._~' for c in verifier),
        verifier,
    )
    check(
        'the challenge is the S256 of the verifier, base64url without padding',
        challenge == s256(verifier) and '=' not in challenge,
    )

    started = zoo.start(KEYS, REDIRECT, brain='shop', label='OA shop')
    address = urlparse(started.get('url', ''))
    query = parse_qs(address.query)
    check(
        "start returns Zalo's OAuth v4 permission address",
        started['ok']
        and f'{address.scheme}://{address.netloc}{address.path}'
        == 'https://oauth.zaloapp.com/v4/oa/permission',
        started,
    )
    check(
        'the address holds app_id, redirect_uri, state and code_challenge',
        query.get('app_id') == [APP_ID]
        and query.get('redirect_uri') == [REDIRECT]
        and query.get('state') == [started['state']]
        and len(query.get('code_challenge', [''])[0]) == 43,
        query,
    )
    check(
        'neither secret nor verifier appears in the address',
        all(secret not in started['url'] for secret in (APP_SECRET, OA_SECRET)),
        started['url'],
    )
    check(
        'until the callback the grant stays pending',
        zoo.result(started['state'])['status'] == 'pending',
    )


def input_checks():
    check(
        'an App ID with letters is refused',
        not zoo.start(f'abc {APP_SECRET} {OA_SECRET}', REDIRECT)['ok'],
    )
    refused = zoo.start(f'{APP_ID} {APP_SECRET}', REDIRECT)
    check(
        'a missing OA secret key is refused by name',
        not refused['ok'] and 'OA secret key' in refused['error'],
        refused,
    )
    refused = zoo.start(KEYS, 'http://1.2.3.4:8000/zalo-oa/oauth/callback')
    check(
        'a plain HTTP callback is refused',
        not refused['ok'] and 'HTTPS' in refused['error'],
        refused,
    )
    saved_keys = zo.dump_credentials(
        {
            'app_id': APP_ID,
            'app_secret': APP_SECRET,
            'oa_secret': OA_SECRET,
            'refresh_token': 'dead',
            'oa_id': OA_ID,
        }
    )
    check(
        'a reconnect with an empty field uses the keys of the saved account',
        zoo.start('', REDIRECT, account_id='acc_x', stored=saved_keys)['ok'],
    )


def callback_flow():
    state = zoo.start(KEYS, REDIRECT)['state']
    result = callback(state, '', error='access_denied')
    check(
        'a refused grant comes back as an error, result() included',
        not result['ok'] and zoo.result(state)['status'] == 'error',
        result,
    )

    state = zoo.start(KEYS, REDIRECT)['state']
    fake_zalo_state['codes']['wrong'] = 'not-the-challenge'
    result = callback(state, 'wrong', OA_ID)
    check(
        'a code tied to another challenge is rejected by Zalo and reported',
        not result['ok'] and result['error'],
        result,
    )

    check(
        'an unknown state counts as expired',
        not callback('nope', 'x')['ok'] and zoo.result('nope')['status'] == 'expired',
    )

    started = zoo.start(KEYS, REDIRECT, brain='shop', label='OA shop')
    state = started['state']
    admin_allows('good', started)
    result = callback(state, 'good', OA_ID)
    status = zoo.result(state)
    check(
        'the callback trades the code with the verifier and reads the OA',
        result['ok']
        and status['status'] == 'ready'
        and status['oa_id'] == OA_ID
        and status['oa_name'] == 'Nước mắm Cô Ba',
        (result, status),
    )
    visible = json.dumps(status) + json.dumps(result)
    check(
        'nothing the dashboard reads holds a token or a secret',
        all(
            secret not in visible
            for secret in (issued['access'], issued['refresh'], APP_SECRET, OA_SECRET)
        ),
        visible,
    )
    exchanges_before = fake_zalo_state['exchanges']
    repeated = callback(state, 'good', OA_ID)
    check(
        'reloading the callback page does not use the code again',
        repeated['ok'] and fake_zalo_state['exchanges'] == exchanges_before,
        repeated,
    )
    pending = zoo.take(state)
    credentials = pending.get('credentials') or {}
    check(
        'take() gives the server the complete credentials',
        (
            credentials.get('access_token'),
            credentials.get('refresh_token'),
            credentials.get('oa_secret'),
            credentials.get('oa_id'),
        )
        == (issued['access'], issued['refresh'], OA_SECRET, OA_ID)
        and pending.get('brain') == 'shop',
        credentials,
    )


pkce_and_address()
input_checks()
callback_flow()

# ---- The HTTP routes -----------------------------------------------------------------------------
import channel_accounts  # noqa: E402
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

http = TestClient(
    main.app,
    base_url='http://localhost',
    headers={'x-forwarded-proto': 'https', 'x-forwarded-host': 'naota.example.com'},
)


def post(path, payload):
    return http.post(path, json=payload)


def stored_pair(account_id):
    return zo.split_credentials(channel_accounts.get_token(account_id))


def granted_state(label='') -> str:
    started = zoo.start(KEYS, REDIRECT, brain='shop', label=label)
    code = 'c-' + started['state']
    admin_allows(code, started)
    assert callback(started['state'], code, OA_ID)['ok']
    return started['state']


check('the callback path is public', '/zalo-oa/oauth/callback' in main._AUTH_PUBLIC_EXACT)
info = http.get('/channels/webhook-info?channel=zalo_oa').json()
check(
    'the form receives the Callback URL to paste into the Zalo app',
    info.get('oauth_redirect') == REDIRECT,
    info,
)

reply = post('/zalo-oa/oauth/start', {'credentials': KEYS, 'brain': 'shop'}).json()
check(
    'the start route builds the redirect from the public address',
    reply.get('ok') and reply.get('redirect_uri') == REDIRECT,
    reply,
)

check(
    'finish refuses a grant that is not ready',
    post('/zalo-oa/oauth/finish', {'state': 'nope'}).status_code == 400,
)
state = granted_state('OA shop')
reply = post('/zalo-oa/oauth/finish', {'state': state}).json()
account = reply.get('account') or {}
account_id = account.get('id', '')
pair = stored_pair(account_id)
check(
    'finish stores a new Zalo OA account with the granted pair',
    reply.get('ok')
    and not reply.get('updated')
    and account.get('external_id') == OA_ID
    and pair['refresh_token'] == issued['refresh']
    and pair['oa_secret'] == OA_SECRET
    and pair['access_token'] == issued['access'],
    reply,
)
check(
    'the new account sits in the brain it came from and has the label',
    account.get('brain') == 'shop' and account.get('label') == 'OA shop',
    reply,
)
check(
    'the account view shows no token',
    issued['refresh'] not in json.dumps(reply) and issued['access'] not in json.dumps(reply),
)
check('a finished grant is forgotten', zoo.result(state)['status'] == 'expired')

# Reconnect after the old refresh token died: a new grant replaces that same account's pair.
channel_accounts.update_account(
    account_id,
    {'token': zo.dump_credentials({**pair, 'refresh_token': 'dead', 'access_token': ''})},
)
issued['access'] = 'acc2_' + 'b' * 80
issued['refresh'] = 'ref2_' + 's' * 120
started = post('/zalo-oa/oauth/start', {'account_id': account_id}).json()
check('a reconnect starts from the saved keys alone', started.get('ok'), started)
admin_allows('re', started)
callback(started['state'], 're', OA_ID)
reply = post('/zalo-oa/oauth/finish', {'state': started['state']}).json()
pair = stored_pair(account_id)
check(
    "the reconnect replaces that account's pair",
    reply.get('ok')
    and reply.get('updated')
    and pair['refresh_token'] == issued['refresh']
    and pair['access_token'] == issued['access'],
    reply,
)
check(
    'there is still a single Zalo OA account',
    len(channel_accounts.list_accounts(channel='zalo_oa')) == 1,
)

# Granting the same OA once more from Add channel updates its account rather than duplicating it.
reply = post('/zalo-oa/oauth/finish', {'state': granted_state()}).json()
check(
    'a second grant for the same OA updates its account',
    reply.get('ok')
    and reply.get('updated')
    and (reply.get('account') or {}).get('id') == account_id,
    reply,
)

# A reconnect where the admin chose a different OA.
fake_zalo_state['oa_id'] = '111222333444555666'
started = post('/zalo-oa/oauth/start', {'account_id': account_id}).json()
admin_allows('other', started)
callback(started['state'], 'other', '')
refused = post('/zalo-oa/oauth/finish', {'state': started['state']})
check(
    'a reconnect refuses a grant for a different OA',
    refused.status_code == 400 and 'OA' in refused.json().get('error', ''),
    refused.text,
)
check('the account keeps its pair', stored_pair(account_id)['refresh_token'] == issued['refresh'])

check(
    'a reconnect for an unknown account is refused',
    post('/zalo-oa/oauth/start', {'account_id': 'acc_nope'}).status_code == 404,
)

print()
if failures:
    print(f'{len(failures)} FAILED')
    sys.exit(1)
print('all passed')
