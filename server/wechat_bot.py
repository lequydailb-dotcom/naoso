"""WeChat channel for a business Official Account, over the official API at api.weixin.qq.com.

Why the Official Account and not another kind of WeChat:

  - Official Account (here): the account customers follow. Anyone on WeChat may write to it, which
    is exactly what a customer chatbot needs.
  - WeChat ClawBot (Tencent iLink Bot API, 2026): a personal WeChat signs in by QR and long-polls
    without a domain, but only the person who scanned may talk to it. Good for a private
    assistant, useless for customers.
  - WeCom customer service: requires a verified WeCom company.
  - Unofficial personal-account protocols (pad, web, hooks): break WeChat's terms and get the
    account banned. Naota never uses them.

Like `zalo_oa_bot`, nothing is pulled: WeChat POSTs every follower message to one URL. The module
has two halves:

  - `WeChatBot`, the transport, with the `TelegramBot` contract (start/stop/status/send_text/
    send_file). Starting it opens no connection; it checks that an access token can be obtained
    and registers itself under its AppID.
  - `handle_webhook(raw, query, token)`, called by the `/wechat/webhook` route of main.py. It
    verifies the signature, decrypts Safe-mode messages and passes each message to the bot of the
    account it was addressed to, so one URL serves all accounts.

An account's credentials (Official Accounts Platform, Settings and Development, Basic
Configuration): AppID (wx plus 16 characters) and AppSecret (32 hex characters) to get the access
token; optionally the EncodingAESKey (43 characters) for Safe mode and the Original ID (gh_...) to
tell plaintext accounts apart. WeChat's own `Token` field is not entered per account: Naota makes
one for the whole machine and shows it on the Add account form (`/channels/webhook-info`), because
WeChat tests the URL before the account exists in Naota.

Platform rules the code follows:
  1. WeChat expects an answer to its POST within 5 seconds and retries three times; no agent turn
     is that quick. The route therefore says "success" right away and the reply is sent later via
     the customer service message API (`/cgi-bin/message/custom/send`).
  2. That API only works for a VERIFIED account (or the sandbox test account). Others get 48001,
     which `_explain_error` turns into words.
  3. Replies are only allowed for about 48 hours after the follower's last message, and only a
     limited number per incoming message (45015, 45047).
  4. A plaintext message is signed over (token, timestamp, nonce) only, not over its body, so a
     replayed query string could carry a forged body. Safe mode signs the ciphertext and encrypts
     the body with AES. An account holding an EncodingAESKey accepts encrypted messages only, and
     every request needs a recent timestamp.
  5. Access tokens last 2 hours and the calling IP must be on the account's whitelist (40164).
     `stable_token` is used so another system on the same account keeps a valid token.
  6. Text messages hold at most 2048 BYTES and no markdown. JSON is sent as raw UTF-8 because
     WeChat would show \\uXXXX escapes as they are.
  7. Followers' nicknames cannot be read since 2021 (removed from user/info), so a customer is
     only an OpenID.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import struct
import sys
import time
from collections import deque
from pathlib import Path
from xml.etree import ElementTree

import httpx

import inbound_media
import localefmt
import stt
from bot_gateway import HangLuot, parse_chat_ids, ten_tool, with_trace
from messenger_bot import md_to_plain

API = os.getenv('NAOTA_WECHAT_API', 'https://api.weixin.qq.com').rstrip('/')

CHANNEL = 'wechat'
MAX_BYTES = 2000  # WeChat's limit is 2048 bytes a text; stay under it
MAX_DEDUPE = 4000
MAX_DOWNLOAD_MB = 20
MAX_IMAGE_MB = 10  # media/upload with type=image
MAX_BODY = 256 * 1024  # real WeChat messages are a few KB
MAX_SKEW = 15 * 60  # requests further from now than this are refused (rule 4)
TOKEN_MARGIN = 5 * 60  # renew the access token this long before it expires
TYPING_EVERY = 10.0
_RENEW_EVERY = 1800  # seconds between access-token checks of a running bot

# AppID -> the WeChatBot serving that account right now.
_REGISTRY: dict[str, WeChatBot] = {}
# Original ID (gh_...) -> AppID, pasted with the credentials or learned from plaintext messages.
_ORIGINAL: dict[str, str] = {}


# ---- Credentials ------------------------------------------------------------------------------
_CREDENTIAL_KEYS = ('app_id', 'app_secret', 'aes_key', 'original_id')
_KEY_SYNONYMS = {
    'appid': 'app_id',
    'secret': 'app_secret',
    'appsecret': 'app_secret',
    'encodingaeskey': 'aes_key',
    'encoding_aes_key': 'aes_key',
    'aeskey': 'aes_key',
    'gh': 'original_id',
    'originalid': 'original_id',
    'id': 'original_id',
}
# How each bare part is recognised, checked in this order. The flag says whether a later match
# replaces an earlier one (True) or only fills an empty slot (False).
_CREDENTIAL_SHAPES = (
    (re.compile(r'gh_[0-9A-Za-z]{6,40}'), 'original_id', True),
    (re.compile(r'wx[0-9A-Za-z]{14,20}'), 'app_id', False),
    (re.compile(r'[0-9a-fA-F]{32}'), 'app_secret', False),
    (re.compile(r'[0-9A-Za-z]{43}'), 'aes_key', True),
)


def split_credentials(raw) -> dict[str, str]:
    """Read "<AppID> <AppSecret> [EncodingAESKey] [gh_...]", in any order, into a dict that has
    every credential key.

    The account store keeps one encrypted secret per account, hence a single string. Bare parts
    are recognised by their shape (wx..., 32 hex, 43 letters and digits, gh_...); `key=value`
    parts by their name.
    """
    parsed = dict.fromkeys(_CREDENTIAL_KEYS, '')
    for part in re.split(r'[\s,;|]+', str(raw or '').strip()):
        if not part:
            continue
        if '=' in part[:20]:
            name, _, value = part.partition('=')
            name = name.strip().lower().replace('-', '_')
            name = _KEY_SYNONYMS.get(name, name)
            if name in _CREDENTIAL_KEYS:
                parsed[name] = value.strip()
            continue
        for shape, field, replaces in _CREDENTIAL_SHAPES:
            if shape.fullmatch(part) and (replaces or not parsed[field]):
                parsed[field] = part
                break
    return parsed


def dump_credentials(cr: dict[str, str]) -> str:
    present = [str(cr.get(key) or '') for key in _CREDENTIAL_KEYS if cr.get(key)]
    return ' '.join(present)


def missing_parts(cr: dict[str, str]) -> list[str]:
    required = (('AppID', 'app_id'), ('AppSecret', 'app_secret'))
    return [label for label, key in required if not cr.get(key)]


def aes_key_bytes(aes_key: str) -> bytes | None:
    """The 32-byte key behind an EncodingAESKey, or None if it does not decode to one."""
    try:
        raw_key = base64.b64decode(f'{aes_key or ""}=')
    except Exception:
        return None
    if len(raw_key) != 32:
        return None
    return raw_key


# ---- Signatures and AES ----------------------------------------------------------------------
def _sorted_sha1(*parts) -> str:
    joined = ''.join(sorted(str(part or '') for part in parts))
    return hashlib.sha1(joined.encode('utf-8')).hexdigest()


def check_signature(
    token: str, signature: str, timestamp: str, nonce: str, encrypt: str = ''
) -> bool:
    """Whether `signature` equals sha1 over the sorted token, timestamp, nonce (and Encrypt).

    Without `encrypt` it checks the URL test and plaintext messages (`signature`); with it, an
    encrypted message's `msg_signature`. Compared in constant time; an empty token never passes.
    """
    secret = str(token or '')
    claimed = str(signature or '').strip().lower()
    if not (secret and claimed and str(timestamp or '') and str(nonce or '')):
        return False
    signed = [secret, timestamp, nonce]
    if encrypt:
        signed.append(encrypt)
    return hmac.compare_digest(_sorted_sha1(*signed), claimed)


def fresh_timestamp(timestamp, now: float | None = None) -> bool:
    try:
        sent_at = int(str(timestamp or '').strip())
    except Exception:
        return False
    current = time.time() if now is None else now
    return abs(current - sent_at) <= MAX_SKEW


def _cipher_for(aes_key: str):
    """AES-256-CBC for an EncodingAESKey (the IV is the key's first 16 bytes)."""
    key = aes_key_bytes(aes_key)
    if key is None:
        raise ValueError('bad EncodingAESKey')
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    return Cipher(algorithms.AES(key), modes.CBC(key[:16]))


def decrypt(aes_key: str, encrypted: str) -> tuple[str, str]:
    """Open one `Encrypt` value into (xml text, app id); ValueError when it cannot be opened.

    Layout after decryption, padded PKCS#7 style to a multiple of 32: 16 random bytes, the message
    length as 4 big-endian bytes, the message, then the AppID.
    """
    cipher = _cipher_for(aes_key)
    try:
        sealed = base64.b64decode(str(encrypted or ''), validate=False)
    except Exception as exc:
        raise ValueError('bad base64') from exc
    if not sealed or len(sealed) % 16:
        raise ValueError('bad ciphertext length')
    opener = cipher.decryptor()
    opened = opener.update(sealed) + opener.finalize()
    padding = opened[-1]
    if not 1 <= padding <= 32 or len(opened) < 20 + padding:
        raise ValueError('bad padding')
    framed = opened[16:-padding]
    (length,) = struct.unpack('>I', framed[:4])
    if length > len(framed) - 4:
        raise ValueError('bad length')
    message, sender_app = framed[4 : 4 + length], framed[4 + length :]
    try:
        return message.decode('utf-8'), sender_app.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise ValueError('bad plaintext') from exc


def encrypt(aes_key: str, app_id: str, text: str, random16: bytes = None) -> str:
    """Build an `Encrypt` value, the inverse of `decrypt`. Naota itself never replies encrypted
    (it answers "success" and then uses the customer service API); the tests need it to produce
    the exact envelope WeChat sends."""
    cipher = _cipher_for(aes_key)
    message = str(text or '').encode('utf-8')
    framed = b''.join(
        (
            random16 or os.urandom(16),
            struct.pack('>I', len(message)),
            message,
            str(app_id or '').encode('utf-8'),
        )
    )
    padding = 32 - len(framed) % 32
    framed += bytes([padding]) * padding
    sealer = cipher.encryptor()
    return base64.b64encode(sealer.update(framed) + sealer.finalize()).decode('ascii')


def parse_xml(raw) -> dict[str, str]:
    """WeChat's flat `<xml><Tag>value</Tag>...</xml>` as {Tag: value}; {} for anything else.

    Anyone can reach the URL, so a document declaring a DTD (entity expansion, external entities)
    is refused before the parser sees it. WeChat itself never sends one.
    """
    if isinstance(raw, bytes):
        try:
            raw = raw.decode('utf-8')
        except UnicodeDecodeError:
            return {}
    document = str(raw or '').strip()
    shouting = document.upper()
    if (
        not document
        or len(document) > MAX_BODY
        or '<!DOCTYPE' in shouting
        or '<!ENTITY' in shouting
    ):
        return {}
    try:
        root = ElementTree.fromstring(document)
    except Exception:
        return {}
    if root.tag != 'xml':
        return {}
    fields = {}
    for child in root:
        if isinstance(child.tag, str):
            fields[str(child.tag)] = (child.text or '').strip()
    return fields


def _menu_tap(msg: dict) -> bool:
    """A tap on a custom-menu button of type "click" (whose key menu/create defined)."""
    if msg.get('MsgType') != 'event':
        return False
    if str(msg.get('Event') or '').upper() != 'CLICK':
        return False
    return bool(str(msg.get('EventKey') or '').strip())


def _json_or_empty(resp) -> dict:
    try:
        return resp.json() or {}
    except Exception:
        return {}


# ---- Access tokens -----------------------------------------------------------------------------
class TokenCache:
    """Access tokens per AppID, kept in memory. `stable_token` hands back the same token until it
    nears expiry, so a restart costs a single call and nothing needs storing."""

    def __init__(self) -> None:
        # app_id -> (token, expires_at, fingerprint of the AppSecret that obtained it)
        self._tokens: dict = {}
        self._lock_by_app: dict = {}

    def _guard(self, key: str) -> asyncio.Lock:
        if key not in self._lock_by_app:
            self._lock_by_app[key] = asyncio.Lock()
        return self._lock_by_app[key]

    @staticmethod
    def _secret_print(cr: dict) -> str:
        return hashlib.sha256(str(cr.get('app_secret') or '').encode()).hexdigest()

    def drop(self, app_id: str) -> None:
        self._tokens.pop(str(app_id or ''), None)

    @staticmethod
    def _still_good(entry, fingerprint: str, rejected: str) -> bool:
        if not entry:
            return False
        token, expires_at, made_with = entry
        return (
            made_with == fingerprint
            and token != rejected
            and expires_at - time.time() > TOKEN_MARGIN
        )

    async def get(self, client, cr: dict, rejected: str = '', fresh: bool = False) -> tuple:
        """(token, error).

        `rejected` is a token WeChat has just refused: it is never handed out again, and if WeChat
        returns that same token, one forced refresh is requested. `fresh` skips the cache (used
        when checking pasted credentials). A token obtained with a different AppSecret is never
        served, so correcting a wrong secret cannot be answered with "it works".
        """
        absent = missing_parts(cr)
        if absent:
            listed = ', '.join(absent)
            return '', localefmt.chu('Còn thiếu: ' + listed, 'Missing: ' + listed)
        app_id = str(cr.get('app_id') or '')
        fingerprint = self._secret_print(cr)
        async with self._guard(app_id):
            cached = self._tokens.get(app_id)
            if not fresh and self._still_good(cached, fingerprint, rejected):
                return cached[0], ''
            outcome = await fetch_token(client, cr)
            if outcome.get('ok') and rejected and outcome['access_token'] == rejected:
                outcome = await fetch_token(client, cr, force=True)
            if not outcome.get('ok'):
                return '', outcome.get('error', '')
            self._tokens[app_id] = (outcome['access_token'], outcome['expires_at'], fingerprint)
            return outcome['access_token'], ''


async def fetch_token(client, cr: dict, force: bool = False) -> dict:
    """Ask `stable_token` once: {"ok", "access_token", "expires_at"} or {"ok": False, "code",
    "error"}."""
    request = {
        'grant_type': 'client_credential',
        'appid': str(cr.get('app_id') or ''),
        'secret': str(cr.get('app_secret') or ''),
        'force_refresh': bool(force),
    }
    try:
        resp = await client.post(f'{API}/cgi-bin/stable_token', json=request)
        answer = _json_or_empty(resp)
    except Exception as exc:
        unreachable = localefmt.chu(
            f'Không nối được WeChat: {exc}', f'Could not reach WeChat: {exc}'
        )
        return {'ok': False, 'net_error': True, 'error': unreachable}
    issued = answer.get('access_token')
    if not issued:
        code = answer.get('errcode') or resp.status_code
        reason = answer.get('errmsg') or f'HTTP {resp.status_code}'
        return {'ok': False, 'code': code, 'error': _explain_error(code, reason)}
    try:
        lifetime = float(answer.get('expires_in') or 7200)
    except Exception:
        lifetime = 7200.0
    return {'ok': True, 'access_token': str(issued), 'expires_at': time.time() + lifetime}


TOKENS = TokenCache()

# errcodes meaning the access token itself is bad: get one new token and repeat the call.
_STALE_TOKEN_CODES = (40001, 40014, 41001, 42001)


# ---- Incoming webhook --------------------------------------------------------------------------
def registered() -> dict[str, WeChatBot]:
    return dict(_REGISTRY)


def _plain_owner(original_id: str):
    """(bot, "") for the running account a plaintext message to `original_id` belongs to, else
    (None, reason).

    Plaintext messages only name the Original ID, and no API maps that to an AppID. The mapping is
    either pasted with the credentials or learned: the first message is bound to the single running
    account that does not know its Original ID yet.
    """
    known = _ORIGINAL.get(original_id)
    if known and known in _REGISTRY:
        return _REGISTRY[known], ''
    unbound = [bot for bot in _REGISTRY.values() if not bot.original_id]
    if not unbound:
        return None, 'no account'
    if len(unbound) == 1:
        unbound[0]._remember_original(original_id)
        return unbound[0], ''
    confusion = localefmt.chu(
        'Có nhiều tài khoản WeChat nên Naota không biết tin này của tài khoản nào. Thêm ID gốc '
        '(gh_...) vào cuối thông tin đăng nhập của từng tài khoản, hoặc bật Chế độ an toàn kèm '
        'EncodingAESKey.',
        'Several WeChat accounts run here, so Naota cannot tell which one this message is for. Add '
        "the Original ID (gh_...) at the end of each account's credentials, or turn on Safe mode "
        'with an EncodingAESKey.',
    )
    for bot in unbound:
        bot.last_error = confusion
    return None, 'ambiguous'


def _open_sealed(sealed: str):
    """(bot, message) for the running account whose EncodingAESKey opens `sealed` and whose AppID
    is inside it, or (None, {})."""
    for bot in list(_REGISTRY.values()):
        if not bot.aes_key:
            continue
        try:
            xml_text, sender_app = decrypt(bot.aes_key, sealed)
        except ValueError:
            continue
        if sender_app != bot.app_id:
            continue
        message = parse_xml(xml_text)
        if message.get('ToUserName'):
            bot._remember_original(message['ToUserName'])
        return bot, message
    return None, {}


def _report_unopened(addressee: str) -> None:
    """A Safe-mode message nobody running could open: flag it on every account it may be for."""
    no_key = localefmt.chu(
        'WeChat đang gửi tin đã mã hoá (Chế độ an toàn) nhưng tài khoản này chưa có '
        'EncodingAESKey trong Naota. Sửa kênh, dán thêm EncodingAESKey.',
        'WeChat is sending encrypted messages (Safe mode) but this account has no '
        'EncodingAESKey in Naota. Edit the channel and add the EncodingAESKey.',
    )
    for bot in list(_REGISTRY.values()):
        if bot.original_id in ('', addressee):
            bot.last_error = _key_mismatch() if bot.aes_key else no_key
    print(
        f'[wechat] encrypted message for {addressee} but no running account has the '
        'EncodingAESKey that opens it',
        file=sys.stderr,
    )


async def handle_webhook(raw: bytes, query: dict, token: str) -> tuple[int, str]:
    """Handle one POST from WeChat: (HTTP status, body), the message going to its account's bot.

    Nothing is believed before the signature checks out. Every valid request is answered
    "success", even with no bot running for the account: anything else makes WeChat tell the
    follower the service is down, and retry three times.
    """
    params = {key: str(value or '') for key, value in (query or {}).items()}
    stamp, nonce = params.get('timestamp', ''), params.get('nonce', '')
    if not fresh_timestamp(stamp):
        return 401, 'stale'
    envelope = parse_xml(raw)
    if not envelope:
        return 400, 'bad xml'
    sealed = envelope.get('Encrypt', '')
    bot, msg = None, {}
    if sealed:
        if not check_signature(token, params.get('msg_signature', ''), stamp, nonce, sealed):
            return 401, 'bad signature'
        bot, msg = _open_sealed(sealed)
        if bot is None and not envelope.get('MsgType'):
            _report_unopened(envelope.get('ToUserName', ''))
            return 200, 'success'
    if bot is None:
        # Plaintext mode, or Compatible mode (both forms sent) for an account without a key.
        if not check_signature(token, params.get('signature', ''), stamp, nonce):
            return 401, 'bad signature'
        msg = envelope
        bot, reason = _plain_owner(msg.get('ToUserName', ''))
        if bot is None:
            print(
                f'[wechat] message for {msg.get("ToUserName")} dropped: {reason}', file=sys.stderr
            )
            return 200, 'success'
        if bot.aes_key:
            # Rule 4: an account that has a key takes encrypted messages only.
            bot.last_error = (
                _key_mismatch()
                if sealed
                else localefmt.chu(
                    'WeChat đang gửi tin chưa mã hoá, trong khi tài khoản này có EncodingAESKey. Vào '
                    'cấu hình máy chủ của WeChat chọn Chế độ an toàn (Safe mode), hoặc bỏ '
                    'EncodingAESKey khỏi thông tin đăng nhập.',
                    'WeChat is sending unencrypted messages while this account has an '
                    "EncodingAESKey. In WeChat's server configuration choose Safe mode, or remove "
                    'the EncodingAESKey from the credentials.',
                )
            )
            return 200, 'success'
    if msg and msg.get('FromUserName'):
        asyncio.create_task(bot._safe_message(msg))
    return 200, 'success'


def _key_mismatch() -> str:
    return localefmt.chu(
        'EncodingAESKey trong Naota không mở được tin WeChat gửi tới. Chép lại đúng EncodingAESKey '
        'ở cấu hình máy chủ của WeChat rồi sửa kênh.',
        'The EncodingAESKey in Naota does not open the messages WeChat sends. Copy the '
        "EncodingAESKey from WeChat's server configuration again and edit the channel.",
    )


def _break_point(text: str, limit: int) -> int:
    """Where to cut `text` before `limit`: the last line break, else the last space, as long as
    it is in the second half; otherwise right at `limit`."""
    floor = limit // 2
    for separator in ('\n', ' '):
        spot = text.rfind(separator, 0, limit)
        if spot >= floor:
            return spot
    return limit


def chunks_by_bytes(text: str, size: int = MAX_BYTES) -> list[str]:
    """Cut `text` into pieces of at most `size` UTF-8 bytes (WeChat counts bytes; a Vietnamese or
    Chinese letter takes 2 or 3), preferring line breaks and spaces and never splitting a
    character."""
    rest = str(text or '')
    pieces = []
    while len(rest.encode('utf-8')) > size:
        fits = len(rest.encode('utf-8')[:size].decode('utf-8', errors='ignore'))
        cut = _break_point(rest, fits)
        pieces.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    if rest.strip() or not pieces:
        pieces.append(rest)
    return pieces


def _errcode(answer: dict) -> int:
    try:
        return int(answer.get('errcode') or 0)
    except Exception:
        return -1


_IMAGE_EXT_BY_MIME = {
    'image/jpeg': '.jpg',
    'image/png': '.png',
    'image/gif': '.gif',
    'image/webp': '.webp',
}
_SENDABLE_IMAGE_MIMES = ('image/jpeg', 'image/png', 'image/gif')
_MEDIA_ERROR_MIMES = ('application/json', 'text/plain')


# ---- Transport ---------------------------------------------------------------------------------
class WeChatBot(HangLuot):
    def __init__(
        self,
        token,
        chat_id,
        answer_fn,
        command_fn=None,
        callback_fn=None,
        download_dir=None,
        commands=None,
        precheck_fn=None,
        event_fn=None,
        giau_trang_thai=False,
        stt_fn=None,
        account_id='',
        **_ignored,
    ):
        if isinstance(token, dict):
            creds = {**dict.fromkeys(_CREDENTIAL_KEYS, ''), **token}
        else:
            creds = split_credentials(token)
        self._cr = creds
        self.app_id = str(creds.get('app_id') or '')
        self.aes_key = str(creds.get('aes_key') or '')
        self.original_id = str(creds.get('original_id') or '')
        self.account_id = str(account_id or '')
        # WeChat shows no names, so the AppID stands for the bot everywhere.
        self.bot_id = self.app_id
        self.bot_username = self.app_id

        self.chat_ids = parse_chat_ids(chat_id)
        self.answer_fn = answer_fn
        self.command_fn = command_fn
        self.callback_fn = None  # the customer service API has no buttons to call back
        self.precheck_fn = precheck_fn
        self.event_fn = event_fn
        self.stt_fn = stt_fn
        self.download_dir = download_dir
        self.commands = list(commands or [])
        self.giau_trang_thai = bool(giau_trang_thai)

        self.status = 'off'
        self.last_error = ''
        self.loi_danh_tinh = ''
        self.doc_moi_tin_nhom = False
        self.last_inbound = 0.0

        self._task = None
        self._stop = False
        self._current = {}
        self._cho = {}
        self._client = None
        self._handled_ids = set()
        self._handled_order = deque()

    # ---- HTTP ------------------------------------------------------------------------------------
    async def _request(
        self, client, method, path, *, json_body=None, params=None, files=None, retry=True
    ):
        """One authorised API call. When WeChat calls the token invalid, a new one is fetched and
        the call made once more. Returns WeChat's JSON plus "ok", or {"ok": False, "code",
        "error"}."""
        access, err = await TOKENS.get(client, self._cr)
        if not access:
            return {'ok': False, 'error': err}
        options = {'params': {**(params or {}), 'access_token': access}}
        if json_body is not None:
            # Rule 6: send real UTF-8, never \uXXXX escapes.
            options['content'] = json.dumps(json_body, ensure_ascii=False).encode('utf-8')
            options['headers'] = {'Content-Type': 'application/json; charset=utf-8'}
        if files is not None:
            options['files'] = files
        try:
            resp = await client.request(method, f'{API}{path}', **options)
            answer = _json_or_empty(resp)
        except Exception as exc:
            return {'ok': False, 'error': f'{type(exc).__name__}: {exc}', 'net_error': True}
        code = _errcode(answer)
        if retry and code in _STALE_TOKEN_CODES:
            renewed, err = await TOKENS.get(client, self._cr, rejected=access)
            if not renewed:
                return {'ok': False, 'code': code, 'error': err}
            return await self._request(
                client, method, path, json_body=json_body, params=params, files=files, retry=False
            )
        if code or resp.status_code >= 300:
            failing = code or resp.status_code
            reason = answer.get('errmsg') or f'HTTP {resp.status_code}'
            return {'ok': False, 'code': failing, 'error': _explain_error(failing, reason)}
        answer['ok'] = True
        return answer

    async def _post_text(self, client, to, text):
        message = {'touser': str(to), 'msgtype': 'text', 'text': {'content': text}}
        return await self._request(
            client, 'POST', '/cgi-bin/message/custom/send', json_body=message
        )

    async def _send(self, client, chat, text, reply_markup=None):
        if self.giau_trang_thai and not str(text or '').strip():
            return
        plain = md_to_plain(text or localefmt.chu('(không có nội dung)', '(no content)'))
        for piece in chunks_by_bytes(plain):
            answer = await self._post_text(client, chat, piece)
            if answer.get('ok'):
                continue
            self.last_error = answer.get('error', '')
            print(f'[wechat send] {answer.get("error")}', file=sys.stderr)
            break

    async def send_text(self, chat, text):
        plain = md_to_plain(str(text or '').strip())
        if not plain:
            return False, 'empty message'
        async with httpx.AsyncClient(timeout=30.0) as client:
            for piece in chunks_by_bytes(plain):
                answer = await self._post_text(client, chat, piece)
                if not answer.get('ok'):
                    return False, answer.get('error', '')
        return True, ''

    async def send_file(self, path, caption='', chat=None):
        """Send an image (the customer service API has no document message): (ok, error)."""
        chat = chat or (self.chat_ids[0] if self.chat_ids else '')
        if not chat:
            return False, 'no recipient'
        image_path = Path(str(path))
        import mimetypes

        mime = mimetypes.guess_type(image_path.name)[0] or 'application/octet-stream'
        if mime not in _SENDABLE_IMAGE_MIMES:
            return False, localefmt.chu(
                'WeChat chỉ gửi được ảnh JPG, PNG, GIF qua kênh này, không gửi được tài liệu',
                'WeChat can only send JPG, PNG and GIF images on this channel, not documents',
            )

        def read_if_present():
            return image_path.read_bytes() if image_path.is_file() else None

        try:
            content = await asyncio.to_thread(read_if_present)  # keep disk reads off the loop
        except Exception as exc:
            return False, f'{type(exc).__name__}: {exc}'
        if content is None:
            return False, f'file not found: {path}'
        if len(content) > MAX_IMAGE_MB * 1024 * 1024:
            return False, localefmt.chu(
                f'ảnh lớn hơn {MAX_IMAGE_MB}MB, WeChat không nhận',
                f'image larger than {MAX_IMAGE_MB}MB, WeChat refuses it',
            )
        async with httpx.AsyncClient(timeout=120.0) as http:
            uploaded = await self._request(
                http,
                'POST',
                '/cgi-bin/media/upload',
                params={'type': 'image'},
                files={'media': (image_path.name, content, mime)},
            )
            if not uploaded.get('ok'):
                return False, uploaded.get('error', '')
            picture = {
                'touser': str(chat),
                'msgtype': 'image',
                'image': {'media_id': str(uploaded.get('media_id') or '')},
            }
            sent = await self._request(
                http, 'POST', '/cgi-bin/message/custom/send', json_body=picture
            )
            if not sent.get('ok'):
                return False, sent.get('error', '')
        if not str(caption or '').strip():
            return True, ''
        ok, err = await self.send_text(chat, caption)
        return (True, '') if ok else (False, err)

    async def _typing(self, client, chat):
        indicator = {'touser': str(chat), 'command': 'Typing'}
        await self._request(client, 'POST', '/cgi-bin/message/custom/typing', json_body=indicator)

    async def _typing_loop(self, client, chat):
        while True:
            try:
                await self._typing(client, chat)
            except Exception:  # noqa: BLE001 - the indicator is a nicety; a turn never fails on it
                pass
            await asyncio.sleep(TYPING_EVERY)

    # ---- Incoming messages -------------------------------------------------------------------
    def _remember_original(self, original_id: str) -> None:
        """Record this account's Original ID (gh_...) in memory and in its stored credentials."""
        gh_id = str(original_id or '').strip()
        if not (gh_id and self.app_id):
            return
        _ORIGINAL[gh_id] = self.app_id
        if self.original_id == gh_id:
            return
        self.original_id = gh_id
        self._cr['original_id'] = gh_id
        if not self.account_id:
            return
        try:
            import channel_accounts

            channel_accounts.update_account(self.account_id, {'token': dump_credentials(self._cr)})
        except Exception as exc:
            print(
                f'[wechat] could not save the Original ID of {self.app_id}: '
                f'{type(exc).__name__}: {exc}',
                file=sys.stderr,
            )

    def _duplicate(self, mid) -> bool:
        key = str(mid or '')
        if not key:
            return False
        if key in self._handled_ids:
            return True
        self._handled_ids.add(key)
        self._handled_order.append(key)
        while len(self._handled_order) > MAX_DEDUPE:
            self._handled_ids.discard(self._handled_order.popleft())
        return False

    async def _fetch_media(self, client, media_id) -> tuple:
        """(bytes, content type) of a follower's temporary media (WeChat keeps it 3 days)."""
        access, err = await TOKENS.get(client, self._cr)
        if not access:
            raise RuntimeError(err)
        resp = await client.get(
            f'{API}/cgi-bin/media/get',
            params={'access_token': access, 'media_id': str(media_id)},
            timeout=httpx.Timeout(180.0),
            follow_redirects=True,
        )
        resp.raise_for_status()
        mime = str(resp.headers.get('content-type') or '').split(';')[0].strip()
        if mime in _MEDIA_ERROR_MIMES:
            # WeChat answers a JSON error instead of the media.
            answer = _json_or_empty(resp)
            reason = answer.get('errmsg') or 'media not available'
            raise RuntimeError(_explain_error(answer.get('errcode'), reason))
        if len(resp.content) > MAX_DOWNLOAD_MB * 1024 * 1024:
            raise RuntimeError(f'larger than {MAX_DOWNLOAD_MB}MB')
        return resp.content, mime

    def _store(self, chat, data: bytes, ext: str) -> Path:
        configured = self.download_dir(chat) if callable(self.download_dir) else self.download_dir
        folder = Path(configured) if configured else Path('wechat-inbox')
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f'wechat_{int(time.time() * 1000)}{ext}'
        clash = 0
        while target.exists():
            clash += 1
            target = folder / f'wechat_{int(time.time() * 1000)}_{clash}{ext}'
        target.write_bytes(data)
        return target

    async def _image_text(self, client, msg, chat) -> str:
        try:
            data, mime = await self._fetch_media(client, msg.get('MediaId'))
        except Exception as exc:
            inbound_media.log_failure('wechat', 'image', exc)
            return inbound_media.failed_note('image', 'WeChat')
        ext = _IMAGE_EXT_BY_MIME.get(mime, '.jpg')
        saved = await asyncio.to_thread(self._store, chat, data, ext)
        return localefmt.chu(
            f'[Người dùng gửi ảnh qua WeChat, đã tải về: {saved}]',
            f'[The user sent an image on WeChat, downloaded to: {saved}]',
        )

    async def _voice_text(self, client, msg) -> str:
        # WeChat fills Recognition itself when the account has voice recognition switched on.
        recognised = msg.get('Recognition', '').strip()
        if recognised:
            return stt.khoi_thoai(recognised, 'WeChat')
        if not self.stt_fn:
            return stt.loi_thanh_dong('thieu_key')
        try:
            data, _mime = await self._fetch_media(client, msg.get('MediaId'))
            audio_format = re.sub(r'[^a-z0-9]', '', msg.get('Format', '').lower()) or 'amr'
            heard = await self.stt_fn(data, f'wechat_{int(time.time())}.{audio_format}')
        except Exception as exc:
            heard = {
                'ok': False,
                'noi_voi_naota': stt.loi_thanh_dong('loi', f'{type(exc).__name__}: {exc}'),
            }
        heard = heard or {}
        if not heard.get('ok'):
            return heard.get('noi_voi_naota') or stt.loi_thanh_dong('loi')
        return stt.khoi_thoai(heard.get('text'), 'WeChat')

    async def _turn_text(self, client, msg, chat) -> str:
        """The text a message starts a turn with; "" for what starts none (follow, link menu,
        scan and other events, unknown types)."""
        kind = msg.get('MsgType', '')
        if kind == 'text':
            return msg.get('Content', '').strip()
        if kind == 'image':
            return await self._image_text(client, msg, chat)
        if kind == 'voice':
            return await self._voice_text(client, msg)
        if kind in ('video', 'shortvideo'):
            return localefmt.chu(
                '[Người dùng gửi một video qua WeChat]', '[The user sent a video on WeChat]'
            )
        if kind == 'location':
            label = msg.get('Label') or ''
            spot = f'[location: {msg.get("Location_X")}, {msg.get("Location_Y")} {label}]'
            return spot.replace(' ]', ']')
        if kind == 'link':
            parts = (msg.get('Title', ''), msg.get('Description', ''), msg.get('Url', ''))
            return '\n'.join(part for part in parts if part)
        if _menu_tap(msg):
            button = str(msg.get('EventKey') or '').strip()
            return f'[The user tapped the WeChat menu button: {button}]'
        return ''

    async def _safe_message(self, msg):
        try:
            await self._receive(msg)
        except Exception as exc:
            print(f'[wechat message] {type(exc).__name__}: {exc}', file=sys.stderr)

    async def _receive(self, msg):
        chat = str(msg.get('FromUserName') or '')
        # After a slow answer WeChat sends the same message up to three times: same MsgId, or for
        # types without one, same sender and second.
        mid = msg.get('MsgId') or (
            f'{chat}:{msg.get("CreateTime")}:{msg.get("MsgType")}:'
            f'{msg.get("Event", "")}:{msg.get("EventKey", "")}'
        )
        if self._stop or not chat or self._duplicate(mid):
            return
        # A "click" menu button is the customer asking something, like typing it.
        if msg.get('MsgType') == 'event' and not _menu_tap(msg):
            return
        self.last_inbound = time.time()
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=60.0)
        client = self._client
        if self.chat_ids and chat not in self.chat_ids:
            refusal = localefmt.chu(
                'Bạn không có quyền dùng bot Naota này.',
                'You are not allowed to use this Naota bot.',
            )
            await self._send(client, chat, refusal)
            return
        text = await self._turn_text(client, msg, chat)
        if not text:
            return
        meta = {
            'platform': CHANNEL,
            'chat_id': chat,
            'chat_type': 'private',
            'chat_title': '',
            'user_name': '',
            'username': '',
            'user_id': chat,
            'message_id': str(msg.get('MsgId') or ''),
            'bot_username': self.bot_username,
            'mentioned': False,
            'reply_to_bot': False,
        }
        await self._dispatch(client, chat, text, meta)

    # ---- One turn --------------------------------------------------------------------------------
    async def _handle_turn(self, client, chat, text, meta=None):
        tools = []
        started = time.monotonic()
        indicator = asyncio.create_task(self._typing_loop(client, chat))

        async def progress(line):
            tool = ten_tool(line)
            if tool and tool not in tools:
                tools.append(tool)

        try:
            try:
                reply = await self.answer_fn(text, meta, progress)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                reply = self._failure_reply(exc)
            files, silent = [], False
            if isinstance(reply, dict):
                files = reply.get('files') or []
                silent = bool(reply.get('im_lang'))
                reply = reply.get('text') or ''
            if silent and not files and not str(reply or '').strip():
                return
            if not self.giau_trang_thai:
                reply = with_trace(reply, tools, time.monotonic() - started)
            indicator.cancel()  # the typing dots stop before the answer goes out
            if not files or str(reply or '').strip():
                await self._send(client, chat, reply)
            for item in files:
                await self._send_attachment(client, chat, item)
        finally:
            indicator.cancel()

    def _failure_reply(self, exc):
        print(f'[wechat turn failed] {type(exc).__name__}: {exc}', file=sys.stderr)
        if self.giau_trang_thai:
            # Human mode: a customer hears nothing about a technical failure (owner, 2026-10-15).
            from telegram_bot import _im_khi_hong

            return _im_khi_hong()
        return f'⚠ {type(exc).__name__}: {exc}'

    async def _send_attachment(self, client, chat, item):
        if isinstance(item, dict):
            file_path, file_caption = item.get('path'), item.get('caption', '')
        else:
            file_path, file_caption = item, ''
        ok, err = await self.send_file(file_path, file_caption, chat=chat)
        if not ok and not self.giau_trang_thai:
            await self._send(client, chat, f'⚠ {Path(str(file_path)).name}: {err}')

    # ---- Lifecycle -------------------------------------------------------------------------------
    def _config_problem(self) -> str:
        """Why these credentials cannot work at all, or "" when they might."""
        absent = missing_parts(self._cr)
        if absent:
            return localefmt.chu('Còn thiếu: ', 'Missing: ') + ', '.join(absent)
        if self.aes_key and aes_key_bytes(self.aes_key) is None:
            return localefmt.chu(
                'EncodingAESKey không hợp lệ (phải đúng 43 ký tự).',
                'The EncodingAESKey is not valid (it must be exactly 43 characters).',
            )
        return ''

    async def _current_token(self) -> tuple:
        async with httpx.AsyncClient(timeout=20.0) as http:
            return await TOKENS.get(http, self._cr)

    async def _supervise(self):
        """The webhook pushes, so there is no connection to keep. Getting a token proves the AppID,
        the AppSecret and the IP whitelist; after that the bot stays registered and renews the
        token now and then, so trouble shows on the bot card before a customer writes."""
        problem = self._config_problem()
        if problem:
            self.status = 'error'
            self.last_error = problem
            return
        access, err = await self._current_token()
        if not access:
            self.status = 'error'
            self.last_error = err
            self.loi_danh_tinh = err
            return
        self.loi_danh_tinh = ''
        previous = _REGISTRY.get(self.app_id)
        if previous is not None and previous is not self:
            print(
                f'[wechat] account {self.app_id} was served by another bot; the newest one takes over',
                file=sys.stderr,
            )
        _REGISTRY[self.app_id] = self
        if self.original_id:
            _ORIGINAL[self.original_id] = self.app_id
        self.status = 'polling'
        self.last_error = ''
        try:
            while not self._stop:
                await asyncio.sleep(_RENEW_EVERY)
                if not self._stop:
                    await self._renew_token()
        finally:
            self._unregister()

    async def _renew_token(self):
        access, err = await self._current_token()
        if access:
            return
        self.last_error = err
        print(f'[wechat] access token of {self.app_id}: {err}', file=sys.stderr)

    def _unregister(self):
        if _REGISTRY.get(self.app_id) is self:
            _REGISTRY.pop(self.app_id, None)

    def start(self):
        self._stop = False
        self.status = 'starting'
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._supervise())

    def stop(self):
        self._stop = True
        self.status = 'stopped'
        self._unregister()
        for turn in [t for t in self._current.values() if t and not t.done()]:
            turn.cancel()
        self._current.clear()
        self._cho.clear()
        watcher, self._task = self._task, None
        if watcher:
            watcher.cancel()
        http, self._client = self._client, None
        if http:
            try:
                asyncio.get_event_loop().create_task(http.aclose())
            except Exception:
                pass


