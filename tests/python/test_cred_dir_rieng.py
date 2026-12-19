"""Connectors that cache their own token outside Naota get a private token folder per connection,
and removing the connection removes that folder too.

    python tests/run.py cred_dir_rieng

Plain script, no pytest, no network.

Why it exists: a user removed and re-added Google Calendar many times and it kept reporting a
missing scope. They were in fact on the `google-workspace` connector, not the standalone Calendar
card, and that connector launches `workspace-mcp`, a server that runs its own OAuth flow and keeps
the token under `~/.google_workspace_mcp/credentials`, where Naota never looks.

So removing the connection in Naota cleaned nothing. On re-add the child process found the old
token file, skipped the sign-in screen, and a token issued with too few scopes stayed that way
forever: exactly the loop the user was stuck in. On top of that every account shared that one
folder, so two connections overwrote each other.

The fix tested here: one token folder per connection (env `WORKSPACE_MCP_CREDENTIALS_DIR`), the
folder is deleted with the connection, and a "sign in again" button drops the token while keeping
the connection.
"""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: E402,F401
import json
import re
import sys

import mcp_catalog
import mcp_store

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def function_body(source, name):
    """Text of top-level function `name` in `source`, up to the next top-level def."""
    return source.split(f'def {name}')[1].split('\ndef ')[0]


def connection(connector_id, slug, conn_id='x'):
    return {'id': conn_id, 'connector_id': connector_id, 'slug': slug}


CRED_ENV = 'WORKSPACE_MCP_CREDENTIALS_DIR'
catalog = json.loads((ROOT / 'system' / 'mcp-catalog.json').read_text(encoding='utf-8'))

# Part 1: every connector that launches workspace-mcp declares its own token folder.
workspace_connectors = [
    entry for entry in catalog['connectors'] if 'workspace-mcp@latest' in (entry.get('args') or [])
]
check('found the connectors that run workspace-mcp', len(workspace_connectors) >= 2)
undeclared = [
    entry['id']
    for entry in workspace_connectors
    if (entry.get('cred_dir') or {}).get('env') != CRED_ENV
]
check(
    'every workspace-mcp connector declares cred_dir: ' + (', '.join(undeclared) or 'all good'),
    not undeclared,
)

# Part 2: _cred_dir gives each connection its own folder.
first_conn = connection('google-workspace', 'acc-mot', conn_id='id1')
second_conn = connection('google-workspace', 'acc-hai', conn_id='id2')
first_dir = mcp_store._cred_dir(first_conn)
second_dir = mcp_store._cred_dir(second_conn)
check('a declaring connector gets a path back', first_dir is not None)
check('the env name is the one workspace-mcp reads', (first_dir or {}).get('env') == CRED_ENV)
check(
    'two accounts get two DIFFERENT folders (no shared token)',
    first_dir and second_dir and first_dir['path'] != second_dir['path'],
)
check(
    "the folder lives under Naota's STATE_DIR, not the user's home",
    first_dir and 'connector-cred' in str(first_dir['path']),
)
check(
    'CANARY: a connector without cred_dir gets None (no stray folder)',
    mcp_store._cred_dir(connection('google-calendar', 's')) is None,
)
check(
    'CANARY: an unknown connector also gets None',
    mcp_store._cred_dir(connection('khong-co-that', 's')) is None,
)

# Part 3: forget_cred_dir really deletes the folder.
token_folder = first_dir['path']
token_folder.mkdir(parents=True, exist_ok=True)
(token_folder / 'token.json').write_text('{}', encoding='utf-8')
check('a fake token folder was set up for the test', (token_folder / 'token.json').exists())
check('forget_cred_dir reports it deleted something', mcp_store.forget_cred_dir(first_conn) is True)
check('the token folder is really gone (next start must sign in)', not token_folder.exists())
check(
    'a second call does not crash and returns False', mcp_store.forget_cred_dir(first_conn) is False
)
check('passing None does not crash', mcp_store.forget_cred_dir(None) is False)
check(
    'a connection of a connector without cred_dir -> False, nothing touched',
    mcp_store.forget_cred_dir(connection('google-calendar', 's')) is False,
)

# Part 4: deleting a connection takes its token with it (where the old loop broke).
store_source = (SERVER / 'mcp_store.py').read_text(encoding='utf-8')
check(
    'delete_connection clears the private token folder',
    'forget_cred_dir' in function_body(store_source, 'delete_connection'),
)
check(
    'resolved() passes the token folder env down to the child process',
    '_cred_dir(conn, template)' in store_source,
)

