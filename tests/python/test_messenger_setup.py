"""The Messenger setup wizard and its health checklist.

    python tests/run.py messenger_setup

Offline: a fake Graph API answers every request. Ordered by what tripped owners up most:

  1. A USER token pasted into the wizard becomes a Page token (long-lived exchange, then the
     Page's access_token). This is the error 100 / error 210 trap seen in real setups.
  2. A Page token for some other Page, or minted by some other app, is refused with a reason.
  3. The app webhook is registered with `messages` and `messaging_postbacks`; one saved without
     them is red in the checklist and offered for repair.
  4. Missing permissions are named; a token close to expiry is a warning, not a failure.
  5. Inputs are validated before any request, and plain HTTP is refused (Meta only calls HTTPS).
  6. The checklist never contains a token.
"""

import _paths  # noqa: F401  (puts server/ on sys.path, private temp folder)

import asyncio
import json
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-messenger-setup-')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402

import messenger_setup  # noqa: E402

failures = []


def check(label, passed, detail=''):
    print(f'{"ok   " if passed else "FAIL "}{label}{"" if passed else f"  [{detail}]"}')
    if not passed:
        failures.append(label)


PAGE_ID = '123456789012345'
APP_ID = '987654321098765'
APP_SECRET = 'a' * 32
SHORT_USER = 'EAAuser' + 's' * 60
LONG_USER = 'EAAuser' + 'l' * 60
PAGE_TOKEN = 'EAApage' + 'p' * 60
FOREIGN_PAGE_TOKEN = 'EAAother' + 'o' * 60
WEBHOOK = 'https://naota.example.com/messenger/webhook'
PAGE_NAME = 'Em Mị làm nông'
FULL_SCOPES = [
    'pages_messaging',
    'pages_manage_metadata',
    'pages_read_engagement',
    'pages_show_list',
]
MESSAGE_FIELDS = ['messages', 'messaging_postbacks']


def ok_json(body):
    return httpx.Response(200, json=body)


def graph_error(code, message=None):
    error = {'code': code} if message is None else {'code': code, 'message': message}
    return ok_json({'error': error})


class FakeGraph:
    """The slice of Graph the wizard talks to, with the app webhook and Page fields as state."""

    def __init__(self, scopes=None, webhook_fields=tuple(MESSAGE_FIELDS), page_token_expires=0):
        self.scopes = list(FULL_SCOPES if scopes is None else scopes)
        self.webhook = None
        if webhook_fields is not None:
            self.webhook = {'callback_url': WEBHOOK, 'fields': list(webhook_fields), 'active': True}
        self.page_fields = []
        self.page_token_expires = page_token_expires
        self.calls = []

    def __call__(self, request: httpx.Request):
        path = request.url.path.split('/', 2)[-1]
        params = dict(request.url.params)
        self.calls.append((request.method, path, params))
        if path == 'debug_token':
            return self.debug_token(params.get('input_token'))
        if path == 'oauth/access_token':
            exchanged = params.get('fb_exchange_token') == SHORT_USER
            right_secret = params.get('client_secret') == APP_SECRET
            if exchanged and right_secret:
                return ok_json({'access_token': LONG_USER})
            return ok_json({'error': {'code': 190}})
        if path == PAGE_ID and request.method == 'GET':
            return self.page(params)
        if path == f'{APP_ID}/subscriptions':
            return self.app_subscriptions(request.method, params)
        if path == f'{PAGE_ID}/subscribed_apps':
            return self.page_subscriptions(request.method, params)
        return httpx.Response(404, json={'error': {'message': 'unexpected ' + path}})

    def debug_token(self, token):
        if token in (SHORT_USER, LONG_USER):
            info = {
                'is_valid': True,
                'type': 'USER',
                'app_id': APP_ID,
                'user_id': '9',
                'scopes': self.scopes,
                'expires_at': 0 if token == LONG_USER else 1,
            }
        elif token == PAGE_TOKEN:
            info = {
                'is_valid': True,
                'type': 'PAGE',
                'app_id': APP_ID,
                'profile_id': PAGE_ID,
                'scopes': self.scopes,
                'expires_at': self.page_token_expires,
            }
        elif token == FOREIGN_PAGE_TOKEN:
            info = {
                'is_valid': True,
                'type': 'PAGE',
                'app_id': APP_ID,
                'profile_id': '999',
                'scopes': self.scopes,
            }
        else:
            return graph_error(190, 'bad')
        return ok_json({'data': info})

    def page(self, params):
        token = params.get('access_token')
        if params.get('fields') == 'name,access_token' and token == LONG_USER:
            return ok_json({'id': PAGE_ID, 'name': PAGE_NAME, 'access_token': PAGE_TOKEN})
        if token == PAGE_TOKEN:
            return ok_json({'id': PAGE_ID, 'name': PAGE_NAME})
        return graph_error(100, 'missing permission')

    def app_subscriptions(self, method, params):
        if method == 'POST':
            if not params.get('verify_token') or params.get('callback_url') != WEBHOOK:
                return graph_error(2200, 'verify failed')
            self.webhook = {
                'callback_url': params['callback_url'],
                'fields': params['fields'].split(','),
                'active': True,
            }
            return ok_json({'success': True})
        listed = []
        if self.webhook:
            fields = [{'name': name, 'version': 'v23.0'} for name in self.webhook['fields']]
            listed.append(
                {
                    'object': 'page',
                    'callback_url': self.webhook['callback_url'],
                    'active': self.webhook['active'],
                    'fields': fields,
                }
            )
        return ok_json({'data': listed})

    def page_subscriptions(self, method, params):
        if params.get('access_token') != PAGE_TOKEN:
            return graph_error(210, 'A page access token is required')
        if method == 'POST':
            self.page_fields = params['subscribed_fields'].split(',')
            return ok_json({'success': True})
        subscribed = (
            [{'id': APP_ID, 'subscribed_fields': self.page_fields}] if self.page_fields else []
        )
        return ok_json({'data': subscribed})


