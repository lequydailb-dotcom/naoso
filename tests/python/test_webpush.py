"""Browser push notifications: the Web Push encryption must follow the standard, not merely run.

    python tests/python/test_webpush.py

Why this file exists
====================
Naota encrypts Web Push itself instead of installing `pywebpush`. That package pulls in
`http-ece`, which ships only as source and compiles at install time, so on some machines Naota
would simply fail to install. The price is that the encryption is OUR job, and it is the kind of
code that breaks silently: get one key-derivation step wrong and the function still returns the
right number of bytes, the push service still answers 201, and only the browser quietly shows
nothing. Nothing on Naota's side would ever reveal it.

So this test does not stop at "bytes came out". It checks three REAL properties:

  1. A closed encrypt/decrypt round trip (ECDH + HKDF + AES128GCM correct in both directions).
  2. The RFC 8188 frame: salt(16) | rs(4) | idlen(1) | key(65) | ciphertext. A wrong frame is
     thrown away by the browser before it even tries to decrypt.
  3. The VAPID signature (RFC 8292) is RAW r||s, 64 bytes, verifiable with the public key sent
     alongside. `cryptography` signs in DER; forget the conversion and every push service says 401.

A stricter comparison (byte for byte against the reference `http_ece` library) was run by hand
while building this: same salt plus same ephemeral key gave EXACTLY the same bytes on both sides.
It is left out here to avoid adding a dependency just for a test.
"""

import os
import struct
import tempfile

from _paths import ROOT, SERVER  # noqa: E402,F401

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-push-'))

from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import utils as au  # noqa: E402

import webpush  # noqa: E402

fails = []

MESSAGE_TEXT = 'Naota: doanh thu hôm nay 12 đơn 🎉'
FCM_ENDPOINT = 'https://fcm.googleapis.com/fcm/send/AAA'


def check(name, cond, extra=None):
    note = '' if cond or extra is None else f'  [{extra}]'
    print(('PASS: ' if cond else 'FAIL: ') + name + note)
    if not cond:
        fails.append(name)


def expect_value_error(label, action):
    try:
        action()
        check(label, False)
    except ValueError:
        check(label, True)


# ----------- 1. The VAPID key: created once, kept for good -----------
public_key_b64 = webpush.khoa_cong_khai()
check('khoá công khai ổn định giữa các lần gọi', public_key_b64 == webpush.khoa_cong_khai())
public_key_raw = webpush.b64u_giai(public_key_b64)
check(
    'khoá là điểm P-256 dạng uncompressed 65 byte',
    len(public_key_raw) == 65 and public_key_raw[0] == 0x04,
    len(public_key_raw),
)
check('khoá lưu ra file để sống qua lần khởi động sau', webpush.VAPID_FILE.exists())
# A new key turns every existing subscription into garbage, so it must live in STATE_DIR and not in
# the source tree.
check('khoá nằm trong STATE_DIR', str(webpush.VAPID_FILE).startswith(os.environ['NAOTA_STATE_DIR']))

# ----------- 2. Standard encryption that decrypts back -----------
# The browser side of the exchange: its own key pair and auth secret.
browser_key = ec.generate_private_key(ec.SECP256R1())
browser_public = browser_key.public_key().public_bytes(
    serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
)
p256dh = webpush.b64u(browser_public)
auth = webpush.b64u(os.urandom(16))
plaintext = MESSAGE_TEXT.encode('utf-8')


def browser_decrypt(payload):
    return webpush.giai_ma(payload, browser_key, auth)


payload = webpush.ma_hoa(plaintext, p256dh, auth)
check(
    'giải mã ngược ra ĐÚNG bản gốc (ECDH+HKDF+AESGCM khớp cả hai chiều)',
    browser_decrypt(payload) == plaintext,
)
check(
    'giữ nguyên tiếng Việt có dấu và emoji',
    browser_decrypt(payload).decode('utf-8') == MESSAGE_TEXT,
)

salt = payload[:16]
record_size = struct.unpack('!L', payload[16:20])[0]
check('khung RFC8188 - salt 16 byte', len(salt) == 16)
check('khung RFC8188 - record size 4096', record_size == 4096)
check('khung RFC8188 - idlen = 65', payload[20] == 65)
check('khung RFC8188 - keyid là điểm uncompressed', payload[21] == 0x04)
check('thân dài hơn phần bọc (có ciphertext thật)', len(payload) > 21 + 65 + 16)

# Reusing an (ephemeral key, salt) pair for two messages leaks the keystream: a security rule.
check(
    'CANARY: hai lần mã hoá cùng nội dung PHẢI khác nhau',
    webpush.ma_hoa(plaintext, p256dh, auth) != webpush.ma_hoa(plaintext, p256dh, auth),
)

