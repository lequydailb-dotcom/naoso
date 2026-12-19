"""The credential exchange step of the connect form (server/cred_exchange.py).

    python tests/run.py cred_exchange

Plain script, no pytest and NO network: real handlers are swapped for fakes.

The invariant that matters most: the App Password a user types is NEVER stored. It is spent once
to obtain a master token and stripped from the fields before anything reaches disk.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-credtest-'))

import cred_exchange  # noqa: E402
import mcp_catalog  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


FORM_FIELDS = [
    {'key': 'email', 'env': 'EMAIL'},
    {'key': 'app_password', 'optional': True},  # no env: it is only an input
    {'key': 'token', 'env': 'TOKEN', 'optional': True},
]


def exchange_connector(conn_id, fields, drop):
    """A connector whose email + app_password are exchanged for `token` by the fake handler."""
    return {
        'id': conn_id,
        'auth': {
            'fields': fields,
            'exchange': {
                'handler': 'fake_exchange',
                'inputs': ['email', 'app_password'],
                'output': 'token',
                'drop': drop,
            },
        },
    }


def submit(connector, email, password, token=''):
    return cred_exchange.run(connector, {'email': email, 'app_password': password, 'token': token})


TEST_CONNECTOR = exchange_connector('thu-nghiem', FORM_FIELDS, ['app_password'])
handler_inputs = []


def fake_exchange(fields):
    handler_inputs.append(dict(fields))
    # run() lets optional inputs through, so the handler must validate them itself, as the real
    # Google handler does.
    password = fields.get('app_password')
    if not str(password or '').strip():
        return None, 'Cần điền App Password.'
    if password == 'sai':
        return None, 'Mật khẩu ứng dụng không đúng.'
    return 'TOKEN-MOI-' + fields.get('email', ''), ''


cred_exchange.HANDLERS['fake_exchange'] = fake_exchange

# Successful exchange.
handler_inputs.clear()
stored, err = submit(TEST_CONNECTOR, 'a@gmail.com', 'dung')
check('exchange succeeds -> no error', err == '')
check('exchange succeeds -> token filled in', stored.get('token') == 'TOKEN-MOI-a@gmail.com')
check('SECURITY: app_password is REMOVED from the stored fields', 'app_password' not in stored)
check('the email is kept', stored.get('email') == 'a@gmail.com')
check(
    'the handler got the right inputs',
    handler_inputs and handler_inputs[0].get('app_password') == 'dung',
)

# Failed exchange.
stored, err = submit(TEST_CONNECTOR, 'a@gmail.com', 'sai')
check('exchange fails -> a Vietnamese error', 'không đúng' in (err or ''))
check(
    'SECURITY: a failed exchange still removes app_password', 'app_password' not in (stored or {})
)
check('exchange fails -> token stays empty', not (stored or {}).get('token'))

# A token pasted by hand skips the exchange (the manual fallback).
handler_inputs.clear()
stored, err = submit(TEST_CONNECTOR, 'a@gmail.com', 'dung', token='aas_et/co-san')
check('token already pasted -> handler NOT called', not handler_inputs)
check('token already pasted -> the pasted token is kept', stored.get('token') == 'aas_et/co-san')
check('SECURITY: with a pasted token app_password is still removed', 'app_password' not in stored)
check('token already pasted -> no error', err == '')

# Missing inputs.
handler_inputs.clear()
stored, err = submit(TEST_CONNECTOR, '', 'x')
check(
    'a REQUIRED input (email) missing -> reports Thiếu, handler NOT called',
    'Thiếu' in (err or '') and len(handler_inputs) == 0,
)
handler_inputs.clear()
stored, err = submit(TEST_CONNECTOR, 'a@gmail.com', '')
check(
    'an OPTIONAL input left empty -> still reaches the handler (it checks combos, e.g. pw OR oauth_token)',
    len(handler_inputs) == 1,
)
check('the handler reports what is missing -> a clear error reaches the user', bool(err))
check('SECURITY: app_password is removed on this path too', 'app_password' not in (stored or {}))

# The REAL google_master_token handler and its oauth_token fallback (EmbeddedSetup).
# gpsoauth is imported inside the handler, so a stand-in in sys.modules keeps it offline.
import types  # noqa: E402

gps_calls = {}
fake_gpsoauth = types.ModuleType('gpsoauth')


def fake_master_login(email, password, android_id):
    gps_calls['master'] = (email, password)
    return {'Error': 'BadAuthentication'}


def fake_exchange_token(email, oauth_token, android_id, **kwargs):
    gps_calls['exchange'] = (email, oauth_token)
    return {'Token': 'aas_et/tu-oauth-token'}


fake_gpsoauth.perform_master_login = fake_master_login
fake_gpsoauth.exchange_token = fake_exchange_token
original_gpsoauth = sys.modules.get('gpsoauth')
sys.modules['gpsoauth'] = fake_gpsoauth


def google_token(password, oauth_token):
    return cred_exchange._google_master_token(
        {'google_email': 'a@x.vn', 'app_password': password, 'oauth_token': oauth_token}
    )


token, _ = google_token('', 'oauth2_4/abc')
check(
    'oauth_token -> goes through exchange_token and yields a master token',
    token == 'aas_et/tu-oauth-token' and gps_calls.get('exchange') == ('a@x.vn', 'oauth2_4/abc'),
)
check('oauth_token -> the App Password path is NOT used', 'master' not in gps_calls)
token, message = google_token('abcd efgh ijkl mnop', '')
check(
    'App Password hit by BadAuthentication -> the error points to the oauth_token fallback',
    token is None and 'oauth_token' in (message or '') and 'EmbeddedSetup' in (message or ''),
)
token, message = google_token('', '')
check(
    'neither App Password nor oauth_token -> the error says one of the two is needed',
    token is None and 'App Password' in (message or '') and 'oauth_token' in (message or ''),
)
if original_gpsoauth is not None:
    sys.modules['gpsoauth'] = original_gpsoauth
else:
    sys.modules.pop('gpsoauth', None)

# A connector that declares no exchange passes through untouched.
stored, err = cred_exchange.run({'id': 'khac', 'auth': {'fields': []}}, {'api_key': 'abc'})
check('no exchange declared -> fields unchanged', stored == {'api_key': 'abc'})
check('no exchange declared -> no error', err == '')

# An unknown handler name (the catalog may not point at arbitrary code).
unknown_handler = {
    'id': 'la',
    'auth': {
        'fields': [],
        'exchange': {'handler': 'khong_ton_tai', 'inputs': ['a'], 'output': 'b', 'drop': []},
    },
}
stored, err = cred_exchange.run(unknown_handler, {'a': 'x'})
check('a handler missing from the registry -> an error, no crash', bool(err))

# The real catalog entry for google-keep.
keep = mcp_catalog.get('google-keep')
keep_auth = (keep or {}).get('auth') or {}
keep_exchange = keep_auth.get('exchange') or {}
check('google-keep declares an exchange', keep_exchange.get('handler') == 'google_master_token')
check('google-keep exchanges into master_token', keep_exchange.get('output') == 'master_token')
check(
    'SECURITY: google-keep drops app_password', 'app_password' in (keep_exchange.get('drop') or [])
)

keep_fields = {field['key']: field for field in keep_auth.get('fields') or []}
password_field = keep_fields.get('app_password', {})
check('google-keep has an app_password field', 'app_password' in keep_fields)
check(
    'SECURITY: the app_password field maps to NO env (cannot reach the child process)',
    not password_field.get('env'),
)
check(
    'the app_password field is optional (pasting a token by hand still works)',
    bool(password_field.get('optional')),
)
check(
    'the master_token field became optional (the app password path exists)',
    bool(keep_fields.get('master_token', {}).get('optional')),
)

leaked_env = mcp_catalog.build_env(
    keep, {'google_email': 'a@gmail.com', 'app_password': 'SIEU-BI-MAT', 'master_token': 'aas_et/x'}
)
check(
    'SECURITY: app_password never shows up in env even if passed in by mistake',
    'SIEU-BI-MAT' not in str(leaked_env),
)

# The oauth_token field (fallback when Google refuses App Passwords).
oauth_field = keep_fields.get('oauth_token', {})
check('google-keep has an oauth_token field', 'oauth_token' in keep_fields)
check('the oauth_token field is optional', bool(oauth_field.get('optional')))
check(
    'SECURITY: the oauth_token field maps to NO env (used once, then thrown away)',
    not oauth_field.get('env'),
)
check(
    'the exchange takes oauth_token as an input',
    'oauth_token' in (keep_exchange.get('inputs') or []),
)
check('SECURITY: google-keep drops oauth_token', 'oauth_token' in (keep_exchange.get('drop') or []))

# Buttons opening Google's App Password page and the oauth_token page.
setup_links = (keep_auth.get('setup') or {}).get('links') or []
link_urls = [link.get('url') or '' for link in setup_links]
check(
    'google-keep has a button to the App Password page',
    any('apppasswords' in url for url in link_urls),
)
check(
    'google-keep has a button to the EmbeddedSetup page for oauth_token',
    any('EmbeddedSetup' in url for url in link_urls),
)

# END TO END: does the app password ever touch the DISK?
# Same path as the /connect/add endpoint: cred_exchange.run then mcp_store.add_connection, then
# read the file on disk directly and look for the secret.
from pathlib import Path  # noqa: E402

import mcp_store  # noqa: E402

SECRET = 'ZZZbimatZZZ1234'  # distinctive, easy to grep for
cred_exchange.HANDLERS['google_master_token'] = lambda fields: ('aas_et/gia-lap', '')
exchanged, err = cred_exchange.run(
    mcp_catalog.get('google-keep'),
    {'google_email': 'a@gmail.com', 'app_password': SECRET, 'master_token': '', 'unsafe_mode': ''},
)
check('end to end: exchange without error', err == '')
check(
    'end to end: master_token filled in by the handler',
    exchanged.get('master_token') == 'aas_et/gia-lap',
)

conn_id, save_err = mcp_store.add_connection('google-keep', {'label': 'thử', 'fields': exchanged})
check('end to end: the connection was saved', bool(conn_id) and not save_err)

store_file = Path(os.environ['NAOTA_STATE_DIR']) / 'mcp_servers.json'
on_disk = store_file.read_text(encoding='utf-8') if store_file.exists() else ''
check(
    'SECURITY end to end: the App Password string is NOT in the file on disk',
    bool(on_disk) and SECRET not in on_disk,
)

saved_conn = mcp_store.get_connection(conn_id) or {}
check(
    "SECURITY end to end: no 'app_password' key in the stored secrets",
    'app_password' not in (saved_conn.get('secrets') or {}),
)

resolved_conn = next(
    (entry for entry in mcp_store.resolved(enabled_only=False) if entry['id'] == conn_id), None
)
check(
    "SECURITY end to end: app_password does NOT leak into the child process's env",
    resolved_conn is not None and SECRET not in str(resolved_conn.get('env') or {}),
)
check(
    'end to end: the master token IS passed in env for keep-mcp',
    (resolved_conn or {}).get('env', {}).get('GOOGLE_MASTER_TOKEN') == 'aas_et/gia-lap',
)

# CANARY: shows the "app_password removed" checks above can actually fail.
forgot_drop = exchange_connector('xau', [], [])  # drop list left empty on purpose
stored, _ = submit(forgot_drop, 'a@gmail.com', 'dung')
check(
    'CANARY: with drop forgotten app_password MUST remain -> the checks above really measure '
    'the removal and are not always green',
    'app_password' in stored,
)

# Apify: the old facebook-monitor pack only has an apify_token field and no auth.exchange.
# The handler must still verify the token so a fake connection never saves green with a bad one.
fake_httpx = types.ModuleType('httpx')
apify_requests = []


class FakeApifyResponse:
    def __init__(self, status_code):
        self.status_code = status_code


def fake_apify_get(url, headers=None, timeout=None):
    apify_requests.append((url, dict(headers or {}), timeout))
    authorized = (headers or {}).get('Authorization') == 'Bearer apify_api_good'
    return FakeApifyResponse(200 if authorized else 401)


fake_httpx.get = fake_apify_get
original_httpx = sys.modules.get('httpx')
sys.modules['httpx'] = fake_httpx
try:
    accepted, error = cred_exchange._apify_verify_token({'apify_token': 'apify_api_good'})
    check('Apify: a good token comes back unchanged', accepted == 'apify_api_good' and not error)
    check(
        'Apify: calls the right endpoint with a Bearer header',
        apify_requests
        and apify_requests[0][0] == 'https://api.apify.com/v2/users/me'
        and apify_requests[0][1].get('Authorization') == 'Bearer apify_api_good',
    )
    rejected, error = cred_exchange._apify_verify_token({'apify_token': 'apify_api_bad'})
    check('Apify: a bad token is refused before saving', rejected is None and bool(error))
finally:
    if original_httpx is None:
        sys.modules.pop('httpx', None)
    else:
        sys.modules['httpx'] = original_httpx


def accept_only(field, good_value):
    """Fake verifier: passes the field through when it equals `good_value`, else refuses."""
    return lambda fields: (
        (fields[field], '') if fields.get(field) == good_value else (None, 'Token sai')
    )


facebook = {'id': 'facebook-monitor', 'auth': {'fields': [{'key': 'apify_token'}]}}
original_apify_handler = cred_exchange.HANDLERS.get('apify_verify_token')
cred_exchange.HANDLERS['apify_verify_token'] = accept_only('apify_token', 'apify_api_good')
try:
    stored, error = cred_exchange.run(facebook, {'apify_token': 'bad'})
    check('facebook-monitor: the old pack still blocks a bad token', bool(error))
    stored, error = cred_exchange.run(facebook, {'apify_token': 'apify_api_good'})
    check(
        'facebook-monitor: a good token passes and is kept',
        not error and stored.get('apify_token') == 'apify_api_good',
    )
finally:
    if original_apify_handler is None:
        cred_exchange.HANDLERS.pop('apify_verify_token', None)
    else:
        cred_exchange.HANDLERS['apify_verify_token'] = original_apify_handler

# A connector with its own auth.exchange must also verify the output when skip_if_output=False.
strict = {
    'id': 'strict',
    'auth': {
        'fields': [{'key': 'token'}],
        'exchange': {
            'handler': 'strict_test',
            'inputs': ['token'],
            'output': 'token',
            'skip_if_output': False,
        },
    },
}
cred_exchange.HANDLERS['strict_test'] = accept_only('token', 'good')
stored, error = cred_exchange.run(strict, {'token': 'bad'})
check('skip_if_output=False: a bad target token is still refused', bool(error))
stored, error = cred_exchange.run(strict, {'token': 'good'})
check(
    'skip_if_output=False: a good target token is still kept',
    not error and stored.get('token') == 'good',
)
cred_exchange.HANDLERS.pop('strict_test', None)

# /connect/add: a bad token must never reach the store.
import asyncio  # noqa: E402
from unittest.mock import patch  # noqa: E402
import main  # noqa: E402


class BadTokenRequest:
    async def json(self):
        return {'connector_id': 'facebook-monitor', 'fields': {'apify_token': 'bad'}}


saved_calls = []
with (
    patch.object(main.mcp_catalog, 'get', lambda cid: facebook),
    patch.object(main.mcp_store, 'reuse_client_fields', lambda con, fields, reuse: fields),
    patch.object(main.mcp_store, 'add_connection', lambda *args: saved_calls.append(args)),
    patch.dict(cred_exchange.HANDLERS, {'apify_verify_token': lambda f: (None, 'Token sai')}),
):
    response = asyncio.run(main.connect_add(BadTokenRequest()))
check(
    '/connect/add: a bad Apify token is refused before writing to disk',
    response.get('ok') is False and not saved_calls,
)

if failures:
    print(f'\nFAIL - test_cred_exchange: {len(failures)} failed: {failures}')
    sys.exit(1)
print('\nOK - test_cred_exchange: all passed')