def through(graph, call):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(graph)) as client:
            return await call(client)

    return asyncio.run(go())


def connect(graph, token, app_id=APP_ID):
    return through(
        graph,
        lambda client: messenger_setup.connect(
            PAGE_ID, app_id, APP_SECRET, token, WEBHOOK, 'vt', client=client
        ),
    )


def checklist(graph, token=PAGE_TOKEN):
    return through(
        graph,
        lambda client: messenger_setup.run_checks(
            client, PAGE_ID, token, APP_SECRET, APP_ID, WEBHOOK
        ),
    )


def row_of(report, row_id):
    return next((item for item in report['items'] if item['id'] == row_id), {})


def red_rows(report):
    return [item for item in report.get('items', []) if item['ok'] is False]


def exchanged(graph):
    return any(path == 'oauth/access_token' for _, path, _ in graph.calls)


# 1. A user token goes through the whole wizard and ends as a Page token

graph = FakeGraph(webhook_fields=None)
outcome = connect(graph, SHORT_USER)
check('connecting works from a short-lived user token', outcome.get('ok'), outcome)
check('what gets stored is the Page token', outcome.get('page_token') == PAGE_TOKEN)
check('the Page name is read', outcome.get('page_name') == PAGE_NAME, outcome.get('page_name'))
# Next to the two message fields: `feed` for Page comments, `message_echoes` (2026-11-18) so the
# bot sees what staff send from the Page inbox, `messaging_referrals` (2026-11-20) for ad clicks,
# and `standby` so a chat held by another app still reaches the inbox.
SUBSCRIBED = MESSAGE_FIELDS + ['message_echoes', 'messaging_referrals', 'standby', 'feed']
check(
    'the app webhook gets both message fields plus echoes, referrals, standby and feed',
    graph.webhook and graph.webhook['fields'] == SUBSCRIBED,
    graph.webhook,
)
check('the Page is subscribed', graph.page_fields == SUBSCRIBED, graph.page_fields)
check('the exchange used the App secret', exchanged(graph))
report = outcome.get('check') or {}
check('every checklist row is green', report.get('ok'), red_rows(report))
report_text = json.dumps(report)
check(
    'the checklist holds no token',
    all(secret not in report_text for secret in (PAGE_TOKEN, LONG_USER, SHORT_USER, APP_SECRET)),
)

