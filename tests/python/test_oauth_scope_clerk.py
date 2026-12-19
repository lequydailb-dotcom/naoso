"""An OAuth MCP connection must not request scopes the provider forbids.

Run alone, offline:  python tests/run.py oauth_scope_clerk

The incident: connecting Higgsfield ended in invalid_grant. The real error was sitting in the
callback URL. Higgsfield signs in through Clerk, and Clerk had answered invalid_scope, "OAuth 2.0
Client is not allowed to request scope 'private_metadata'". Naota had asked for the sign-in
server's entire `scopes_supported` list, then ignored the error parameter on the callback and
went to exchange an empty code.

Guarded here:
  1. Scopes are chosen in MCP order: WWW-Authenticate first, then protected resource metadata,
     and the sign-in server's list only as a last resort.
  2. On invalid_scope the refused scope is dropped and the sign-in page reopens by itself (with a
     retry limit); an empty code is never exchanged.
  3. Any other authorization error is reported as that error, and the error page escapes the
     provider's text.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import urllib.parse
from unittest.mock import AsyncMock, patch

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-oauth-scope-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import oauth_mcp  # noqa: E402
import mcp_store  # noqa: E402

problems = []


def check(label, passed, detail=''):
    tail = '  [' + str(detail) + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        problems.append(label)


CLERK_SCOPES = [
    'openid',
    'profile',
    'email',
    'public_metadata',
    'private_metadata',
    'offline_access',
]
CLERK_REFUSAL = "OAuth 2.0 Client is not allowed to request scope 'private_metadata'"


def pick(metadata, entry=None):
    return oauth_mcp._pick_scopes(dict(metadata, scopes_supported=CLERK_SCOPES), entry or {})


# Part 1: which scopes get requested.
check(
    'CANARY: không có nguồn nào khác thì vẫn dùng danh sách máy chủ đăng nhập',
    pick({}) == CLERK_SCOPES,
)
check(
    'protected resource metadata thắng danh sách máy chủ đăng nhập',
    pick({'_prm_scopes': ['openid', 'email']}) == ['openid', 'email'],
)
check(
    'scope trong WWW-Authenticate thắng tất cả',
    pick({'_prm_scopes': ['openid'], '_www_scope': 'mcp:tools email'}) == ['mcp:tools', 'email'],
)
check(
    'phạm vi đã bị từ chối thì bỏ ở mọi nguồn',
    'private_metadata' not in pick({}, {'blocked_scopes': ['private_metadata']}),
)
check('scope_omit: không gửi phạm vi nào', pick({}, {'scope_omit': True}) == [])
check(
    'đọc được tên phạm vi trong lời báo của Clerk',
    oauth_mcp._scope_bi_tu_choi(CLERK_REFUSAL + '.') == ['private_metadata'],
)

# Part 2: the real flow against a fake server, offline. start_auth, then a callback carrying
# invalid_scope, then a fresh sign-in page.
connection_id, error = mcp_store.add_connection(
    'custom', {'label': 'Higgsfield', 'url': 'https://mcp.higgsfield.example/mcp', 'auth': 'oauth'}
)
assert not error, error
# Pretend the client was registered earlier, so no dynamic registration is attempted.
tokens = oauth_mcp._load()
tokens[connection_id] = {'client_id': 'dcr-client-1'}
oauth_mcp._save(tokens)
SIGN_IN_METADATA = {
    'authorization_endpoint': 'https://clerk.example/oauth/authorize',
    'token_endpoint': 'https://clerk.example/oauth/token',
    'scopes_supported': CLERK_SCOPES,
    '_www_scope': '',
    '_prm_scopes': [],
}
CALLBACK = 'http://localhost:7777/connect/oauth/callback'


def query_of(url):
    return dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))


def scopes_in(query):
    return query.get('scope', '').split()


async def flow():
    with patch.object(oauth_mcp, '_discover', AsyncMock(return_value=dict(SIGN_IN_METADATA))):
        first = await oauth_mcp.start_auth(connection_id, CALLBACK)
        first_query = query_of(first['url'])
        check(
            'lần đầu: máy chủ không khai gì hơn nên vẫn xin danh sách của máy chủ đăng nhập',
            'private_metadata' in scopes_in(first_query),
            first_query,
        )
        token_client = AsyncMock()
        with patch.object(oauth_mcp.httpx, 'AsyncClient', token_client):
            refused = await oauth_mcp.handle_callback(
                first_query['state'], '', 'invalid_scope', CLERK_REFUSAL
            )
        check('CANARY: invalid_scope thì KHÔNG đem code rỗng đi đổi', not token_client.called)
        check(
            'invalid_scope: trả trang đăng nhập mới để chuyển thẳng sang',
            bool(refused.get('retry_url')),
            refused,
        )
        retry_query = query_of(refused.get('retry_url', '?'))
        check(
            'trang đăng nhập mới không còn private_metadata, vẫn giữ phạm vi khác',
            'private_metadata' not in scopes_in(retry_query) and 'openid' in scopes_in(retry_query),
            retry_query,
        )
        check(
            'nhớ phạm vi bị từ chối cho lần Kết nối sau',
            oauth_mcp._load()[connection_id].get('blocked_scopes') == ['private_metadata'],
        )
        # Keeps being refused with a message that names no scope: try once with no scope at all,
        # then give up at the limit instead of looping forever.
        unnamed = await oauth_mcp.handle_callback(retry_query['state'], '', 'invalid_scope', 'nope')
        unnamed_query = query_of(unnamed.get('retry_url', '?'))
        check(
            'lời báo không nêu tên phạm vi: thử lại không gửi scope',
            'scope' not in unnamed_query,
            unnamed,
        )
        exhausted = await oauth_mcp.handle_callback(
            unnamed_query.get('state', ''), '', 'invalid_scope', 'nope'
        )
        check(
            'chạm trần thử lại: báo lỗi rõ, không chuyển tiếp nữa',
            not exhausted.get('retry_url') and 'invalid_scope' in (exhausted.get('error') or ''),
            exhausted,
        )
        another_start = await oauth_mcp.start_auth(connection_id, CALLBACK)
        denied = await oauth_mcp.handle_callback(
            query_of(another_start['url'])['state'], '', 'access_denied', '<b>user said no</b>'
        )
        check(
            'từ chối thường: báo đúng lỗi, không thử lại',
            not denied.get('retry_url') and 'access_denied' in denied.get('error', ''),
            denied,
        )


asyncio.run(flow())

# Part 3: the callback route redirects on retry_url and escapes the error text.
import main  # noqa: E402


async def callback_route():
    retry_reply = AsyncMock(return_value={'ok': False, 'retry_url': 'https://x/a'})
    with patch.object(main.oauth_mcp, 'handle_callback', retry_reply):
        response = await main.connect_oauth_callback(
            state='s', code='', error='invalid_scope', error_description='d'
        )
    check(
        'route: có retry_url thì chuyển hướng 302',
        response.status_code == 302 and response.headers.get('location') == 'https://x/a',
    )
    hostile_reply = AsyncMock(return_value={'ok': False, 'error': '<script>alert(1)</script>'})
    with patch.object(main.oauth_mcp, 'handle_callback', hostile_reply):
        response = await main.connect_oauth_callback(
            state='s', code='', error='access_denied', error_description='x'
        )
    page = response.body.decode()
    check(
        'route: chuyển error và error_description xuống oauth_mcp',
        hostile_reply.call_args.args[2:] == ('access_denied', 'x'),
        hostile_reply.call_args,
    )
    check(
        'route: lời báo lỗi được escape',
        '<script>' not in page and '&lt;script&gt;' in page,
        page[-200:],
    )


asyncio.run(callback_route())
with open(__file__, encoding='utf-8') as this_file:
    check('no em dash', chr(0x2014) not in this_file.read())

print()
if problems:
    print(f'{len(problems)} FAIL: ' + ', '.join(problems))
    sys.exit(1)
print('ALL PASS')