# Bad keys must fail IMMEDIATELY, not lie in wait until a real send.
BAD_KEYS = (
    ('p256dh sai độ dài', webpush.b64u(b'\x04' + b'\x00' * 10), auth),
    ('auth secret sai độ dài', p256dh, webpush.b64u(b'\x00' * 8)),
)
for label, bad_p256dh, bad_auth in BAD_KEYS:
    expect_value_error('chặn ' + label, lambda: webpush.ma_hoa(b'x', bad_p256dh, bad_auth))

oversized = webpush.ma_hoa(b'a' * 9000, p256dh, auth)
check(
    'cắt bớt tin quá dài thay vì để dịch vụ đẩy từ chối cả gói',
    len(browser_decrypt(oversized)) == webpush.MAX_PLAINTEXT,
)

# ----------- 3. The VAPID signature verifies with the key sent alongside -----------
token = webpush._jwt_vapid('https://fcm.googleapis.com/fcm/send/xyz')
header_b64, claims_b64, signature_b64 = token.split('.')
signature = webpush.b64u_giai(signature_b64)
check('CANARY: chữ ký là r||s THÔ 64 byte, không phải DER', len(signature) == 64, len(signature))
verifier = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), public_key_raw)
der_signature = au.encode_dss_signature(
    int.from_bytes(signature[:32], 'big'), int.from_bytes(signature[32:], 'big')
)
try:
    verifier.verify(
        der_signature, f'{header_b64}.{claims_b64}'.encode('ascii'), ec.ECDSA(hashes.SHA256())
    )
    check('khoá công khai gửi kèm xác minh được chữ ký', True)
except Exception as error:
    check('khoá công khai gửi kèm xác minh được chữ ký', False, error)

import json  # noqa: E402

claims = json.loads(webpush.b64u_giai(claims_b64))
check(
    'aud là gốc của dịch vụ đẩy, không phải cả URL',
    claims['aud'] == 'https://fcm.googleapis.com',
    claims.get('aud'),
)
check('có hạn dùng và chưa hết hạn', claims['exp'] > 0)
auth_header = webpush.header_vapid('https://updates.push.services.mozilla.com/wpush/v2/abc')[
    'Authorization'
]
check(
    'header Authorization đúng dạng vapid t=..., k=...',
    auth_header.startswith('vapid t=') and ', k=' + public_key_b64 in auth_header,
)

# ----------- 4. Subscription store: merges duplicates, refuses junk, can unsubscribe -----------
desktop_sub = {'endpoint': FCM_ENDPOINT, 'keys': {'p256dh': p256dh, 'auth': auth}}
ok, error = webpush.dang_ky(desktop_sub, 'Chrome trên máy bàn')
check('đăng ký được', ok and not error, error)
webpush.dang_ky(desktop_sub, 'Chrome trên máy bàn')
# Each dashboard reload hands back the same endpoint. Without merging, a few refreshes would make
# one notification pop up five times.
check('CANARY: trùng endpoint thì CẬP NHẬT, không đẻ thêm', webpush.so_sub() == 1, webpush.so_sub())

ok, error = webpush.dang_ky(
    {'endpoint': 'http://khong-phai-https/abc', 'keys': {'p256dh': p256dh, 'auth': auth}}
)
check('chặn endpoint không phải https', ok is False and 'endpoint' in error, error)
ok, error = webpush.dang_ky({'endpoint': 'https://a.b/c', 'keys': {'p256dh': 'rac', 'auth': 'rac'}})
check('chặn khoá rác NGAY lúc đăng ký (không đợi tới lúc gửi)', ok is False, error)

check('huỷ đăng ký', webpush.huy_dang_ky(desktop_sub['endpoint']) and webpush.so_sub() == 0)
check('huỷ cái không có trả False', webpush.huy_dang_ky('https://khong-co/x') is False)


# ----------- 5. A real send: intercept the request, DECRYPT it, prune dead subscriptions -----------
# As close to the real thing as it gets without a network: swap the HTTP layer for a fake, then
# play the browser and open the package. Getting this far means a real push service could read the
# package too; what remains is just transport.
import asyncio  # noqa: E402


class _FakeResponse:
    def __init__(self, status_code):
        self.status_code = status_code
        self.text = ''


class _FakeClient:
    """Stands in for httpx.AsyncClient: records every request, answers with codes the test sets."""

    requests = []
    status_by_url = {}

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, content=None, headers=None, **kwargs):
        _FakeClient.requests.append({'url': url, 'body': content, 'headers': headers or {}})
        return _FakeResponse(_FakeClient.status_by_url.get(url, 201))


import httpx  # noqa: E402

real_client = httpx.AsyncClient
webpush.dang_ky(desktop_sub, 'máy test')
dead_sub = {
    'endpoint': 'https://updates.push.services.mozilla.com/wpush/v2/CHET',
    'keys': {'p256dh': p256dh, 'auth': auth},
}
webpush.dang_ky(dead_sub)
_FakeClient.status_by_url = {dead_sub['endpoint']: 410}  # 410 means the subscription is gone
httpx.AsyncClient = _FakeClient
try:
    sent_count, pruned_count, per_device = asyncio.new_event_loop().run_until_complete(
        webpush.gui_het('Naota', 'Doanh thu hôm nay 12 đơn', '/?mo_thu=abc', tag='naota-abc')
    )
