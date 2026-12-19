"""Google key handling: "change key" may borrow a saved key, and deleting the last copy warns first.

Run with: python tests/run.py google_key_last_copy

Offline: endpoints are called directly with a stand-in request, and the OAuth sign-in is stubbed.

Why it matters: Google reveals a client secret (or a service account key) only once, at creation.
Naota stores keys per connection and has no separate key vault (the owner's choice, 2026-11-16),
so two moments count:
- an account's "change key" form can take a key another Google account already holds (copied on
  the server);
- the delete dialog points out when this account holds the only copy of its key.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  (puts server/ on sys.path, see tests/python/_paths.py)
import asyncio
import os
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-lastkey-')

import main  # noqa: E402
import mcp_store  # noqa: E402
import purge  # noqa: E402

failed_checks = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_checks.append(label)


class Request:
    """Minimal request object: a fixed local URL and a JSON body."""

    url = SimpleNamespace(scheme='http', netloc='localhost:7777')
    headers = {}

    def __init__(self, data):
        self.data = data

    async def json(self):
        return dict(self.data)


def new_connection(connector_id, label, fields, auth='oauth'):
    connection_id, error = mcp_store.add_connection(
        connector_id, {'label': label, 'auth': auth, 'fields': fields}
    )
    assert connection_id and not error, error
    return connection_id


def is_last_copy(connection_id):
    return mcp_store.holds_last_key(connection_id)


def secret_of(connection_id):
    return mcp_store.connection_secrets(connection_id).get('client_secret')


def call(endpoint, body):
    return asyncio.run(endpoint(Request(body)))


KEY_A = {'client_id': 'A.apps.googleusercontent.com', 'client_secret': 'GOCSPX-A'}
KEY_B = {'client_id': 'B.apps.googleusercontent.com', 'client_secret': 'GOCSPX-B'}
SERVICE_ACCOUNT = '{"type": "service_account", "client_email": "bot@x.iam.gserviceaccount.com"}'

calendar = new_connection('google-calendar', 'Lịch', KEY_A)
ads = new_connection('google-ads', 'Ads', dict(KEY_A, developer_token='DEV'))
analytics = new_connection('google-analytics', 'Analytics', KEY_B)
sheets = new_connection(
    'google-sheets', 'Sheets', {'service_account': SERVICE_ACCOUNT, 'folder_id': 'F'}, auth='apikey'
)
keep = new_connection(
    'google-keep',
    'Keep',
    {'google_email': 'x@gmail.com', 'master_token': 'aas_et/x'},
    auth='apikey',
)

# holds_last_key: a plain yes/no worked out on the server.
check('Calendar shares key A with Ads, so it is not the last copy', is_last_copy(calendar) is False)
check('Ads shares key A with Calendar, so it is not the last copy', is_last_copy(ads) is False)
check('Analytics is the only holder of key B: last copy', is_last_copy(analytics) is True)
check('Sheets is the only holder of its service account: last copy', is_last_copy(sheets) is True)
check('Keep holds no reusable key, so there is nothing to warn about', is_last_copy(keep) is False)
check('an unknown connection answers no', is_last_copy('nope') is False)

# A Search Console account with the same service account lifts the warning from Sheets.
search_console = new_connection(
    'google-search-console', 'Search Console', {'service_account': SERVICE_ACCOUNT}, auth='apikey'
)
check(
    'Sheets and Search Console share the service account, so neither is the last copy',
    is_last_copy(sheets) is False and is_last_copy(search_console) is False,
)


# The delete dialog gets this from the purge plan.
def plan_items(connection_id):
    return purge.plan_connection(connection_id).get('items') or []


def plan_kinds(connection_id):
    return [item['kind'] for item in plan_items(connection_id)]


check(
    "deleting Analytics lists 'last copy of this Google key'", 'last_key' in plan_kinds(analytics)
)
check(
    'that line comes right after the connection itself',
    plan_kinds(analytics)[:2] == ['connection', 'last_key'],
)
check('deleting Calendar does not list it', 'last_key' not in plan_kinds(calendar))
warning = next(item for item in plan_items(analytics) if item['kind'] == 'last_key')
check(
    'the line explains why and what to do',
    bool(warning.get('note')) and 'GOCSPX' not in str(warning),
)
check('no key value leaks into the plan', 'GOCSPX-B' not in str(purge.plan_connection(analytics)))

# Change key: Analytics borrows Calendar's key through /connect/update.
reply = call(main.connect_update, {'id': analytics, 'fields': {}, 'reuse_from': calendar})
borrowed = mcp_store.connection_secrets(analytics)
check(
    "/connect/update with reuse_from copies the donor's client id and secret",
    reply.get('ok')
    and borrowed.get('client_id') == KEY_A['client_id']
    and borrowed.get('client_secret') == KEY_A['client_secret'],
)
check(
    'after borrowing, key B is gone and Analytics stops being a last copy',
    is_last_copy(analytics) is False,
)

# Whatever is typed into the form beats the borrowed value.
call(
    main.connect_update,
    {'id': analytics, 'fields': {'client_secret': 'GOCSPX-typed'}, 'reuse_from': calendar},
)
check('a typed value beats the borrowed one', secret_of(analytics) == 'GOCSPX-typed')

# A donor from outside the Google family lends nothing.
not_google = new_connection('custom', 'not google', {}, auth='header')
calendar_before = mcp_store.connection_secrets(calendar)
call(main.connect_update, {'id': calendar, 'fields': {}, 'reuse_from': not_google})
check(
    'a donor outside the family changes nothing',
    mcp_store.connection_secrets(calendar) == calendar_before,
)

# Change key on an OAuth account: borrow first, then sign in again (sign-in is stubbed).
fake_start = AsyncMock(return_value={'ok': True, 'url': 'https://accounts.google.com/x'})
with patch.object(main.oauth_mcp, 'start_auth', fake_start):
    reply = call(
        main.connect_oauth_start,
        {'id': calendar, 'connector_id': 'google-calendar', 'fields': {}, 'reuse_from': analytics},
    )
check(
    "the OAuth change-key form takes the donor's key before signing in",
    reply.get('ok') and secret_of(calendar) == 'GOCSPX-typed',
)

if failed_checks:
    print(f'\nFAIL - test_google_key_last_copy: {len(failed_checks)} failed: {failed_checks}')
    sys.exit(1)
print('\nOK - test_google_key_last_copy: all passed')