# 2. A Page token is used as is; a token for the wrong Page or app is refused

graph = FakeGraph()
outcome = connect(graph, PAGE_TOKEN)
check(
    'a Page token is accepted untouched',
    outcome.get('ok') and outcome.get('page_token') == PAGE_TOKEN,
    outcome,
)
check('a Page token needs no exchange', not exchanged(graph))
outcome = connect(FakeGraph(), FOREIGN_PAGE_TOKEN)
check(
    "another Page's token is refused",
    not outcome.get('ok') and '999' in outcome.get('error', ''),
    outcome,
)
outcome = connect(FakeGraph(), PAGE_TOKEN, app_id='1111')
check(
    "another app's token is refused",
    not outcome.get('ok') and APP_ID in outcome.get('error', ''),
    outcome,
)

# 3. A webhook missing `messages` is red and repairable, and repair fixes it

graph = FakeGraph(webhook_fields=())
graph.page_fields = list(MESSAGE_FIELDS)
report = checklist(graph)
fields_row = row_of(report, 'webhook_fields')
check('a webhook with no fields is red', fields_row.get('ok') is False, fields_row)
check('and offered for repair', fields_row.get('auto') is True)
check('the checklist as a whole is not ok', report['ok'] is False)
repaired = through(
    graph,
    lambda client: messenger_setup.repair(
        client, PAGE_ID, PAGE_TOKEN, APP_ID, APP_SECRET, WEBHOOK, 'vt'
    ),
)
check('repair succeeds', repaired.get('ok'), repaired)
report = checklist(graph)
check('everything is green after the repair', report['ok'], red_rows(report))

# 4. A user token saved where a Page token belongs: the error 210 trap is spelled out

report = checklist(FakeGraph(), token=LONG_USER)
type_row = row_of(report, 'token_type')
check(
    'a user token is flagged red',
    type_row.get('ok') is False and '210' in type_row.get('fix', ''),
    type_row,
)

# 5. Missing scopes are named; a token near expiry only warns

graph = FakeGraph(scopes=['pages_messaging', 'pages_show_list'], page_token_expires=1900000000)
graph.page_fields = list(MESSAGE_FIELDS)
report = checklist(graph)
scope_row = next(item for item in report['items'] if item['id'] == 'scopes')
check(
    'the missing scopes are listed',
    scope_row['ok'] is False
    and 'pages_read_engagement' in scope_row['detail']
    and 'pages_manage_metadata' in scope_row['detail'],
    scope_row,
)
expiry_row = next(item for item in report['items'] if item['id'] == 'expiry')
check('expiry is only a warning', expiry_row['ok'] is None and expiry_row['detail'], expiry_row)

# reading post insights is optional, so a token without read_insights only gets a warning
insights_row = row_of(report, 'insights')
check(
    'the insights row warns and names read_insights when the token lacks it',
    insights_row.get('ok') is None
    and insights_row.get('detail') == 'read_insights'
    and insights_row.get('fix'),
    insights_row,
)
graph = FakeGraph(scopes=FULL_SCOPES + ['read_insights'])
graph.page_fields = list(MESSAGE_FIELDS)
report = checklist(graph)
insights_row = row_of(report, 'insights')
check(
    'the insights row turns green once the token has read_insights',
    insights_row.get('ok') is True and report['ok'],
    insights_row,
)

# 6. Bad input is refused before Graph is touched

graph = FakeGraph()
bad_inputs = (
    ('non-digit page id', ('abc', APP_ID, APP_SECRET, PAGE_TOKEN, WEBHOOK)),
    ('short app secret', (PAGE_ID, APP_ID, 'abc', PAGE_TOKEN, WEBHOOK)),
    ('short token', (PAGE_ID, APP_ID, APP_SECRET, 'EAA', WEBHOOK)),
    ('plain http', (PAGE_ID, APP_ID, APP_SECRET, PAGE_TOKEN, 'http://1.2.3.4/messenger/webhook')),
)
for label, arguments in bad_inputs:
    outcome = through(
        graph, lambda client, given=arguments: messenger_setup.connect(*given, 'vt', client=client)
    )
    check(f'refused: {label}', not outcome.get('ok') and outcome.get('error'), outcome)