finally:
    httpx.AsyncClient = real_client

check('gửi tới mọi đăng ký còn sống', sent_count == 1, sent_count)
# Seen in practice: "Send test" from a phone showed on the computer while the phone stayed silent,
# yet the API said "sent" because SOME device got it. Results must be split PER device.
check(
    'CANARY: trả kết quả theo TỪNG thiết bị, không chỉ một con số tổng',
    len(per_device) == 2,
    len(per_device),
)
check(
    'mỗi mục nêu tên dịch vụ đẩy để nhận ra máy nào',
    all(entry.get('dich_vu') for entry in per_device),
    per_device,
)
check(
    'máy hỏng bị đánh dấu ok=False kèm lý do',
    any((not entry['ok']) and entry['loi'] for entry in per_device),
    per_device,
)
check(
    'CANARY: 410 thì DỌN đăng ký chết, không giữ lại để hỏng mãi',
    pruned_count == 1 and webpush.so_sub() == 1,
    (pruned_count, webpush.so_sub()),
)

desktop_request = next(r for r in _FakeClient.requests if r['url'] == desktop_sub['endpoint'])
sent_headers = desktop_request['headers']
check(
    'header Content-Encoding: aes128gcm',
    sent_headers.get('Content-Encoding') == 'aes128gcm',
    sent_headers.get('Content-Encoding'),
)
check(
    'có TTL để máy đang tắt bật lại vẫn nhận',
    int(sent_headers.get('TTL') or 0) > 0,
    sent_headers.get('TTL'),
)
check('có Authorization VAPID', str(sent_headers.get('Authorization', '')).startswith('vapid t='))
check(
    'Content-Type là octet-stream', sent_headers.get('Content-Type') == 'application/octet-stream'
)

# Now act as the browser and open the package.
opened = json.loads(browser_decrypt(desktop_request['body']).decode('utf-8'))
check(
    'CANARY: trình duyệt giải mã ra ĐÚNG nội dung đã gửi',
    opened['title'] == 'Naota' and opened['body'] == 'Doanh thu hôm nay 12 đơn',
    opened,
)
# Without a url, a tap on the notification only opens the home page and the user has to dig.
check('gói mang theo đường về đúng mẩu thư', opened['url'] == '/?mo_thu=abc', opened.get('url'))
check('gói mang tag để tin mới ĐÈ tin cũ, không xếp chồng', opened['tag'] == 'naota-abc')


# ----------- 6. The VAPID `sub` claim must be a REACHABLE contact -----------
# Google and Mozilla take nearly any string, but Apple really inspects it and answers 400
# BadJwtToken for a bogus address. The effect matched what users saw: Chrome on a computer got
# notifications fine while an iPhone stayed completely silent with no error anywhere.
contact = webpush.lien_he()
check('CANARY: sub KHÔNG được trỏ localhost', 'localhost' not in contact, contact)
check(
    'sub là mailto: hoặc https: theo RFC 8292',
    contact.startswith('mailto:') or contact.startswith('https://'),
    contact,
)
apple_claims_b64 = webpush._jwt_vapid('https://web.push.apple.com/x').split('.')[1]
apple_claims = json.loads(webpush.b64u_giai(apple_claims_b64))
check('JWT gửi đi mang đúng địa chỉ đó', apple_claims['sub'] == contact, apple_claims.get('sub'))
os.environ['NAOTA_PUSH_CONTACT'] = 'mailto:toi@congty.vn'
check('đổi được bằng NAOTA_PUSH_CONTACT', webpush.lien_he() == 'mailto:toi@congty.vn')
os.environ['NAOTA_PUSH_CONTACT'] = 'khong-phai-url'
check(
    'giá trị rác thì rơi về mặc định hợp lệ, không gửi rác cho Apple',
    webpush.lien_he().startswith('mailto:'),
    webpush.lien_he(),
)
os.environ.pop('NAOTA_PUSH_CONTACT', None)

SERVICE_NAMES = (
    ('nhận ra dịch vụ đẩy của Apple', 'Apple', 'https://web.push.apple.com/x'),
    ('nhận ra dịch vụ đẩy của Google', 'Google', 'https://fcm.googleapis.com/x'),
)
for label, vendor, endpoint in SERVICE_NAMES:
    check(label, vendor in webpush.ten_dich_vu(endpoint))

if fails:
    print(f'\nFAIL - test_webpush: {len(fails)} lỗi: {", ".join(fails)}')
    raise SystemExit(1)
print('\nOK - test_webpush: tất cả pass')
