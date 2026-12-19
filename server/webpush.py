"""Browser push notifications (Web Push), encrypted here with no extra dependency.

Why not `pywebpush`: it pulls in `http-ece`, which ships as source only and must compile at
install time. NAOTA installs itself on owners' machines and VPSs with one
`pip install -r requirements.txt`, and a package that can fail to build would leave some machines
unable to install NAOTA at all; far too high a price for a side feature. Everything below needs
only `cryptography`, which NAOTA already requires.

Standards followed:
- RFC 8291, message encryption for Web Push, `aes128gcm` flavour.
- RFC 8188, the aes128gcm frame: salt | rs | idlen | keyid | ciphertext.
- RFC 8292, VAPID: the server introduces itself to the push service with an ES256 JWT signed by
  this machine's own key. The key is created ONCE and kept in STATE_DIR: a new key kills every
  existing subscription, so it has to survive NAOTA updates.

Key schedule (checked against the `http_ece` reference library), all HKDF-SHA256:
    shared = ECDH(ephemeral private key, browser p256dh)
    ikm    = HKDF(shared, salt=auth, info="WebPush: info\\0" || ua_pub || as_pub, L=32)
    cek    = HKDF(ikm, salt=salt, info="Content-Encoding: aes128gcm\\0", L=16)
    nonce  = HKDF(ikm, salt=salt, info="Content-Encoding: nonce\\0", L=12)

Hard limits, stated up front:
- Web Push only works in a secure context (https or localhost). A NAOTA reached over plain http
  by LAN IP cannot register a browser, and there is no way around that.
- iOS (16.4 and later) only receives pushes once the site was added to the Home Screen.
"""

from __future__ import annotations

import base64
import json
import os
import struct
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from config import STATE_DIR

# `cryptography` costs about 20 ms to import, so it is imported inside the functions that sign
# or encrypt rather than when main.py imports this module.

VAPID_FILE = STATE_DIR / 'vapid.json'
SUBS_FILE = STATE_DIR / 'push_subs.json'
_LOCK = threading.RLock()

# Push services only promise to accept 4096 bytes AFTER encryption. The wrapping (salt 16, rs 4,
# idlen 1, key 65, GCM tag 16, padding delimiter 1) takes 103 bytes, so leave a wide margin.
MAX_PLAINTEXT = 3000
# A browser on a machine that was switched off still gets the notice when it comes back that day.
PUSH_TTL_SECONDS = 24 * 3600
# RFC 8292 allows at most 24 hours; 12 leaves room for clock skew.
_JWT_LIFETIME = 12 * 3600
_RECORD_SIZE = 4096
_DEFAULT_CONTACT = 'mailto:naota@users.noreply.github.com'
_COMPACT = (',', ':')


def b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')


def b64u_giai(s) -> bytes:
    """Decode base64url or plain base64, with or without padding."""
    standard = str(s or '').strip().translate(str.maketrans('-_', '+/'))
    padding = '=' * (-len(standard) % 4)
    return base64.b64decode(standard + padding)


def _write_json_atomic(path: Path, data: dict, private: bool = False) -> None:
    """Write data atomically through a temp file; optionally readable by the owner only."""
    staging = path.with_suffix('.json.tmp')
    path.parent.mkdir(parents=True, exist_ok=True)
    staging.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
    if private:
        try:
            os.chmod(staging, 0o600)
        except OSError:
            pass
    staging.replace(path)


def _warn_write(path: Path, exc: Exception) -> None:
    print(f'[webpush] ghi {path.name} lỗi: {type(exc).__name__}: {exc}', file=sys.stderr)


# ---- VAPID key pair: made once, then kept in STATE_DIR ----


def _uncompressed_point(public_key) -> bytes:
    from cryptography.hazmat.primitives import serialization

    return public_key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )


def _new_vapid_pair() -> dict:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    pkcs8 = serialization.PrivateFormat.PKCS8
    pem_bytes = key.private_bytes(serialization.Encoding.PEM, pkcs8, serialization.NoEncryption())
    return {
        'private_pem': pem_bytes.decode('ascii'),
        'public': b64u(_uncompressed_point(key.public_key())),
        'created': time.time(),
    }