async def check_credentials(raw: str) -> dict[str, object]:
    """Add account form: get one access token, which proves the AppID, the AppSecret and that this
    machine's IP is whitelisted. {"ok", "username" (AppID), "bot_name", "account_type"} or
    {"ok": False, "error"}."""
    creds = split_credentials(raw)
    absent = missing_parts(creds)
    if absent:
        listed = ', '.join(absent)
        return {'ok': False, 'error': localefmt.chu('Còn thiếu: ' + listed, 'Missing: ' + listed)}
    if creds['aes_key'] and aes_key_bytes(creds['aes_key']) is None:
        invalid = localefmt.chu(
            'EncodingAESKey không hợp lệ (phải đúng 43 ký tự).',
            'The EncodingAESKey is not valid (it must be exactly 43 characters).',
        )
        return {'ok': False, 'error': invalid}
    async with httpx.AsyncClient(timeout=20.0) as http:
        access, err = await TOKENS.get(http, creds, fresh=True)
    if not access:
        return {'ok': False, 'error': err}
    return {
        'ok': True,
        'username': creds['app_id'],
        'bot_name': creds['original_id'] or creds['app_id'],
        'account_type': 'safe' if creds['aes_key'] else 'plaintext',
    }


# errcode -> (Vietnamese, English) for the errors an owner can do something about. Other codes
# keep WeChat's own message.
_OWNER_HINTS = {
    40164: (
        'địa chỉ IP của máy chạy Naota chưa nằm trong danh sách IP được phép (IP whitelist) của '
        'tài khoản. Vào Cài đặt và Phát triển, Cấu hình cơ bản, thêm IP nêu trong lỗi',
        "the IP address of the machine running Naota is not on the account's IP whitelist. In "
        'Settings and Development, Basic Configuration, add the IP named in the error',
    ),
    40001: (
        'AppSecret sai, hoặc access token không còn hợp lệ',
        'the AppSecret is wrong, or the access token is no longer valid',
    ),
    40125: ('AppSecret sai', 'the AppSecret is wrong'),
    40013: ('AppID sai', 'the AppID is wrong'),
    40243: (
        'AppSecret đang bị đóng băng. Mở lại ở Cấu hình cơ bản của tài khoản',
        "the AppSecret is frozen. Unfreeze it in the account's Basic Configuration",
    ),
    48001: (
        'tài khoản chưa được cấp quyền gửi tin chăm sóc khách hàng qua API. WeChat chỉ cấp cho '
        'tài khoản đã xác minh (và tài khoản thử nghiệm)',
        'the account may not send customer service messages through the API. WeChat grants that '
        'to verified accounts only (and to the sandbox test account)',
    ),
    45015: (
        'khách đã quá 48 giờ không nhắn nên WeChat không cho trả lời nữa. Khách nhắn lại là mở '
        'lại khung trả lời',
        'the follower has not written for more than 48 hours, so WeChat no longer allows a reply. '
        'The window reopens when they write again',
    ),
    45047: (
        'đã gửi hết số tin WeChat cho phép sau một tin của khách. Chờ khách nhắn tiếp',
        'the number of replies WeChat allows after one message of the follower is used up. Wait '
        'for their next message',
    ),
    43004: (
        'người này chưa theo dõi tài khoản (hoặc đã bỏ theo dõi)',
        'this person does not follow the account (or unfollowed it)',
    ),
    40003: (
        'OpenID sai, thường là người nhận không thuộc tài khoản này',
        'invalid OpenID, usually a recipient that does not belong to this account',
    ),
    45002: ('tin dài quá giới hạn của WeChat', 'the message is longer than WeChat allows'),
    45009: (
        'đã hết hạn mức gọi API trong ngày của WeChat',
        "the account's daily API quota is used up",
    ),
    45011: ('gọi API quá dày, thử lại sau', 'API calls are too frequent, try again later'),
    50002: ('tài khoản đang bị WeChat hạn chế', 'the account is restricted by WeChat'),
    -1: ('máy chủ WeChat đang bận, thử lại sau', "WeChat's servers are busy, try again later"),
}


def _explain_error(code, fallback='') -> str:
    try:
        number = int(code)
    except Exception:
        number = None
    hint = _OWNER_HINTS.get(number)
    if not hint:
        return f'{fallback or "error"}' + (f' ({code})' if code else '')
    # For 40164 WeChat's own text matters: it names the IP to whitelist.
    tail = f': {fallback}' if number == 40164 and fallback else ''
    vietnamese, english = hint
    return localefmt.chu(f'{vietnamese} ({number}){tail}', f'{english} ({number}){tail}')
