"""`oauth_env`: a STDIO connector receives its Google sign-in as environment variables.

Run alone:  python tests/run.py oauth_env
Offline and without pytest. A fake token is written straight into the OAuth store, the same
trick test_google_ads_oauth.py uses.

Background: `oauth_file` gives a server an ADC file, which suits Google Ads and Analytics. Stape's
Tag Manager MCP instead reads GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET and GOOGLE_REFRESH_TOKEN from
the environment and never opens a file. Without this bridge a Tag Manager pack could not reuse the
Google sign-in Naota already manages.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-oauthenv-'))

import mcp_catalog  # noqa: E402
import mcp_store  # noqa: E402
import oauth_mcp  # noqa: E402
import packs  # noqa: E402
import secrets_store  # noqa: E402

problems = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        problems.append(label)


GOOGLE_VARIABLES = {
    'client_id': 'GOOGLE_CLIENT_ID',
    'client_secret': 'GOOGLE_CLIENT_SECRET',
    'refresh_token': 'GOOGLE_REFRESH_TOKEN',
}
CLIENT_ID = 'CID.apps.googleusercontent.com'
CLIENT_SECRET = 'GOCSPX-secret'
REFRESH = 'RT-SECRET'


def catalog_entry(entry_id, with_env):
    entry = {
        'id': entry_id,
        'name': 'Env OAuth test',
        'transport': 'stdio',
        'command': 'npx',
        'args': ['-y', 'some-mcp@latest'],
        'auth': {
            'type': 'oauth',
            'provider': 'google',
            'fields': [{'key': 'client_id'}, {'key': 'client_secret'}],
        },
    }
    if with_env:
        entry['oauth_env'] = GOOGLE_VARIABLES
    return entry


BRIDGED = catalog_entry('env-oauth-test', with_env=True)
UNBRIDGED = catalog_entry('no-env-oauth-test', with_env=False)
TEST_ENTRIES = {BRIDGED['id']: BRIDGED, UNBRIDGED['id']: UNBRIDGED}

# Let the catalog know the two test entries while every real entry still resolves.
original_get = mcp_catalog.get
mcp_catalog.get = lambda entry_id: TEST_ENTRIES.get(entry_id) or original_get(entry_id)


def pretend_signed_in(connection_id, refresh=REFRESH):
    """Store a completed sign-in in the shape handle_callback leaves behind."""
    tokens = oauth_mcp._load()
    tokens[connection_id] = {
        'access_token': secrets_store.encrypt('AT-SHORT'),
        'refresh_token': secrets_store.encrypt(refresh) if refresh else '',
        'provider': 'google',
        'expires_at': 0,
    }
    oauth_mcp._save(tokens)


def resolved_env(connection_id):
    for connection in mcp_store.resolved(enabled_only=False):
        if connection['id'] == connection_id:
            return connection.get('env') or {}
    return {}


def connect(entry, label, **fields):
    return mcp_store.add_connection(
        entry['id'], {'label': label, 'auth': 'oauth', 'fields': fields}
    )


# credentials_env called directly.
check('empty mapping -> nothing', oauth_mcp.credentials_env('missing', {}) == {})
check('not a dict -> nothing', oauth_mcp.credentials_env('missing', ['GOOGLE_REFRESH_TOKEN']) == {})
check('not signed in -> nothing', oauth_mcp.credentials_env('missing', GOOGLE_VARIABLES) == {})

gtm_id, error = connect(BRIDGED, 'gtm', client_id=CLIENT_ID, client_secret=CLIENT_SECRET)
check('connection created', bool(gtm_id) and not error)
check(
    'before sign-in the process gets no half sign-in',
    oauth_mcp.credentials_env(gtm_id, GOOGLE_VARIABLES) == {},
)

pretend_signed_in(gtm_id)
check(
    'signed in -> all three variables',
    oauth_mcp.credentials_env(gtm_id, GOOGLE_VARIABLES)
    == {
        'GOOGLE_CLIENT_ID': CLIENT_ID,
        'GOOGLE_CLIENT_SECRET': CLIENT_SECRET,
        'GOOGLE_REFRESH_TOKEN': REFRESH,
    },
)
asking_for_access = dict(GOOGLE_VARIABLES, access_token='GOOGLE_ACCESS_TOKEN')
check(
    'the short-lived access token is never handed out',
    'AT-SHORT' not in oauth_mcp.credentials_env(gtm_id, asking_for_access).values(),
)
check(
    'a part outside the closed list is ignored',
    oauth_mcp.credentials_env(gtm_id, {'password': 'X', 'refresh_token': 'R'}) == {'R': REFRESH},
)
check(
    'only the parts asked for',
    oauth_mcp.credentials_env(gtm_id, {'refresh_token': 'R'}) == {'R': REFRESH},
)

# The whole path through resolved().
spawn_env = resolved_env(gtm_id)
check('resolved() sets GOOGLE_REFRESH_TOKEN', spawn_env.get('GOOGLE_REFRESH_TOKEN') == REFRESH)
check(
    'resolved() sets the client pair',
    spawn_env.get('GOOGLE_CLIENT_ID') == CLIENT_ID
    and spawn_env.get('GOOGLE_CLIENT_SECRET') == CLIENT_SECRET,
)

# A variable typed on the connection by hand beats the bridge, the same way a pasted ADC file
# beats oauth_file.
mcp_store.update_connection(gtm_id, {'env': {'GOOGLE_REFRESH_TOKEN': 'BY-HAND'}})
check(
    'a value set by hand on the connection wins',
    resolved_env(gtm_id).get('GOOGLE_REFRESH_TOKEN') == 'BY-HAND',
)

# Without a client secret nothing is passed at all, so the server starts unconfigured and names
# the missing variable itself.
secretless_id, _ = connect(BRIDGED, 'no secret', client_id='ONLY-ID')
pretend_signed_in(secretless_id)
check(
    'no client secret -> no variables',
    oauth_mcp.credentials_env(secretless_id, GOOGLE_VARIABLES) == {},
)
check(
    'no client secret -> resolved() adds none',
    'GOOGLE_REFRESH_TOKEN' not in resolved_env(secretless_id),
)

# CANARY: the same sign-in on an entry with no oauth_env leaves the environment clean. That proves
# the checks above measure the oauth_env bridge and not some other path that copies tokens.
plain_id, _ = connect(UNBRIDGED, 'plain', client_id='C', client_secret='S')
pretend_signed_in(plain_id)
check(
    'CANARY: without oauth_env the token stays out of the environment',
    REFRESH not in resolved_env(plain_id).values(),
)

# A pack declaring oauth_env runs code, so it lands in the code tier.
check('oauth_env is listed as a field that runs something', 'oauth_env' in packs._CODE_FIELD)
empty_pack = Path(tempfile.mkdtemp(prefix='naota-oauthenv-pack-'))
http_with_env = [{'id': 'x', 'transport': 'http', 'oauth_env': GOOGLE_VARIABLES}]
check(
    'a connector with only oauth_env makes the pack tier code',
    packs._tier(empty_pack, http_with_env) == 'code',
)

if problems:
    print(f'\nFAIL - test_oauth_env: {len(problems)} failed: {problems}')
    sys.exit(1)
print('\nOK - test_oauth_env: all passed')
