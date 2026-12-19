"""ChatGPT OAuth sign-in, focused on the BROWSER flow (Authorization Code + PKCE).

    python tests/run.py openai_oauth

Offline: the token exchange (_exchange) and HTTP calls are faked. Covered: PKCE generation,
the /oauth/authorize URL, pulling the code out of a pasted callback URL, the state check,
the right redirect_uri for the device versus browser flows, and start_device retrying when
OpenAI is slow to answer.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see _paths.py)
import base64
import hashlib
import os
import sys
import tempfile
from urllib.parse import parse_qs
from urllib.parse import urlparse

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-oauthtest-')

import openai_oauth  # noqa: E402

_failures = []


def expect(label, passed):
    print(('ok  ' if passed else 'FAIL ') + label)
    if not passed:
        _failures.append(label)


BROWSER_CALLBACK = 'http://localhost:1455/auth/callback'


def s256_challenge(verifier):
    digest = hashlib.sha256(verifier.encode('ascii')).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')


def callback(query):
    return f'{BROWSER_CALLBACK}?{query}'


def finish_status(pasted):
    return openai_oauth.finish_browser(pasted)['status']


# ---- 1. PKCE follows RFC 7636 ----
verifier, challenge = openai_oauth._gen_pkce()
expect('verifier độ dài 43-128', 43 <= len(verifier) <= 128)
expect("verifier không có padding '='", '=' not in verifier)
expect('challenge = base64url(sha256(verifier))', challenge == s256_challenge(verifier))
expect('verifier ngẫu nhiên mỗi lần', openai_oauth._gen_pkce()[0] != verifier)

# ---- 2. start_browser builds a complete /oauth/authorize URL ----
started = openai_oauth.start_browser()
authorize_url = started.get('authorize_url')
expect(
    'trả authorize_url',
    isinstance(authorize_url, str) and authorize_url.startswith(openai_oauth.OAUTH_AUTHORIZE_URL),
)
expect('redirect_uri = loopback 1455', started.get('redirect_uri') == BROWSER_CALLBACK)
query = parse_qs(urlparse(authorize_url).query)
expect('response_type=code', query.get('response_type') == ['code'])
expect('client_id đúng', query.get('client_id') == [openai_oauth.CLIENT_ID])
expect('redirect_uri trong URL khớp', query.get('redirect_uri') == [BROWSER_CALLBACK])
expect('code_challenge_method=S256', query.get('code_challenge_method') == ['S256'])
expect('scope offline_access (có refresh)', 'offline_access' in (query.get('scope') or [''])[0])
expect('có state', bool((query.get('state') or [''])[0]))
# The challenge in the URL must belong to the verifier kept in the pending state.
pending_verifier = openai_oauth._browser_pending['verifier']
expect(
    'challenge trong URL khớp verifier pending',
    query.get('code_challenge') == [s256_challenge(pending_verifier)],
)
expect('pending giữ state khớp URL', openai_oauth._browser_pending['state'] == query['state'][0])

# ---- 3. finish_browser error branches (no network) ----
openai_oauth._browser_pending.clear()
expect('chưa start → lỗi', finish_status('http://x/?code=a') == 'error')

openai_oauth.start_browser()
pending_state = openai_oauth._browser_pending['state']
expect('callback rỗng → lỗi', finish_status('') == 'error')
expect('URL không có code → lỗi', finish_status(callback('state=' + pending_state)) == 'error')
expect('state sai → lỗi', finish_status(callback('code=C&state=WRONG')) == 'error')
expect('OpenAI trả error → lỗi', finish_status(callback('error=access_denied')) == 'error')

# ---- 4. finish_browser happy path (fake _exchange; _save_tokens writes the temp settings) ----
real_exchange = openai_oauth._exchange  # restored for section 5
exchange_args = {}


def fake_exchange(code, code_verifier, redirect_uri=None):
    exchange_args.update(code=code, verifier=code_verifier, redirect_uri=redirect_uri)
    return {'access_token': 'AT', 'refresh_token': 'RT', 'id_token': '', 'expires_in': 3600}


openai_oauth._exchange = fake_exchange
openai_oauth.start_browser()
pending_state = openai_oauth._browser_pending['state']
pending_verifier = openai_oauth._browser_pending['verifier']
outcome = openai_oauth.finish_browser(callback('code=THECODE&state=' + pending_state))
expect('happy path → connected', outcome.get('status') == 'connected')
expect('truyền đúng code cho _exchange', exchange_args.get('code') == 'THECODE')
expect('truyền đúng verifier pending', exchange_args.get('verifier') == pending_verifier)
expect(
    'dùng redirect_uri browser (không phải deviceauth)',
    exchange_args.get('redirect_uri') == BROWSER_CALLBACK,
)
expect('pending được dọn sau khi xong', not openai_oauth._browser_pending)
expect('token đã lưu vào settings', openai_oauth.status().get('connected') is True)

# Pasting the bare code instead of the whole URL works too.
openai_oauth.disconnect()
openai_oauth.start_browser()
outcome = openai_oauth.finish_browser('BAREPKCECODE')
expect(
    'dán code trần → connected',
    outcome.get('status') == 'connected' and exchange_args.get('code') == 'BAREPKCECODE',
)

# ---- 5. _exchange sends the right redirect_uri (device by default, browser on request) ----
last_post = {}


class TokenResponse:
    def raise_for_status(self):
        return None

    def json(self):
        return {'access_token': 'x'}


def record_post(url, data=None, headers=None, timeout=None):
    last_post.clear()
    last_post.update(url=url, data=data)
    return TokenResponse()


openai_oauth._exchange = real_exchange
openai_oauth.httpx.post = record_post
openai_oauth._exchange('C', 'V')
expect(
    'device mặc định → redirect deviceauth',
    last_post['data']['redirect_uri'] == openai_oauth.REDIRECT_URI,
)
openai_oauth._exchange('C', 'V', redirect_uri=openai_oauth.BROWSER_REDIRECT_URI)
expect(
    'browser → redirect loopback 1455',
    last_post['data']['redirect_uri'] == BROWSER_CALLBACK,
)

# ============================================================
# start_device: OpenAI's device endpoint is often slow, so it must RETRY
# ============================================================
# Seen in use: the Codex sign-in spun for a long time and only sometimes produced a code. The
# old code made exactly ONE call with a 20 second limit, so one slow beat ruined the whole
# sign-in. Retrying is safe because each attempt only requests a fresh device code; nothing
# is bound to an account yet.
import httpx  # noqa: E402
import time as _t  # noqa: E402


class DeviceResponse:
    def __init__(self, status_code=200, data=None):
        self.status_code = status_code
        self._data = data or {}
        self.text = 'loi'

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError('loi', request=None, response=self)


def run_start_device(responses):
    """Call start_device against a scripted series of responses or exceptions.

    The last item repeats once the list runs out. Returns (result or raised error, calls made).
    """
    calls = 0
    saved_post, saved_sleep = httpx.post, _t.sleep

    def scripted_post(*args, **kwargs):
        nonlocal calls
        item = responses[min(calls, len(responses) - 1)]
        calls += 1
        if isinstance(item, Exception):
            raise item
        return item

    try:
        httpx.post = scripted_post
        _t.sleep = lambda seconds: None  # never really wait inside a test
        try:
            return openai_oauth.start_device(), calls
        except Exception as error:
            return error, calls
    finally:
        httpx.post, _t.sleep = saved_post, saved_sleep


GOOD = DeviceResponse(200, {'device_auth_id': 'd1', 'user_code': 'ABCD-1234', 'interval': 5})

result, calls = run_start_device([GOOD])
expect('lần đầu đã tốt thì gọi đúng một lần', calls == 1 and isinstance(result, dict))
expect(
    'và trả về mã cho người dùng đọc',
    isinstance(result, dict) and result.get('user_code') == 'ABCD-1234',
)

result, calls = run_start_device([httpx.TimeoutException('qua han'), GOOD])
expect('hết hạn một nhịp thì THỬ LẠI chứ không bỏ cuộc', calls == 2 and isinstance(result, dict))

result, calls = run_start_device([DeviceResponse(503), GOOD])
expect('OpenAI lỗi 5xx cũng thử lại', calls == 2 and isinstance(result, dict))

result, calls = run_start_device([httpx.TimeoutException('qua han')])
expect('hết hạn cả ba lần thì dừng, không thử mãi', calls == 3)
# The message must name the real cause: "took too long" and "OpenAI refused" need different
# reactions, and one generic error leaves the user unsure whether to retry or check the network.
expect(
    'và nói rõ là bên kia không trả lời kịp',
    isinstance(result, Exception) and 'không trả lời kịp' in str(result),
)

result, calls = run_start_device([DeviceResponse(400)])
expect('lỗi 4xx là lỗi thật, KHÔNG thử lại vô ích', calls == 1)
expect('và nói rõ OpenAI từ chối', isinstance(result, Exception) and 'từ chối' in str(result))

print()
if _failures:
    print(f'THẤT BẠI {len(_failures)}: {_failures}')
    sys.exit(1)
print('OK - test_openai_oauth: tất cả pass')