def khoa_vapid() -> dict:
    """This machine's VAPID key pair, created on first use and never replaced afterwards.

    A new key turns every existing subscription into junk (the push service refuses a different
    `k=`), which is why the file lives in STATE_DIR and not in the source tree.
    """
    with _LOCK:
        try:
            stored = json.loads(VAPID_FILE.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            stored = {}
        if stored.get('private_pem') and stored.get('public'):
            return stored
        fresh = _new_vapid_pair()
        try:
            # The private key must not be readable by every account on the machine.
            _write_json_atomic(VAPID_FILE, fresh, private=True)
        except OSError as exc:
            _warn_write(VAPID_FILE, exc)
        return fresh


def khoa_cong_khai() -> str:
    return khoa_vapid()['public']


def lien_he() -> str:
    """Contact address for the `sub` claim of the VAPID JWT (RFC 8292).

    Never "localhost": the RFC wants a mailto: or https: address the push service can actually
    reach. Google and Mozilla accept almost anything, but Apple checks and answers 400
    BadJwtToken, so the computer (Chrome/FCM) got notices while the iPhone stayed silent. That is
    the bug this default fixes. Set NAOTA_PUSH_CONTACT (mailto:... or https://...) to use a real
    address instead.
    """
    chosen = str(os.getenv('NAOTA_PUSH_CONTACT') or '').strip()
    if chosen.startswith(('mailto:', 'https://')):
        return chosen
    return _DEFAULT_CONTACT


def _b64_json(data: dict) -> str:
    return b64u(json.dumps(data, separators=_COMPACT).encode())


def _jwt_vapid(endpoint: str, contact: str = None) -> str:
    """ES256 JWT that introduces this server to the push service (RFC 8292).

    The signature must be the raw 64-byte r||s. `cryptography` produces DER, hence the
    conversion below; skipping it makes every push service answer 401 without saying why.
    """
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric import utils as asym_utils

    contact = contact or lien_he()
    pem = khoa_vapid()['private_pem'].encode('ascii')
    signer = serialization.load_pem_private_key(pem, password=None)
    target = urlsplit(endpoint)
    claims = {
        'aud': f'{target.scheme}://{target.netloc}',
        'exp': int(time.time()) + _JWT_LIFETIME,
        'sub': contact,
    }
    unsigned = _b64_json({'typ': 'JWT', 'alg': 'ES256'}) + '.' + _b64_json(claims)
    der = signer.sign(unsigned.encode('ascii'), ec.ECDSA(hashes.SHA256()))
    r_value, s_value = asym_utils.decode_dss_signature(der)
    raw_signature = r_value.to_bytes(32, 'big') + s_value.to_bytes(32, 'big')
    return f'{unsigned}.{b64u(raw_signature)}'


def header_vapid(endpoint: str) -> dict:
    token = _jwt_vapid(endpoint)
    return {'Authorization': f'vapid t={token}, k={khoa_cong_khai()}'}


# ---- Payload encryption (RFC 8291 on top of RFC 8188) ----


def _content_keys(shared_secret, auth_secret, ua_public, as_public, salt):
    """Derive (content encryption key, nonce) from the ECDH secret, per RFC 8291."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    def hkdf(length, key_salt, info, material):
        return HKDF(algorithm=hashes.SHA256(), length=length, salt=key_salt, info=info).derive(
            material
        )

    key_info = b'WebPush: info\x00' + ua_public + as_public
    ikm = hkdf(32, auth_secret, key_info, shared_secret)
    cek = hkdf(16, salt, b'Content-Encoding: aes128gcm\x00', ikm)
    nonce = hkdf(12, salt, b'Content-Encoding: nonce\x00', ikm)
    return cek, nonce


def ma_hoa(plaintext: bytes, p256dh: str, auth: str, *, salt: bytes = None, khoa_tam=None) -> bytes:
    """The full encrypted request body for one push subscription.

    `salt` and `khoa_tam` (the ephemeral key) exist only so tests can pin values. In real use
    they are always random, and must be: reusing an (ephemeral key, salt) pair for two messages
    leaks the content key.
    """
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    browser_key = b64u_giai(p256dh)
    auth_secret = b64u_giai(auth)
    if len(browser_key) != 65 or browser_key[0] != 0x04:
        raise ValueError('p256dh không phải điểm P-256 dạng uncompressed 65 byte')
    if len(auth_secret) != 16:
        raise ValueError('auth secret phải đúng 16 byte')
    message = plaintext[:MAX_PLAINTEXT]

    salt = salt or os.urandom(16)
    ephemeral = khoa_tam or ec.generate_private_key(ec.SECP256R1())
    server_key = _uncompressed_point(ephemeral.public_key())
    peer = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), browser_key)
    shared = ephemeral.exchange(ec.ECDH(), peer)
    cek, nonce = _content_keys(shared, auth_secret, browser_key, server_key, salt)

    # 0x02 marks the LAST record (RFC 8188); the whole message is a single record.
    sealed = AESGCM(cek).encrypt(nonce, message + b'\x02', None)
    header = salt + struct.pack('!L', _RECORD_SIZE) + bytes([len(server_key)]) + server_key
    return header + sealed


def giai_ma(body: bytes, khoa_rieng_ua, auth: str) -> bytes:
    """Reverse of ma_hoa, used ONLY by tests to prove the round trip really works.

    Without it a test could only check that bytes came out, and a key derivation bug would
    surface only as a real browser silently showing nothing.
    """
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key_length = body[20]
    salt = body[:16]
    server_key = body[21 : 21 + key_length]
    sealed = body[21 + key_length :]
    browser_key = _uncompressed_point(khoa_rieng_ua.public_key())
    peer = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), server_key)
    shared = khoa_rieng_ua.exchange(ec.ECDH(), peer)
    cek, nonce = _content_keys(shared, b64u_giai(auth), browser_key, server_key, salt)
    return AESGCM(cek).decrypt(nonce, sealed, None).rstrip(b'\x02')


# ---- Subscription store, one entry per browser ----


def _load_subs() -> dict:
    try:
        stored = json.loads(SUBS_FILE.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        stored = None
    if isinstance(stored, dict) and isinstance(stored.get('subs'), list):
        return stored
    return {'version': 1, 'subs': []}


def _save_subs(d: dict) -> None:
    try:
        _write_json_atomic(SUBS_FILE, d)
    except OSError as exc:
        _warn_write(SUBS_FILE, exc)


def _without(entries: list, field: str, value) -> list:
    return [entry for entry in entries if entry.get(field) != value]


def dang_ky(sub: dict, nhan: str = '', phien: str = '') -> tuple:
    """Record ONE browser; returns (ok, error). A known endpoint is UPDATED, not duplicated.

    Repeats are normal: every time the dashboard opens it subscribes again and the browser hands
    back the same endpoint. Without merging, each reload would add a record and a duplicate notice.
    """
    given = sub or {}
    endpoint = str(given.get('endpoint') or '').strip()
    keys = given.get('keys') or {}
    p256dh = str(keys.get('p256dh') or '')
    auth = str(keys.get('auth') or '')
    if not endpoint.startswith('https://'):
        return False, 'endpoint không hợp lệ'
    if not (p256dh and auth):
        return False, 'thiếu khoá p256dh/auth'
    # Encrypt once right away, so broken keys are refused now instead of failing at send time.
    try:
        ma_hoa(b'x', p256dh, auth)
    except Exception as exc:
        return False, f'khoá không dùng được: {exc}'
    entry = {
        'endpoint': endpoint,
        'p256dh': p256dh,
        'auth': auth,
        'nhan': str(nhan or '')[:120],
        'ts': time.time(),
    }
    # The login this device subscribed under (a hash, never the token): logging out drops the
    # device, and while login is required a device whose login ended gets nothing (gui_het).
    if phien:
        entry['phien'] = str(phien)[:32]
    with _LOCK:
        store = _load_subs()
        store['subs'] = _without(store['subs'], 'endpoint', endpoint) + [entry]
        _save_subs(store)
    return True, ''


def _drop_where(field: str, value, save_always: bool = False) -> int:
    """Remove every subscription whose field equals value; return how many went."""
    with _LOCK:
        store = _load_subs()
        before = len(store['subs'])
        store['subs'] = _without(store['subs'], field, value)
        removed = before - len(store['subs'])
        if removed or save_always:
            _save_subs(store)
        return removed


def huy_dang_ky(endpoint: str) -> bool:
    return _drop_where('endpoint', str(endpoint or '')) > 0


def danh_sach_sub() -> list:
    with _LOCK:
        return list(_load_subs().get('subs') or [])


def so_sub() -> int:
    return len(danh_sach_sub())


def _record_result(endpoint: str, ok: bool, error: str) -> None:
    """Store the outcome of the latest send on that subscription itself.

    Before this, send errors only went to stderr, which nobody reads on their own machine. The
    owner pressed Test on the phone, the computer showed it, the phone stayed silent, and the API
    still said ok=true (one device was enough). Keeping the result per device lets the screen
    say plainly "iPhone: 400 BadJwtToken".
    """
    with _LOCK:
        store = _load_subs()
        match = next((entry for entry in store['subs'] if entry.get('endpoint') == endpoint), None)
        if match is None:
            return
        match['lan_cuoi'] = time.time()
        match['ok_lan_cuoi'] = bool(ok)
        match['loi_lan_cuoi'] = str(error or '')[:200]
        _save_subs(store)


_SERVICE_NAMES = (
    (('apple',), 'Apple (iPhone/iPad/Mac)'),
    (('google', 'fcm'), 'Google (Chrome/Android)'),
    (('mozilla',), 'Mozilla (Firefox)'),
    (('microsoft', 'windows'), 'Microsoft (Edge)'),
)


def ten_dich_vu(endpoint: str) -> str:
    """Readable push service name, so the owner can tell which device is which."""
    host = urlsplit(str(endpoint or '')).netloc.lower()
    for hints, label in _SERVICE_NAMES:
        if any(hint in host for hint in hints):
            return label
    return host or '?'


def huy_theo_phien(phien: str) -> int:
    """Drop every device subscribed under this login (logout). Returns how many."""
    if not phien:
        return 0
    return _drop_where('phien', phien, save_always=True)


def _notice_payload(title, body, url, tag, quiet_if_visible, session_id, nid) -> bytes:
    notice = {'title': title, 'body': body, 'url': url, 'tag': tag}
    if nid:
        # push_policy.record_push's id: sw.js reports a tap or a swipe on it, so NAOTA learns
        # which notices are worth a buzz.
        notice['nid'] = str(nid)
    if quiet_if_visible:
        # About something the owner may already be watching (e.g. a long chat turn that just
        # ended): the device where NAOTA is open in front of them shows nothing (dashboard/sw.js).
        notice['quiet_if_visible'] = True
        if session_id:
            # Only a tab showing THIS chat counts as watching (2026-11-17).
            notice['session_id'] = str(session_id)
    return json.dumps(notice, ensure_ascii=False).encode('utf-8')


async def _deliver(client, entry: dict, payload: bytes) -> dict:
    """Send to one subscription; return its report row ({dich_vu, nhan, ok, ma, loi})."""
    endpoint = entry['endpoint']
    row = {'dich_vu': ten_dich_vu(endpoint), 'nhan': entry.get('nhan', '')}
    row.update(ok=False, ma=0, loi='')
    try:
        encrypted = ma_hoa(payload, entry['p256dh'], entry['auth'])
        headers = header_vapid(endpoint)
        headers['Content-Encoding'] = 'aes128gcm'
        headers['TTL'] = str(PUSH_TTL_SECONDS)
        headers['Content-Type'] = 'application/octet-stream'
        headers['Urgency'] = 'normal'
        reply = await client.post(endpoint, content=encrypted, headers=headers)
        status = reply.status_code
        row['ma'] = status
        if status in (404, 410):
            row['loi'] = 'đăng ký đã hết hiệu lực - đã dọn'
        elif 200 <= status < 300:
            row['ok'] = True
        else:
            row['loi'] = (reply.text or '').strip()[:200] or f'HTTP {status}'
            where = urlsplit(endpoint).netloc
            print(f"[webpush] {status} từ {where}: {row['loi']}", file=sys.stderr)
    except Exception as exc:
        row['loi'] = f'{type(exc).__name__}: {exc}'[:200]
        print(f"[webpush] gửi lỗi: {row['loi']}", file=sys.stderr)
    return row


async def gui_het(
    tieu_de: str,
    than: str,
    url: str = '/',
    tag: str = 'naota',
    phien_hop_le=None,
    quiet_if_visible: bool = False,
    session_id: str = '',
    nid: str = '',
) -> tuple:
    """Push ONE notice to EVERY registered browser; returns (delivered, removed, details).

    Sending to all is deliberate: turning notices on or off is per device, so every device that
    turned them on must ring. Pressing Test on the phone and hearing only the computer is wrong.

    A 404 or 410 from the push service means the subscription is DEAD (app removed, site data
    cleared); it is cleaned up on the spot, otherwise the list grows forever and every notice
    wastes a request that cannot succeed. Every OTHER error is kept on the subscription so the
    screen can show it.
    """
    if quiet_if_visible and session_id:
        # The owner is reading this chat right now on some device. A service worker only sees
        # the tabs of its own device, so this cross-device check has to happen on the server.
        import push_presence

        if push_presence.watching(session_id):
            return 0, 0, []
    targets = danh_sach_sub()
    # phien_hop_le is the set of logins still valid, or None when login is not required. A
    # device bound to an ended login (logout elsewhere, expiry) is skipped: it may now be
    # someone else's browser.
    if phien_hop_le is not None:
        targets = [
            entry
            for entry in targets
            if not entry.get('phien') or entry.get('phien') in phien_hop_le
        ]
    if not targets:
        return 0, 0, []
    payload = _notice_payload(tieu_de, than, url, tag, quiet_if_visible, session_id, nid)
    import httpx

    delivered = 0
    dead = []
    details = []
    async with httpx.AsyncClient(timeout=15) as client:
        for entry in targets:
            row = await _deliver(client, entry, payload)
            details.append(row)
            endpoint = entry['endpoint']
            if row['ok']:
                delivered += 1
            if row['ma'] in (404, 410):
                dead.append(endpoint)
            if endpoint not in dead:
                _record_result(endpoint, row['ok'], row['loi'])
    for endpoint in dead:
        huy_dang_ky(endpoint)
    return delivered, len(dead), details