# Part 4b: changing a sign-in field (email, Client ID) also drops the old account's token.
# Real case: the user signed in again as another address but every tool still answered for the
# first one. The old token sat on disk, and USER_GOOGLE_EMAIL only picks which credential to use;
# it never forces a new sign-in. Keeping the token after a sign-in field changes means running as
# the wrong account.
update_body = function_body(store_source, 'update_connection')
merge_body = function_body(store_source, '_merge_secret_maps')
check(
    'update_connection clears the token when a sign-in field changes',
    'forget_cred_dir' in update_body,
)
check(
    'only clears when the value REALLY differs (same value again, no forced sign-in)',
    'if _merge_secret_maps(conn, patch):' in update_body
    and 'sign_in_changed = True' in merge_body
    and '!=' in merge_body,
)
check(
    'an empty value keeps the old key as before and does not trigger a clear',
    'An empty value keeps the old one' in merge_body,
)

# Now run update_connection for real against an in-memory store, not just read its source.
import secrets_store  # noqa: E402

fake_store = {
    'connections': [
        {
            'id': 'cid-ws',
            'connector_id': 'google-workspace',
            'slug': 'ws-test',
            'label': 'ws',
            'enabled': True,
            'perm': 'safe',
            'secrets': {'user_email': secrets_store.encrypt('hi@vuong.ai')},
        }
    ]
}
real_load, real_save = mcp_store._load, mcp_store._save
mcp_store._load = lambda: fake_store
mcp_store._save = lambda data: None
try:
    workspace_conn = fake_store['connections'][0]
    cached_tokens = mcp_store._cred_dir(workspace_conn)['path']

    def plant_token():
        cached_tokens.mkdir(parents=True, exist_ok=True)
        (cached_tokens / 'hi@vuong.ai.json').write_text('{}', encoding='utf-8')

    plant_token()
    mcp_store.update_connection('cid-ws', {'fields': {'user_email': 'hi@vuong.ai'}})
    check(
        'typing the SAME email again keeps the token, no pointless sign-in', cached_tokens.is_dir()
    )

    mcp_store.update_connection('cid-ws', {'label': 'tên mới'})
    check('renaming only keeps the token', cached_tokens.is_dir())

    mcp_store.update_connection('cid-ws', {'fields': {'user_email': 'khac@vuong.ai'}})
    check(
        'switching the email to another account drops the old token (no more wrong account)',
        not cached_tokens.exists(),
    )

    plant_token()
    mcp_store.update_connection(
        'cid-ws', {'fields': {'client_id': 'moi.apps.googleusercontent.com'}}
    )
    check(
        'changing the Client ID also drops the token (it was issued to the old app)',
        not cached_tokens.exists(),
    )
finally:
    mcp_store._load, mcp_store._save = real_load, real_save
    if cached_tokens.exists():
        import shutil

        shutil.rmtree(cached_tokens, ignore_errors=True)

# Part 5: signing in again does not require deleting the connection.
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
check('there is a /connect/relogin endpoint', '"/connect/relogin"' in main_source)
relogin_body = main_source.split('@app.post("/connect/relogin")')[1].split('@app.post')[0]
check('relogin calls the token-clearing helper', 'forget_cred_dir_by_id' in relogin_body)
check(
    'relogin also kills the old session holding the token in memory',
    'pool.invalidate' in relogin_body,
)
check(
    'relogin does NOT delete the connection (token only)', 'delete_connection' not in relogin_body
)

# Part 6: the dashboard shows the button only for connectors with a private token folder.
console_js = (DASHBOARD / 'console.js').read_text(encoding='utf-8', errors='replace')
check('the dashboard has a sign-in-again button', 'data-m="relogin"' in console_js)
button_gated = re.search(
    r'\((\w+) && \1\.cred_dir\s*\?\s*\'<button class="conn-menu-btn" data-m="relogin">', console_js
)
check(
    'the button is gated on cred_dir so other sources get no extra button', button_gated is not None
)
check(
    'the button calls the right endpoint',
    re.search(r"""['"]/connect/relogin['"]""", console_js) is not None,
)
asks_first = re.search(r"""\w+ === ['"]relogin['"]\) \{[\s\S]{0,400}if \(!confirm\(""", console_js)
check('it asks for confirmation before dropping the token', asks_first is not None)

# Part 7: the cred_dir flag reaches the frontend as a plain bool (no env name leaks out).
public = {entry['id']: entry for entry in mcp_catalog.public_catalog()}
workspace_flag = public.get('google-workspace', {}).get('cred_dir')
check('public_catalog carries the cred_dir flag for google-workspace', workspace_flag is True)
check(
    'an ordinary connector has the flag off',
    public.get('google-calendar', {}).get('cred_dir') is False,
)
check(
    'the flag is a bool, not a dict (env name stays out of the frontend)',
    isinstance(workspace_flag, bool),
)

if failures:
    print(f'\nFAIL - test_cred_dir_rieng: {len(failures)} failed: {failures}')
    sys.exit(1)
print('\nOK - test_cred_dir_rieng: all passed')