check('bad input never reaches Graph', not graph.calls, graph.calls)
outcome = through(
    graph,
    lambda client: messenger_setup.connect(
        PAGE_ID, APP_ID, APP_SECRET, PAGE_TOKEN, 'http://x/messenger/webhook', 'vt', client=client
    ),
)
check('the plain-HTTP refusal names its step', outcome.get('step') == 'https', outcome)

# 7. Routes: the account keeps the Page token, connecting again updates it, and no response
#    carries a secret

from fastapi.testclient import TestClient  # noqa: E402

import channel_accounts  # noqa: E402
import main  # noqa: E402
import messenger_bot  # noqa: E402

connect_args = {}


async def successful_connect(
    page_id, app_id, app_secret, token, webhook_url, verify_token, client=None
):
    connect_args.update(webhook_url=webhook_url, verify=verify_token)
    return {
        'ok': True,
        'page_token': PAGE_TOKEN,
        'page_name': PAGE_NAME,
        'repair_errors': [],
        'check': {'ok': True, 'items': []},
    }


real_connect = messenger_setup.connect
messenger_setup.connect = successful_connect
# behind the HTTPS tunnel the server sees localhost plus the headers the proxy forwards
client = TestClient(
    main.app,
    base_url='http://localhost',
    headers={'x-forwarded-proto': 'https', 'x-forwarded-host': 'naota.example.com'},
)
form = {
    'page_id': PAGE_ID,
    'app_id': APP_ID,
    'app_secret': APP_SECRET,
    'token': SHORT_USER,
    'label': '',
}
reply = client.post('/messenger/connect', json=form)
reply_body = reply.json()
check('the connect route succeeds', reply.status_code == 200 and reply_body.get('ok'), reply_body)
check(
    'the webhook address is built from the request',
    connect_args.get('webhook_url') == WEBHOOK,
    connect_args,
)
check('a verify token is handed over', bool(connect_args.get('verify')))
accounts = channel_accounts.list_accounts(channel='messenger')
check('exactly one account is saved', len(accounts) == 1, accounts)
saved = (
    messenger_bot.split_credentials(channel_accounts.get_token(accounts[0]['id']))
    if accounts
    else {}
)
check(
    'the saved secret holds the Page token, not what was pasted',
    saved == {'page_id': PAGE_ID, 'access_token': PAGE_TOKEN, 'app_secret': APP_SECRET},
    saved,
)
check(
    'with no label the Page name is used', accounts and accounts[0]['label'] == PAGE_NAME, accounts
)
check(
    'the app id is kept in meta',
    accounts and (accounts[0].get('meta') or {}).get('app_id') == APP_ID,
)
check(
    'the response holds no secret',
    all(secret not in reply.text for secret in (PAGE_TOKEN, SHORT_USER, APP_SECRET)),
)
again = client.post('/messenger/connect', json=form).json()
check(
    'connecting a second time updates instead of duplicating',
    again.get('updated') and len(channel_accounts.list_accounts(channel='messenger')) == 1,
    again,
)
setup_info = client.get('/messenger/setup').json()
check(
    'setup lists the account and reports https',
    setup_info.get('https') and len(setup_info.get('accounts', [])) == 1,
    setup_info,
)
setup_text = json.dumps(setup_info)
check('setup holds no secret', all(secret not in setup_text for secret in (PAGE_TOKEN, APP_SECRET)))

messenger_setup.connect = real_connect
reply = client.post('/messenger/connect', json={**form, 'app_secret': 'short'})
check(
    'bad input gives a 400 with a reason',
    reply.status_code == 400 and reply.json().get('error'),
    reply.text,
)
reply = client.post('/messenger/check', json={'account_id': 'acc_nope'})
check('checking an unknown account gives 404', reply.status_code == 404)

if failures:
    print(f'\n{len(failures)} FAILED')
    sys.exit(1)
print('\nall ok')
