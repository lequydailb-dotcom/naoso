"""Zalo Official Account channel for NAOTA, built on Zalo's OA Open API v3.

Zalo pushes; NAOTA never polls. Every event a customer sends to an OA arrives as a POST on one
shared webhook (`/zalo-oa/webhook` in main.py), so this module has two jobs:

* `handle_webhook(payload)` runs after main.py has checked the signature and hands the event to
  whichever bot registered itself for the OA in that event. One address, any number of OAs.
* `ZaloOABot` is the transport, with the same surface as the other channel bots (start, stop,
  status, send_text, send_file). Starting it opens nothing; it proves a token works, asks Zalo
  which OA it belongs to and registers under that OA id.

An OA account needs four values from developers.zalo.me: the App ID and App secret key (to refresh
tokens), the OA secret key (only for checking webhook signatures) and a refresh token (from the
OAuth v4 grant in `zalo_oa_oauth`, or pasted by hand from API Explorer).

Things about Zalo that drive the design:

* Tokens rotate. An access token lasts about 25 hours, a refresh token about 3 months, and a
  refresh token can be spent only once: each refresh hands back a fresh pair and kills the old
  refresh token. The new pair is therefore saved to the channel-account store immediately, and
  `TokenKeeper` holds one lock per account so two refreshes never race. Losing the newest refresh
  token means the owner must grant the app again.
* Signature: header `X-ZEvent-Signature: mac=<hex>`, hex being sha256 of app id + raw body +
  the body's `timestamp` field + OA secret key. Some community code sends an HMAC-SHA256 of the
  body keyed by the OA secret instead; both need the secret, so both are accepted.
* Replies are consultation messages (`/v3.0/oa/message/cs`), allowed only for a while after the
  customer last wrote. Outside that window the send fails and `_explain_error` says why in words.
* Zalo shows no markdown and takes at most 2000 characters per text, so replies are plain text,
  split when long. Only private chats with the OA are handled, not OA group chats.
* Messages the OA itself sends (`oa_send_*`, e.g. staff answering in the OA app) come back on the
  same webhook. A person's message is filed in the inbox with its files (`chat_files`); the echo of
  the bot's own send is recognised and dropped (`chat_files.is_own_echo`).
* Zalo asks to verify the webhook domain with a `zalo_verifier<code>.html` file; main.py serves it
  for the codes the owner saved."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import importlib
import json
import mimetypes
import os
import re
import sys
import time
from collections import OrderedDict
from pathlib import Path

import httpx

import bot_split
import chat_files
import image_vision
import localefmt
import stt
from bot_gateway import HangLuot, parse_chat_ids, ten_tool, with_trace
from messenger_bot import _chunks, md_to_plain

OAUTH_URL = os.getenv('NAOTA_ZALO_OA_OAUTH', 'https://oauth.zaloapp.com/v4/oa/access_token')
OPENAPI = os.getenv('NAOTA_ZALO_OA_OPENAPI', 'https://openapi.zalo.me')

CHANNEL = 'zalo_oa'
# Zalo's own cap is 2000 characters; bot_split keeps a little below it.
MAX_MSG = bot_split.CHANNELS[CHANNEL].max_len
_SEEN_IDS_CAP = 4000
# After a failed name lookup the same customer is asked about again only after this many seconds.
NAME_RETRY_S = 600
_NAME_CACHE_CAP = 2000
# How many nameless inbox customers get named when the bot starts; later ones are named on contact.
BACKFILL_MAX = 300
_DOWNLOAD_CAP_MB = 20
MAX_IMAGE_MB = 1  # the image upload endpoint refuses anything larger
MAX_FILE_MB = 5  # the file upload endpoint: pdf, doc, docx only
REFRESH_MARGIN = 30 * 60  # renew the access token this many seconds before it expires
_PARKED_TTL_S = 30 * 60

# Zalo's file servers once returned an empty 200 to a plain script request (four customer photos
# ended up as 0-byte files). The second attempt dresses up as the Zalo web app.
BROWSER_HEADERS = {
    'User-Agent': (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
        'Chrome/126.0 Safari/537.36'
    ),
    'Accept': 'image/avif,image/webp,image/*,*/*;q=0.8',
    'Referer': 'https://chat.zalo.me/',
}
# A photo sent a moment ago may not be on Zalo's file server yet, which then answers 200 with no
# body. When a full pass over every address came back empty, `_download` pauses for each of these
# delays (seconds) and makes another pass. Short on purpose: the customer is waiting for a reply.
EMPTY_RETRY_WAITS = (1.0, 2.0)
_sleep = asyncio.sleep  # replaced by a no-op in tests

_LINK_KEYS = ('url', 'href', 'link', 'share_url', 'link_url', 'src')
_THUMB_KEYS = ('thumbnail', 'thumb', 'thumb_url', 'thumbnail_url')
_EXT_BY_MIME = {
    'image/jpeg': '.jpg',
    'image/jpg': '.jpg',
    'image/pjpeg': '.jpg',
    'image/png': '.png',
    'image/gif': '.gif',
    'image/webp': '.webp',
    'application/pdf': '.pdf',
}
_NAME_EXT = re.compile(r'\.([A-Za-z0-9]{2,5})(?:\?|$)')
_HTTP_PREFIXES = ('http://', 'https://')
_INVALID_TOKEN_CODES = (-216, -124)

# Which bot serves which OA: oa_id -> ZaloOABot.
_REGISTRY: dict[str, ZaloOABot] = {}


class EmptyDownload(RuntimeError):
    """Every attempt to fetch a Zalo file got an empty body, so there is nothing to keep."""


def file_extension(data: bytes, mime: str = '', name_or_url: str = '', image: bool = False) -> str:
    """Pick the suffix a downloaded Zalo file is stored with.

    Only files with an image suffix count as photos for the vision path
    (`vision_input.is_image_path`), and Zalo's CDN has served real JPEGs as
    `application/octet-stream` from addresses without a suffix. So the decision goes: magic bytes
    first, then the content type, then a suffix in the name or address, and finally `.jpg` when
    Zalo said it was an image. Unknown files get no suffix rather than a misleading one."""
    leading = bytes(data[:16] if data else b'')
    sniffed_mime = image_vision.sniff_image_type(leading)
    if sniffed_mime:
        return _EXT_BY_MIME[sniffed_mime]
    if leading.startswith(b'%PDF'):
        return '.pdf'
    bare_mime = str(mime or '').split(';')[0].strip().lower()
    if bare_mime in _EXT_BY_MIME:
        return _EXT_BY_MIME[bare_mime]
    suffix_match = _NAME_EXT.search(str(name_or_url or ''))
    if suffix_match:
        return '.' + suffix_match.group(1).lower()
    return '.jpg' if image else ''


def _is_web_address(value) -> bool:
    return isinstance(value, str) and value.strip().lower().startswith(_HTTP_PREFIXES)


def payload_links(pl) -> list[str]:
    """All http(s) addresses found anywhere in an attachment payload, without repeats.

    Addresses under the usual link keys come first, then any other address (nested ones
    included), and thumbnails last. Zalo does not always use `url` for a shared link, and a card
    whose address was missed used to leave only the caption in the inbox."""
    buckets = {'link': [], 'other': [], 'thumb': []}
    pending = [(pl, '')]
    # Depth-first, left to right, like the payload reads.
    while pending:
        node, key = pending.pop()
        if isinstance(node, dict):
            children = [(child, str(k).lower()) for k, child in node.items()]
            pending.extend(reversed(children))
        elif isinstance(node, list):
            pending.extend((child, key) for child in reversed(node))
        elif _is_web_address(node):
            if key in _THUMB_KEYS:
                bucket = 'thumb'
            elif key in _LINK_KEYS:
                bucket = 'link'
            else:
                bucket = 'other'
            buckets[bucket].append(node.strip())
    ordered = buckets['link'] + buckets['other'] + buckets['thumb']
    return list(dict.fromkeys(ordered))


def link_text(pl) -> str:
    """Describe a shared link card for the bot and the inbox: address(es), then title and text."""
    card = pl if isinstance(pl, dict) else {}
    without_thumbs = {k: v for k, v in card.items() if str(k).lower() not in _THUMB_KEYS}
    addresses = payload_links(without_thumbs)
    labels = []
    for field in ('title', 'description', 'desc'):
        label = str(card.get(field) or '').strip()
        if label and label not in labels and label not in addresses:
            labels.append(label)
    if not addresses and not labels:
        return ''
    return '[link: ' + ' | '.join(addresses[:3] + labels) + ']'


# ---- Customer details ---------------------------------------------------------------------------


def conversation_name(rows, uid) -> str:
    """Find a person's display name in a `/v2.0/oa/conversation` page.

    A message they sent carries it as `from_display_name`; one the OA sent them as
    `to_display_name`."""
    wanted = str(uid or '')
    dict_rows = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    names = (
        str(row.get(side + '_display_name') or '').strip()
        for row in dict_rows
        for side in ('from', 'to')
        if str(row.get(side + '_id') or '') == wanted
    )
    return next((name for name in names if name), '')


def avatar_of(detail) -> str:
    """The https picture link of a `/v3.0/oa/user/detail` answer (240px, then 120px, then
    `avatar`), or "" when it has none."""
    info = detail if isinstance(detail, dict) else {}
    sizes = info.get('avatars') if isinstance(info.get('avatars'), dict) else {}
    choices = (sizes.get('240'), sizes.get('120'), info.get('avatar'))
    return next((c for c in choices if isinstance(c, str) and c.startswith('https://')), '')


# ---- Credentials --------------------------------------------------------------------------------

_FIELDS = (
    'app_id',
    'app_secret',
    'oa_secret',
    'refresh_token',
    'access_token',
    'expires_at',
    'oa_id',
)
_KEY_ALIASES = {
    'secret_key': 'app_secret',
    'app_secret_key': 'app_secret',
    'oa_secret_key': 'oa_secret',
    'refresh': 'refresh_token',
}
_PASTABLE_KEYS = ('app_id', 'app_secret', 'oa_secret', 'refresh_token')


def _as_float(value, default: float) -> float:
    """`float(value)`, with `default` standing in for an empty or unreadable value."""
    try:
        return float(value or default)
    except (TypeError, ValueError):
        return float(default)


def _response_json(response) -> dict:
    """Body of an HTTP answer as JSON; an empty or non-JSON body reads as {}."""
    try:
        return response.json() or {}
    except Exception:
        return {}


def _error_number(value) -> int:
    """Zalo's numeric error field: 0 when absent, -1 when it is not a number."""
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return -1


def _blank_credentials() -> dict:
    blank = dict.fromkeys(_FIELDS, '')
    blank['expires_at'] = 0.0
    return blank


def _credentials_from_json(text: str) -> dict:
    result = _blank_credentials()
    try:
        stored = json.loads(text)
    except Exception:
        stored = {}
    present = {field: stored[field] for field in _FIELDS if stored.get(field) is not None}
    for field, value in present.items():
        result[field] = value if field == 'expires_at' else str(value).strip()
    result['expires_at'] = _as_float(result['expires_at'], 0)
    return result


def _credentials_from_paste(text: str) -> dict:
    result = _blank_credentials()
    short_keys = []
    for token in re.split(r'[\s,;|]+', text):
        if not token:
            continue
        if '=' in token[:20]:
            # Named part: "oa_secret=..." and friends settle the order explicitly.
            name, _, value = token.partition('=')
            name = name.strip().lower().replace('-', '_')
            name = _KEY_ALIASES.get(name, name)
            if name in _PASTABLE_KEYS:
                result[name] = value.strip()
            continue
        if not result['app_id'] and re.fullmatch(r'\d{6,25}', token):
            result['app_id'] = token
        elif len(token) >= 60:
            result['refresh_token'] = token
        elif re.fullmatch(r'[A-Za-z0-9_\-]{8,59}', token):
            short_keys.append(token)
    # The two short secrets are taken in the order pasted: App secret, then OA secret.
    for field in ('app_secret', 'oa_secret'):
        if short_keys and not result[field]:
            result[field] = short_keys.pop(0)
    return result


def split_credentials(raw) -> dict:
    """Turn the stored secret of one OA into a dict holding every `_FIELDS` key.

    Values are strings except `expires_at` (a float). The secret comes in two shapes: JSON, which
    NAOTA writes after each refresh, or what the owner pasted, "<App ID> <App secret key>
    <OA secret key> <Refresh token>". The pasted parts are recognised by shape (the App ID is all
    digits, the refresh token is the long one) and the two short keys by their order, app secret
    first. A `key=value` part is read by its name, which lets the owner fix the order."""
    text = str(raw or '').strip()
    if text.startswith('{'):
        return _credentials_from_json(text)
    return _credentials_from_paste(text)


def dump_credentials(credentials: dict) -> str:
    """The JSON form NAOTA stores after a refresh (`split_credentials` reads it back)."""
    kept = {field: credentials.get(field, '') for field in _FIELDS}
    return json.dumps(kept, ensure_ascii=False)


_REQUIRED_LABELS = (
    ('app_id', 'App ID'),
    ('app_secret', 'App secret key'),
    ('oa_secret', 'OA secret key'),
    ('refresh_token', 'Refresh token'),
)


def missing_parts(credentials: dict) -> list:
    """Names, as the developer console shows them, of the required values that are still empty."""
    return [label for field, label in _REQUIRED_LABELS if not credentials.get(field)]


def _missing_message(gaps: list) -> str:
    listed = ', '.join(gaps)
    return localefmt.chu('Còn thiếu: ' + listed, 'Missing: ' + listed)


def _token_digest(secret_token: str) -> str:
    return hashlib.sha256(str(secret_token or '').encode()).hexdigest()


# Checking a pasted refresh token means refreshing it (only then does Zalo say which OA it is), and
# that spends the pasted token. The account is saved right after, still holding the pasted string,
# so the rotated pair is parked here under the fingerprint of the pasted token until
# `TokenKeeper.load` meets that account and swaps the pair in. Memory only: a restart inside this
# window means pasting a new refresh token, which the error message tells the owner.
# Maps fingerprint -> (credentials, time parked).
_PARKED_PAIRS: dict = {}


def _park_rotated_pair(spent_refresh: str, rotated: dict) -> None:
    moment = time.time()
    for digest in list(_PARKED_PAIRS):
        if moment - _PARKED_PAIRS[digest][1] > _PARKED_TTL_S:
            del _PARKED_PAIRS[digest]
    _PARKED_PAIRS[_token_digest(spent_refresh)] = (dict(rotated), moment)


def _claim_parked_pair(pasted_refresh: str):
    """The rotated pair parked for this pasted refresh token (a copy), or None when there is
    none or it is too old (an expired one is dropped on the way)."""
    digest = _token_digest(pasted_refresh)
    if digest not in _PARKED_PAIRS:
        return None
    pair, parked_at = _PARKED_PAIRS[digest]
    if time.time() - parked_at <= _PARKED_TTL_S:
        return dict(pair)
    _PARKED_PAIRS.pop(digest, None)
    return None


async def refresh_tokens(client, credentials: dict) -> dict:
    """Spend one refresh token with Zalo's OAuth v4 endpoint.

    Success: {"ok": True, "access_token", "refresh_token", "expires_at"}. Failure: {"ok": False,
    "error", ...}. The refresh token is gone even if the reply never arrives, so callers must not
    simply try again."""
    form = {
        'refresh_token': str(credentials.get('refresh_token') or ''),
        'app_id': str(credentials.get('app_id') or ''),
        'grant_type': 'refresh_token',
    }
    app_secret = str(credentials.get('app_secret') or '')
    try:
        response = await client.post(OAUTH_URL, headers={'secret_key': app_secret}, data=form)
        answer = _response_json(response)
    except Exception as exc:
        return {
            'ok': False,
            'net_error': True,
            'error': localefmt.chu(f'Không nối được Zalo: {exc}', f'Could not reach Zalo: {exc}'),
        }
    if answer.get('access_token') and answer.get('refresh_token'):
        # Zalo states the lifetime in seconds; about 25 hours when it does not say.
        lifetime = _as_float(answer.get('expires_in'), 90000)
        return {
            'ok': True,
            'access_token': str(answer['access_token']),
            'refresh_token': str(answer['refresh_token']),
            'expires_at': time.time() + lifetime,
        }
    reason = str(
        answer.get('error_description') or answer.get('message') or answer.get('error_reason') or ''
    )
    vi = (
        f'Zalo không làm mới được token ({reason}). Refresh token sai, đã dùng một lần rồi hoặc '
        'đã hết hạn (khoảng 3 tháng), hoặc App ID và App secret key không khớp. Tạo refresh token '
        'mới cho OA rồi dán lại.'
    )
    en = (
        f'Zalo could not refresh the token ({reason}). The refresh token is wrong, was already '
        'used once or has expired (about 3 months), or the App ID and App secret key do not match. '
        'Create a new refresh token for the OA and paste it again.'
    )
    return {
        'ok': False,
        'code': answer.get('error') or answer.get('error_name') or response.status_code,
        'error': localefmt.chu(vi, en),
    }


def _with_new_pair(credentials: dict, refreshed: dict) -> dict:
    updated = dict(credentials)
    updated.update({f: refreshed[f] for f in ('access_token', 'refresh_token', 'expires_at')})
    return updated


def _accounts_store():
    """`channel_accounts`, imported when first needed."""
    return importlib.import_module('channel_accounts')


def _save_secret(account_id: str, credentials: dict) -> bool:
    """Write the credentials back to the channel-account store; True when that worked."""
    saved, problem = False, ''
    if account_id:
        try:
            saved, problem = _accounts_store().update_account(
                account_id, {'token': dump_credentials(credentials)}
            )
        except Exception as exc:
            problem = f'{type(exc).__name__}: {exc}'
        if not saved:
            print(
                f'[zalo_oa] could not save the new token of {account_id}: {problem}',
                file=sys.stderr,
            )
    return bool(saved)


def _read_secret(account_id: str) -> str:
    """The raw secret the store holds for this account; "" when unknown or unreadable."""
    secret = ''
    if account_id:
        with contextlib.suppress(Exception):
            secret = _accounts_store().get_token(account_id)
    return secret


class TokenKeeper:
    """Sole owner of OA token refreshes: one lock per account, and every rotated pair goes into
    the channel-account store before anything uses it (refresh tokens work only once)."""

    def __init__(self) -> None:
        self._lock_by_account: dict[str, asyncio.Lock] = {}

    def _account_lock(self, account_key: str) -> asyncio.Lock:
        return self._lock_by_account.setdefault(account_key, asyncio.Lock())

    def load(self, account_id: str, fallback=None) -> dict:
        """Current credentials of an account: what the store holds, upgraded by a pair parked by
        `check_credentials` when there is one."""
        current = split_credentials(_read_secret(account_id) or fallback or '')
        refresh = current.get('refresh_token')
        newer = _claim_parked_pair(refresh) if refresh else None
        if not newer:
            return current
        # The parked pair is newer, but the app keys typed into the form win over its copies.
        for field in ('app_id', 'app_secret', 'oa_secret'):
            newer[field] = current.get(field) or newer.get(field, '')
        if _save_secret(account_id, newer):
            _PARKED_PAIRS.pop(_token_digest(refresh), None)
        return newer

    async def replace(self, account_id: str, cr: dict, patch=None) -> tuple:
        """Save a pair from a fresh OAuth v4 grant while holding the account's lock, so a refresh
        of the old pair in flight cannot overwrite it afterwards. Returns (ok, error)."""
        changes = {**(patch or {}), 'token': dump_credentials(cr)}
        async with self._account_lock(account_id or '_'):
            return _accounts_store().update_account(account_id, changes)

    async def access_token(self, account_id: str, fallback=None, client=None, force: bool = False):
        """Return (token, credentials, error), refreshing when the token is absent or near expiry.

        An unsaved account (no id) cannot keep a rotated pair, so it is never refreshed: a token
        that is still valid is used, otherwise the call fails with the reason."""
        async with self._account_lock(account_id or '_'):
            creds = self.load(account_id, fallback)
            current = creds.get('access_token')
            seconds_left = float(creds.get('expires_at') or 0) - time.time()
            if current and not force and seconds_left > REFRESH_MARGIN:
                return current, creds, ''
            gaps = missing_parts(creds)
            if gaps:
                return '', creds, _missing_message(gaps)
            if not account_id:
                if current and seconds_left > 0:
                    return current, creds, ''
                unsaved = localefmt.chu(
                    'tài khoản Zalo OA này chưa được lưu nên chưa làm mới token được',
                    'this Zalo OA account is not saved yet, so its token cannot be refreshed',
                )
                return '', creds, unsaved
            outcome = await self._refresh_with(client, creds)
            if not outcome.get('ok'):
                return '', creds, outcome.get('error', '')
            creds = _with_new_pair(creds, outcome)
            _save_secret(account_id, creds)
            return creds['access_token'], creds, ''

    @staticmethod
    async def _refresh_with(client, creds: dict) -> dict:
        if client is not None:
            return await refresh_tokens(client, creds)
        async with httpx.AsyncClient(timeout=20.0) as own_client:
            return await refresh_tokens(own_client, creds)


KEEPER = TokenKeeper()


# ---- Webhook ------------------------------------------------------------------------------------


def _signature_matches(secret: str, app_id: str, body_text: str, stamp: str, raw: bytes, got: str):
    documented = hashlib.sha256((app_id + body_text + stamp + secret).encode('utf-8')).hexdigest()
    if hmac.compare_digest(documented, got):
        return True
    keyed = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(keyed, got)


def verify_signature(body: bytes, signature_header: str, account_secrets) -> bool:
    """Check `X-ZEvent-Signature` against the OA secret key of the accounts whose App ID matches
    the body. `app_secrets` is a list of (app_id, oa_secret).

    The webhook address is public, so this check is all that keeps forged customer messages out.
    Comparisons are constant-time and an empty secret never matches."""
    signature = str(signature_header or '').strip()
    if signature[:4].lower() == 'mac=':
        signature = signature[4:].strip()
    signature = signature.lower()
    if not (signature and body):
        return False
    try:
        body_text = body.decode('utf-8')
        event = json.loads(body_text)
    except Exception:
        return False
    if not isinstance(event, dict):
        return False
    body_app = str(event.get('app_id') or '')
    stamp = str(event.get('timestamp') or '')
    for account_app, oa_secret in account_secrets or []:
        oa_secret = str(oa_secret or '')
        other_app = bool(account_app and body_app and str(account_app) != body_app)
        if not oa_secret or other_app:
            continue
        if _signature_matches(oa_secret, body_app, body_text, stamp, body, signature):
            return True
    return False


def registered() -> dict[str, ZaloOABot]:
    """A snapshot of which bot serves which OA id."""
    return dict(_REGISTRY)


def _is_staff_event(event: dict) -> bool:
    return str(event.get('event_name') or '').startswith('oa_send_')


def _oa_of(event: dict) -> str:
    if _is_staff_event(event):
        # Sent BY the OA: the OA is the sender and the customer the recipient.
        return str(event.get('oa_id') or (event.get('sender') or {}).get('id') or '')
    return str((event.get('recipient') or {}).get('id') or event.get('oa_id') or '')


async def handle_webhook(incoming: dict) -> int:
    """Pass one verified event to the bot of its OA and return how many were handed over (0 or 1).

    Customer messages and form submissions go to `_safe_event`; the OA's own outgoing messages
    (`oa_send_*`) go to `_safe_staff`. Anything else (follows and so on) is ignored."""
    event = incoming or {}
    kind = str(event.get('event_name') or '')
    from_staff = _is_staff_event(event)
    if not from_staff and not (kind.startswith('user_send_') or kind == 'user_submit_info'):
        return 0
    oa_id = _oa_of(event)
    serving = _REGISTRY.get(oa_id)
    if not serving:
        print(f'[zalo_oa] event for OA {oa_id} but no bot runs for it', file=sys.stderr)
    else:
        handler = serving._safe_staff if from_staff else serving._safe_event
        asyncio.create_task(handler(event))
    return int(bool(serving))


# ---- Transport ----------------------------------------------------------------------------------


async def _logged(label: str, work) -> None:
    """Await `work`; a failure is printed under `label` and goes no further."""
    try:
        await work
    except Exception as exc:
        print(f'[zalo_oa {label}] {type(exc).__name__}: {exc}', file=sys.stderr)


_SENDABLE_IMAGE_TYPES = ('image/jpeg', 'image/png', 'image/gif')
_SENDABLE_DOC_SUFFIXES = ('.pdf', '.doc', '.docx')
_DOWNLOADABLE_TYPES = ('image', 'gif', 'video', 'file', 'audio', 'voice')


class ZaloOABot(HangLuot):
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
        self._raw = token if isinstance(token, str) else dump_credentials(token or {})
        self.oa_id = str(split_credentials(self._raw).get('oa_id') or '')
        self.account_id = str(account_id or '')
        self.chat_ids = parse_chat_ids(chat_id)
        self.commands = list(commands or [])
        self.giau_trang_thai = bool(giau_trang_thai)
        # The callbacks the gateway hands in. Zalo OA has no buttons, so nothing is called back.
        self.answer_fn, self.command_fn, self.callback_fn = answer_fn, command_fn, None
        self.precheck_fn, self.event_fn, self.stt_fn = precheck_fn, event_fn, stt_fn
        self.download_dir = download_dir
        # State the shared turn queue (HangLuot) works on.
        self._task, self._current, self._cho, self._stop = None, {}, {}, False
        # What the bot card shows.
        self.status, self.last_error, self.loi_danh_tinh = 'off', '', ''
        self.bot_id, self.bot_username = self.oa_id, ''
        self.doc_moi_tin_nhom, self.last_inbound = False, 0.0
        # Message ids already handled (oldest first), for Zalo's retries.
        self._handled_ids = OrderedDict()
        # Customer details learned from Zalo, by user id: the name, the earliest time a failed
        # lookup may run again, and the picture link from user/detail (customer_avatar.py).
        self._names: dict[str, str] = {}
        self._name_retry: dict[str, float] = {}
        self._avatars: dict[str, str] = {}
        self._client: httpx.AsyncClient | None = None

    def _shared_client(self):
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=60.0)
        return self._client

    # ---- HTTP ----------------------------------------------------------------------------------

    async def _token(self, client=None, renew=False):
        """(access token, error) for this bot's account; also learns the OA id it belongs to."""
        token, creds, error = await KEEPER.access_token(
            self.account_id, self._raw, client=client, force=renew
        )
        self.oa_id = creds.get('oa_id') or self.oa_id
        return token, error

    async def _call(
        self, client, method, path, *, json_body=None, params=None, files=None, retry=True
    ):
        """Make one OpenAPI request with a current access token. When Zalo rejects the token
        (-216, -124) it is refreshed and the request made once more."""
        token, error = await self._token(client)
        if not token:
            return {'ok': False, 'error': error}
        try:
            response = await client.request(
                method,
                OPENAPI + path,
                headers={'access_token': token},
                json=json_body,
                params=params,
                files=files,
            )
            answer = _response_json(response)
        except Exception as exc:
            return {'ok': False, 'error': f'{type(exc).__name__}: {exc}', 'net_error': True}
        # Zalo reports failures inside a 200 answer as a non-zero "error" number.
        zalo_code = _error_number(answer.get('error'))
        if retry and zalo_code in _INVALID_TOKEN_CODES:
            token, error = await self._token(client, renew=True)

            if not token:
                return {'ok': False, 'code': zalo_code, 'error': error}
            return await self._call(
                client, method, path, json_body=json_body, params=params, files=files, retry=False
            )
        if zalo_code or response.status_code >= 300:
            shown_code = zalo_code or response.status_code
            fallback = answer.get('message') or f'HTTP {response.status_code}'
            return {'ok': False, 'code': shown_code, 'error': _explain_error(shown_code, fallback)}
        answer['ok'] = True
        return answer

    async def _post_message(self, client, to, message: dict) -> dict:
        reply = await self._call(
            client,
            'POST',
            '/v3.0/oa/message/cs',
            json_body={'recipient': {'user_id': str(to)}, 'message': message},
        )
        data = (reply.get('data') or {}) if reply.get('ok') else {}
        chat_files.remember_id(CHANNEL, str(data.get('message_id') or ''))
        return reply

    async def _send_one(self, client, user_id, text):
        chat_files.remember_sent(CHANNEL, str(user_id), text)
        return await self._post_message(client, user_id, {'text': text})

    async def _send(self, client, chat_id, text, reply_markup=None):
        blank = not str(text or '').strip()
        if blank and self.giau_trang_thai:
            return
        body = text or localefmt.chu('(không có nội dung)', '(no content)')
        # On a customer bot the Agent may have split the answer (bot_split): each part becomes its
        # own OA message with a short pause in between; `_send_one` remembers each as an echo.
        parts = (
            bot_split.outgoing(body, bot_split.splits(CHANNEL, chat_id))
            if self.giau_trang_thai
            else [body]
        )
        first = True
        for part in parts:
            if not first:
                await asyncio.sleep(bot_split.PART_PAUSE_S)
            first = False
            for piece in _chunks(md_to_plain(part), MAX_MSG):
                outcome = await self._send_one(client, chat_id, piece)
                if not outcome.get('ok'):
                    self.last_error = outcome.get('error', '')
                    print(f"[zalo_oa send] {outcome.get('error')}", file=sys.stderr)
                    return

    async def send_text(self, chat, text):
        plain = md_to_plain(str(text or '').strip())
        if not plain:
            return False, 'empty message'
        async with httpx.AsyncClient(timeout=30.0) as client:
            for piece in _chunks(plain, MAX_MSG):
                outcome = await self._send_one(client, chat, piece)
                if not outcome.get('ok'):
                    return False, outcome.get('error', '')
        return True, ''

    @staticmethod
    def _media_attachment(as_image: bool, uploaded: dict) -> dict:
        """The message attachment that points at a file uploaded to Zalo a moment ago."""
        if not as_image:
            return {'type': 'file', 'payload': {'token': str(uploaded.get('token') or '')}}
        element = {'media_type': 'image', 'attachment_id': str(uploaded.get('attachment_id') or '')}
        return {'type': 'template', 'payload': {'template_type': 'media', 'elements': [element]}}

    async def send_file(self, path, caption='', chat=None):
        """Send a picture (media template) or a PDF/Word file (file attachment). (ok, error)."""
        recipient = chat or (self.chat_ids[0] if self.chat_ids else '')
        if not recipient:
            return False, 'no recipient'
        file_path = Path(str(path))
        try:
            if not file_path.is_file():
                return False, f'file not found: {path}'
            content = file_path.read_bytes()
        except Exception as exc:
            return False, f'{type(exc).__name__}: {exc}'
        mime = mimetypes.guess_type(file_path.name)[0] or 'application/octet-stream'
        as_image = mime in _SENDABLE_IMAGE_TYPES
        if not as_image and file_path.suffix.lower() not in _SENDABLE_DOC_SUFFIXES:
            return False, localefmt.chu(
                'Zalo OA chỉ gửi được ảnh JPG/PNG/GIF và file PDF, DOC, DOCX',
                'Zalo OA can only send JPG/PNG/GIF images and PDF, DOC, DOCX files',
            )
        limit_mb = MAX_IMAGE_MB if as_image else MAX_FILE_MB
        if len(content) > limit_mb * 1024 * 1024:
            return False, localefmt.chu(
                f'file lớn hơn {limit_mb}MB, Zalo OA không nhận',
                f'file larger than {limit_mb}MB, Zalo OA refuses it',
            )
        upload_path = '/v2.0/oa/upload/' + ('image' if as_image else 'file')
        trailing_caption = str(caption or '').strip()
        async with httpx.AsyncClient(timeout=120.0) as client:
            uploaded = await self._call(
                client, 'POST', upload_path, files={'file': (file_path.name, content, mime)}
            )
            if not uploaded.get('ok'):
                return False, uploaded.get('error', '')
            message = {'attachment': self._media_attachment(as_image, uploaded.get('data') or {})}
            # A picture carries its caption in the same message; a document gets it afterwards.
            if as_image and trailing_caption:
                message['text'] = md_to_plain(str(caption))[:MAX_MSG]
                trailing_caption = ''
            chat_files.remember_sent(CHANNEL, str(recipient), kind='image' if as_image else 'file')
            delivered = await self._post_message(client, recipient, message)
            if not delivered.get('ok'):
                return False, delivered.get('error', '')
        if not trailing_caption:
            return True, ''
        return await self.send_text(recipient, caption)

    # ---- Customer names ------------------------------------------------------------------------

    def _trim_customer_caches(self) -> None:
        for table in (self._names, self._name_retry, self._avatars):
            if len(table) > _NAME_CACHE_CAP:
                table.clear()

    async def _profile_name(self, client, user_id: str):
        """(name, ok) from `user/detail`; keeps the profile picture it comes with."""
        lookup = {'data': json.dumps({'user_id': user_id})}
        answer = await self._call(client, 'GET', '/v3.0/oa/user/detail', params=lookup)
        profile = answer.get('data') if answer.get('ok') else None
        profile = profile if isinstance(profile, dict) else {}
        picture = avatar_of(profile)
        if picture:
            self._avatars[user_id] = picture
        found = str(profile.get('display_name') or profile.get('user_alias') or '').strip()
        return found, answer

    async def _history_name(self, client, user_id: str):
        """(name, error) from the last messages of the conversation with this person."""
        query = {'user_id': user_id, 'offset': 0, 'count': 10}
        answer = await self._call(
            client, 'GET', '/v2.0/oa/conversation', params={'data': json.dumps(query)}
        )
        if not answer.get('ok'):
            return '', str(answer.get('error') or '')
        return conversation_name(answer.get('data'), user_id), ''

    async def _name_of(self, client, uid) -> str:
        """A customer's display name.

        Asks `user/detail` first. When Zalo refuses that (OA package, app permissions) or it has
        no name, the last messages of that conversation are read for `from_display_name`. A name
        found is remembered; a miss is logged with Zalo's reason and retried only after
        NAME_RETRY_S. (Remembering misses forever left every Zalo OA chat named by a bare id.)"""
        user_id = str(uid or '')
        if not user_id:
            return ''
        if self._names.get(user_id):
            return self._names[user_id]
        asked_at = time.time()
        if asked_at < self._name_retry.get(user_id, 0):
            return ''
        found, detail = await self._profile_name(client, user_id)
        history_error = ''
        if not found:
            found, history_error = await self._history_name(client, user_id)
        self._trim_customer_caches()
        if found:
            self._names[user_id] = found
            self._name_retry.pop(user_id, None)
            return found
        self._name_retry[user_id] = asked_at + NAME_RETRY_S
        detail_note = 'no name' if detail.get('ok') else (detail.get('error') or 'failed')
        print(
            f'[zalo_oa] no display name for {user_id} on OA {self.oa_id}: user/detail '
            f'{detail_note}; conversation {history_error or "no name"}; '
            f'next try in {NAME_RETRY_S // 60} min',
            file=sys.stderr,
        )
        return ''

    async def _nameless_customers(self) -> list | None:
        """Inbox customers of this account still shown by a bare id; None when there is no
        account to ask about or the inbox could not be read."""
        if self.account_id:
            try:
                store = importlib.import_module('conversations')
                return await asyncio.to_thread(
                    store.nameless_customers, CHANNEL, self.account_id, BACKFILL_MAX
                )
            except Exception as exc:
                print(f'[zalo_oa backfill] {type(exc).__name__}: {exc}', file=sys.stderr)
        return None

    async def backfill_names(self, client=None) -> int:
        """Give a name to this OA's inbox customers that are still shown as a bare id (left over
        from when failed lookups were kept forever). Called once at start; returns how many got
        named."""
        nameless = await self._nameless_customers()
        if nameless is None:
            return 0
        store = importlib.import_module('conversations')
        named = 0
        given = contextlib.nullcontext(client) if client is not None else None
        async with given or httpx.AsyncClient(timeout=20.0) as session:
            waiting = list(nameless)
            while waiting and not self._stop:
                customer_id = waiting.pop(0)
                found = await self._name_of(session, customer_id)
                renamed = found and await asyncio.to_thread(
                    store.set_customer_name, CHANNEL, self.account_id, customer_id, found
                )
                named += 1 if renamed else 0
        if nameless:
            print(
                f'[zalo_oa] named {named} of {len(nameless)} nameless customers on OA {self.oa_id}',
                file=sys.stderr,
            )
        return named

    # ---- Inbound -------------------------------------------------------------------------------

    def _seen_before(self, message_key) -> bool:
        """True for a message already handled (Zalo retries a webhook); remembers new ones."""
        key = str(message_key or '')
        repeat = bool(key) and key in self._handled_ids
        if key and not repeat:
            self._handled_ids[key] = None
            if len(self._handled_ids) > _SEEN_IDS_CAP:
                self._handled_ids.popitem(last=False)
        return repeat

    async def _download(self, client, url, fallbacks=()) -> tuple:
        """Fetch a Zalo file and return (bytes, mime) from the first address that gives content.

        Each address is tried plainly, then with browser headers. An empty body never counts as a
        file (it used to be stored as a 0-byte photo nobody could see). When some attempt of a
        pass was empty the file may still be on its way, so after each `EMPTY_RETRY_WAITS` delay
        another pass is made; plain errors (404, timeouts) do not trigger that. Raises
        `EmptyDownload` when emptiness was the last word, else the last error."""
        addresses = [url] + [extra for extra in fallbacks if extra and extra != url]
        last_error = None
        saw_empty = False
        for delay in (0.0, *EMPTY_RETRY_WAITS):
            if delay:
                await _sleep(delay)
            saw_empty = False
            for address in addresses:
                for headers in (None, BROWSER_HEADERS):
                    try:
                        response = await client.get(
                            address,
                            headers=headers,
                            timeout=httpx.Timeout(180.0),
                            follow_redirects=True,
                        )
                        response.raise_for_status()
                    except Exception as exc:  # noqa: BLE001 - move on, remember the failure
                        last_error = exc
                        continue
                    body = response.content
                    if len(body) > _DOWNLOAD_CAP_MB * 1024 * 1024:
                        raise RuntimeError(f'larger than {_DOWNLOAD_CAP_MB}MB')
                    if body:
                        mime = str(response.headers.get('content-type') or '')
                        return body, mime.split(';')[0].strip()
                    saw_empty = True
            if not saw_empty:
                break
        # An empty file is the more helpful thing to report: the customer can simply resend it.
        if saw_empty or last_error is None:
            raise EmptyDownload('Zalo returned an empty file')
        raise last_error

    @staticmethod
    def _thumbs(payload) -> list:
        """Preview-image addresses of an attachment, tried when the full file comes back empty."""
        if not isinstance(payload, dict):
            return []
        candidates = [str(payload.get(key) or '') for key in _THUMB_KEYS]
        return [link for link in candidates if link.startswith(_HTTP_PREFIXES)]

    async def _voice_text(self, audio: bytes) -> str:
        if not self.stt_fn:
            return stt.loi_thanh_dong('thieu_key')
        try:
            heard = await self.stt_fn(audio, f'zalo_oa_{int(time.time())}.m4a')
        except Exception as exc:
            heard = {
                'ok': False,
                'noi_voi_naota': stt.loi_thanh_dong('loi', f'{type(exc).__name__}: {exc}'),
            }
        heard = heard or {}
        if not heard.get('ok'):
            return heard.get('noi_voi_naota') or stt.loi_thanh_dong('loi')
        return stt.khoi_thoai(heard.get('text'), 'Zalo OA')

    @staticmethod
    def _image_failure(url: str, exc: Exception) -> str:
        # Zalo's own address is kept: a person or a plugin can still open it while Zalo serves it.
        if isinstance(exc, EmptyDownload):
            return localefmt.chu(
                '[Người dùng gửi ảnh qua Zalo OA nhưng Zalo trả về tệp rỗng nên chưa ai xem được '
                f'ảnh. Hãy nhờ khách gửi lại ảnh: {url}]',
                '[The user sent an image on Zalo OA but Zalo returned an empty file, so nobody can '
                f'see it yet. Ask them to send it again: {url}]',
            )
        return localefmt.chu(
            f'[Người dùng gửi ảnh qua Zalo OA nhưng Naota chưa tải được ({exc}): {url}]',
            f'[The user sent an image on Zalo OA but Naota could not download it ({exc}): {url}]',
        )

    async def _attachment_text(self, client, attachment, chat_id) -> str:
        kind = str(attachment.get('type') or '')
        payload = attachment.get('payload') or {}
        url = str(payload.get('url') or '')
        if kind == 'location':
            where = payload.get('coordinates') or {}
            return f"[location: {where.get('latitude')}, {where.get('longitude')}]"
        if kind == 'sticker':
            return localefmt.chu('[Người dùng gửi một nhãn dán]', '[The user sent a sticker]')
        if kind == 'link':
            return link_text(payload)
        if kind not in _DOWNLOADABLE_TYPES:
            # A card this code does not know yet (business card, shared post...): keep what it
            # says instead of losing it, and log its keys so the case can be handled later.
            shape = sorted(payload) if isinstance(payload, dict) else type(payload)
            print(f'[zalo_oa] attachment type {kind!r} keys {shape}', file=sys.stderr)
            return link_text(payload) if isinstance(payload, dict) else ''
        url = url or (payload_links(payload) or [''])[0]
        if not url:
            return ''
        if kind in ('video', 'gif'):
            return localefmt.chu(
                f'[Người dùng gửi một video qua Zalo OA: {url}]',
                f'[The user sent a video on Zalo OA: {url}]',
            )
        is_photo = kind == 'image'
        try:
            content, mime = await self._download(
                client, url, self._thumbs(payload) if is_photo else ()
            )
        except Exception as exc:
            if is_photo:
                return self._image_failure(url, exc)
            return f'[{kind}: {type(exc).__name__}: {exc}: {url}]'
        if kind in ('audio', 'voice'):
            return await self._voice_text(content)
        original_name = str(payload.get('name') or url)
        saved_to = await asyncio.to_thread(
            self._save, chat_id, content, mime, original_name, 'zalo_oa', is_photo
        )
        if is_photo:
            return localefmt.chu(
                f'[Người dùng gửi ảnh qua Zalo OA, đã tải về: {saved_to}]',
                f'[The user sent an image on Zalo OA, downloaded to: {saved_to}]',
            )
        return localefmt.chu(
            f'[Người dùng gửi file qua Zalo OA, đã tải về: {saved_to}]',
            f'[The user sent a file on Zalo OA, downloaded to: {saved_to}]',
        )

    async def _event_text(self, client, event, chat_id) -> str:
        if event.get('event_name') == 'user_submit_info':
            submitted = event.get('info') or {}
            return '; '.join(f'{key}: {value}' for key, value in submitted.items() if value)
        message = event.get('message') or {}
        pieces = []
        for attachment in message.get('attachments') or []:
            described = await self._attachment_text(client, attachment, chat_id)
            if described:
                pieces.append(described)
        typed = str(message.get('text') or '').strip()
        if typed:
            pieces.append(typed)
        return '\n'.join(pieces).strip()

    async def _safe_event(self, event):
        await _logged('event', self._on_event(event))

    async def _on_event(self, event):
        message = event.get('message') or {}
        sender_info = event.get('sender') or {}
        sender = str(sender_info.get('id') or event.get('user_id') or '')
        # Events without a message id (form submissions) are told apart by who, when and what.
        fallback_key = ':'.join(
            str(part)
            for part in (sender_info.get('id'), event.get('timestamp'), event.get('event_name'))
        )
        dedupe_key = message.get('msg_id') or fallback_key
        if self._stop or self._seen_before(dedupe_key) or sender in ('', self.oa_id):
            return
        arrived = time.time()
        self.last_inbound = arrived
        client = self._shared_client()
        name = await self._name_of(client, sender)
        turn_meta = {
            'platform': CHANNEL,
            'chat_id': sender,
            'chat_type': 'private',
            'chat_title': '',
            'user_name': name,
            'username': name,
            'user_id': sender,
            # Picture link that came with the name (customer_avatar.py); "" when Zalo gave none.
            'user_avatar': self._avatars.get(sender, ''),
            'message_id': str(message.get('msg_id') or ''),
            'bot_username': self.bot_username,
            'mentioned': False,
            'reply_to_bot': False,
            # Taken before any download: `chatbot_runtime.staff_yielding` uses it to tell the
            # bot's automatic reply apart from a staff member's answer to the same message.
            'received_at': arrived,
        }
        if self.chat_ids and sender not in self.chat_ids:
            refusal = localefmt.chu(
                'Bạn không có quyền dùng bot Naota này.',
                'You are not allowed to use this Naota bot.',
            )
            await self._send(client, sender, refusal)
        else:
            said = await self._event_text(client, event, sender)
            if said:
                await self._dispatch(client, sender, said, turn_meta)

    # ---- Messages the OA sent itself (staff in the OA app) -------------------------------------

    async def _safe_staff(self, event):
        await _logged('staff message', self._on_staff(event))

    def _is_bot_echo(self, chat_id: str, msg_id: str, text: str, kinds: list) -> bool:
        if chat_files.is_own_echo(CHANNEL, chat_id, message_id=msg_id):
            return True
        if self._seen_before('out:' + msg_id if msg_id else ''):
            return True
        if kinds:
            # The bot sends a picture and its caption as ONE message, so any matching attachment
            # means the whole event is the bot's echo.
            return any(chat_files.is_own_echo(CHANNEL, chat_id, kind=kind) for kind in kinds)
        return chat_files.is_own_echo(CHANNEL, chat_id, text=text)

    async def _on_staff(self, event):
        """Handle an `oa_send_*` event. The bot's own echo is dropped; a person's message from
        the OA app is passed to `event_fn("staff_sent", ...)` with its words and files so the
        inbox can file what each file says."""
        message = event.get('message') or {}
        msg_id = str(message.get('msg_id') or '')
        customer = str((event.get('recipient') or {}).get('id') or event.get('user_id') or '')
        if self._stop or not customer or customer == self.oa_id or not self.event_fn:
            return
        typed = str(message.get('text') or '').strip()
        attachments = [a for a in message.get('attachments') or [] if isinstance(a, dict)]
        kinds = [
            'image' if str(a.get('type') or '') in ('image', 'gif') else 'file' for a in attachments
        ]
        if self._is_bot_echo(customer, msg_id, typed, kinds):
            return
        client = self._shared_client()
        saved_files, notes = [], []
        for attachment, kind in zip(attachments, kinds):
            att_type = str(attachment.get('type') or '')
            payload = attachment.get('payload') or {}
            url = str(payload.get('url') or '')
            label = str(payload.get('name') or '').strip()
            if url and att_type in ('image', 'gif', 'file'):
                thumbs = self._thumbs(payload) if att_type == 'image' else ()
                try:
                    content, mime = await self._download(client, url, thumbs)
                except Exception as exc:
                    notes.append(f'[{att_type} {label}: {type(exc).__name__}: {exc}: {url}]')
                    continue
                saved_to = await asyncio.to_thread(
                    self._save,
                    customer,
                    content,
                    mime,
                    label or url,
                    'zalo_oa_staff',
                    kind == 'image',
                )
                default_label = 'photo' if kind == 'image' else 'file'
                saved_files.append(
                    {'path': str(saved_to), 'kind': kind, 'name': label or default_label}
                )
            elif att_type == 'sticker':
                notes.append('[sticker]')
            elif att_type == 'link':
                notes.append(link_text(payload))
            elif url:
                notes.append(f'[{att_type}: {url}]')
        lines = [note for note in notes if note]
        if typed:
            lines.append(typed)
        words = '\n'.join(lines).strip()
        if not words and not saved_files:
            return
        # A chat opened by the OA should show the customer's name, not a bare user id.
        try:
            customer_name = await self._name_of(client, customer)
        except Exception:  # noqa: BLE001
            customer_name = ''
        await self.event_fn(
            'staff_sent',
            {
                'chat_id': customer,
                'account_id': self.account_id,
                'message_id': msg_id,
                'text': words,
                'files': saved_files,
                'platform': CHANNEL,
                'ts': time.time(),
                'customer_name': customer_name,
            },
        )

    def _save(self, chat_id, data, mime, name_or_url, prefix, image=False):
        """Store one downloaded file in the chat's download folder, suffixed by `file_extension`.
        Refuses to write an empty file."""
        if not data:
            raise EmptyDownload('Zalo returned an empty file')
        if callable(self.download_dir):
            folder = self.download_dir(chat_id)
        else:
            folder = self.download_dir
        target_dir = Path(folder) if folder else Path('zalo-oa-inbox')
        target_dir.mkdir(parents=True, exist_ok=True)
        suffix = file_extension(data, mime, name_or_url, image)
        target = target_dir / f'{prefix}_{int(time.time() * 1000)}{suffix}'
        target.write_bytes(data)
        return target

    # ---- One turn ------------------------------------------------------------------------------

    def _turn_error_text(self, exc: Exception) -> str:
        print(f'[zalo_oa turn failed] {type(exc).__name__}: {exc}', file=sys.stderr)
        if not self.giau_trang_thai:
            return f'⚠ {type(exc).__name__}: {exc}'
        # A customer bot shows the same human sentence as the other channels.
        return importlib.import_module('telegram_bot').CAU_LOI_NGUOI_THAT

    async def _handle_turn(self, client, chat_id, text, meta=None):
        tools: list[str] = []
        started = time.monotonic()

        async def progress(update):
            tool_name = ten_tool(update)
            if tool_name and tool_name not in tools:
                tools.append(tool_name)

        try:
            answer = await self.answer_fn(text, meta, progress)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            answer = self._turn_error_text(exc)
        packed = isinstance(answer, dict)
        files = (answer.get('files') or []) if packed else []
        reply = (answer.get('text') or '') if packed else answer
        if packed and answer.get('im_lang') and not str(reply or '').strip() and not files:
            return
        if not self.giau_trang_thai:
            reply = with_trace(reply, tools, time.monotonic() - started)
        if not files or str(reply or '').strip():
            await self._send(client, chat_id, reply)
        for item in files:
            as_dict = isinstance(item, dict)
            path = item.get('path') if as_dict else item
            note = item.get('caption', '') if as_dict else ''
            sent, why = await self.send_file(path, note, chat_id=chat_id)
            if not sent and not self.giau_trang_thai:
                await self._send(client, chat_id, f'⚠ {Path(str(path)).name}: {why}')

    # ---- Lifecycle -----------------------------------------------------------------------------

    def _mark_failed(self, why: str) -> None:
        self.status = 'error'
        self.last_error = why

    async def _watch(self):
        """Nothing to connect to (the webhook pushes). Check the token, learn the OA id, register,
        then keep renewing the token ahead of its expiry until stopped."""
        gaps = missing_parts(KEEPER.load(self.account_id, self._raw))
        if gaps:
            # Without the OA secret key every webhook call fails its signature check (401): the bot
            # would look fine while hearing nothing, so it does not start at all.
            self._mark_failed(localefmt.chu('Còn thiếu: ', 'Missing: ') + ', '.join(gaps))
            return
        async with httpx.AsyncClient(timeout=20.0) as client:
            identity = await whoami(client, self)
        if not identity.get('ok'):
            self._mark_failed(identity.get('error', ''))
            self.loi_danh_tinh = self.last_error
            return
        self.oa_id = identity.get('username', '') or self.oa_id
        self.bot_id, self.bot_username = self.oa_id, identity.get('bot_name', '')
        self.loi_danh_tinh = ''
        if _REGISTRY.get(self.oa_id, self) is not self:
            print(
                f'[zalo_oa] OA {self.oa_id} was served by another bot; the newest one takes over',
                file=sys.stderr,
            )
        _REGISTRY[self.oa_id] = self
        self.status, self.last_error = 'polling', ''
        asyncio.create_task(self._safe_backfill())
        try:
            await self._keep_token_fresh()
        finally:
            self._unregister()

    def _unregister(self) -> None:
        """Leave the OA registry, unless a newer bot for the same OA already took the place."""
        if _REGISTRY.get(self.oa_id) is self:
            del _REGISTRY[self.oa_id]

    async def _keep_token_fresh(self):
        while not self._stop:
            expiry = float(KEEPER.load(self.account_id, self._raw).get('expires_at') or 0)
            wait = min(expiry - time.time() - REFRESH_MARGIN, 3600.0)
            await asyncio.sleep(max(60.0, wait))
            if not self._stop:
                await self._renew_once()

    async def _renew_once(self) -> None:
        token, error = await self._token()
        self.last_error = '' if token else error
        if not token:
            # Stay registered: an access token that still works carries replies until it runs
            # out, and the owner reads the reason on the bot card.
            print(f'[zalo_oa] token refresh for OA {self.oa_id}: {error}', file=sys.stderr)
            await asyncio.sleep(600)

    async def _safe_backfill(self):
        await _logged('backfill', self.backfill_names())

    def start(self) -> None:
        self._stop, self.status = False, 'starting'
        idle = self._task is None or self._task.done()
        if idle:
            self._task = asyncio.create_task(self._watch())

    def stop(self) -> None:
        self._stop, self.status = True, 'stopped'
        self._unregister()
        turns = [job for job in self._current.values() if job and not job.done()]
        for job in turns:
            job.cancel()
        for table in (self._current, self._cho):
            table.clear()
        watcher, self._task = self._task, None
        if watcher:
            watcher.cancel()
        client, self._client = self._client, None
        if client:
            with contextlib.suppress(Exception):
                asyncio.get_event_loop().create_task(client.aclose())


async def whoami(client, bot: ZaloOABot) -> dict:
    """Ask Zalo which OA the bot's token belongs to.

    {"ok": True, "username": <OA id>, "bot_name", "account_type"} or {"ok": False, "error"}."""
    answer = await bot._call(client, 'GET', '/v2.0/oa/getoa')
    if not answer.get('ok'):
        return {'ok': False, 'error': answer.get('error', '')}
    info = answer.get('data') or {}
    found_id = str(info.get('oa_id') or '')
    if found_id:
        return {
            'ok': True,
            'username': found_id,
            'bot_name': str(info.get('name') or ''),
            'account_type': str(info.get('package_name') or info.get('oa_type') or ''),
        }
    no_oa = localefmt.chu(
        'Zalo không trả về OA nào cho token này', 'Zalo returned no OA for this token'
    )
    return {'ok': False, 'error': no_oa}


async def check_credentials(raw: str) -> dict:
    """Validate what the owner pasted in the Add account form.

    Refreshing once is the only way to know the keys work and which OA they open, so this spends
    the pasted refresh token, parks the rotated pair for the account about to be saved and reads
    the OA's identity."""
    pasted = split_credentials(raw)
    gaps = missing_parts(pasted)
    if gaps:
        return {'ok': False, 'error': _missing_message(gaps)}
    pasted_refresh = pasted['refresh_token']
    rotated = _claim_parked_pair(pasted_refresh)
    async with httpx.AsyncClient(timeout=20.0) as client:
        if rotated is None:
            outcome = await refresh_tokens(client, pasted)
            if not outcome.get('ok'):
                return {'ok': False, 'error': outcome.get('error', '')}
            rotated = _with_new_pair(pasted, outcome)
        probe = ZaloOABot(dump_credentials(rotated), '', None, giau_trang_thai=True)
        identity = await whoami(client, probe)
    if identity.get('ok'):
        rotated['oa_id'] = identity['username']
    _park_rotated_pair(pasted_refresh, rotated)
    return identity


# Zalo error codes (OA Open API v3) the owner can do something about, as (vi, en). Other codes
# keep the message Zalo sent.
_WINDOW_CLOSED = (
    'khách đã lâu không nhắn cho OA nên Zalo không cho gửi tin tư vấn nữa. Khách nhắn lại là '
    'mở lại khung trả lời',
    'the customer has not written to the OA for too long, so Zalo no longer allows a consultation '
    'message. The window reopens when they write again',
)
_ERROR_HINTS = {
    -216: (
        'access token Zalo OA không hợp lệ. Naota đã thử làm mới; nếu vẫn lỗi, tạo refresh token '
        'mới rồi dán lại',
        'the Zalo OA access token is invalid. Naota tried to refresh it; if it still fails, create '
        'a new refresh token and paste it again',
    ),
    -124: ('access token Zalo OA đã hết hạn', 'the Zalo OA access token has expired'),
    -213: (
        'người này chưa quan tâm OA hoặc đã bỏ quan tâm',
        'this person does not follow the OA (or unfollowed it)',
    ),
    -230: _WINDOW_CLOSED,
    -224: (
        'gói dịch vụ của OA chưa cho dùng tính năng này qua API. Kiểm tra gói OA ở oa.zalo.me',
        "the OA's service package does not allow this through the API. Check the OA package on "
        'oa.zalo.me',
    ),
    -14029: (
        'app trên developers.zalo.me chưa được duyệt hoặc chưa được cấp quyền cho OA này',
        'the app on developers.zalo.me is not approved or not granted access to this OA',
    ),
    -201: (
        'tham số sai, thường là user id không thuộc OA này',
        'invalid parameter, usually a user id that does not belong to this OA',
    ),
    -235: (
        'loại OA này chưa được Zalo cho dùng tính năng này qua API (thường gặp khi đọc thông tin '
        'khách)',
        'this OA type may not use this through the API (seen when reading customer details)',
    ),
    -32: (
        'vượt hạn mức gọi API của Zalo, thử lại sau',
        'Zalo API rate limit reached, try again later',
    ),
}


def _explain_error(code, fallback='') -> str:
    numeric = None
    with contextlib.suppress(Exception):
        numeric = int(code)
    known = _ERROR_HINTS.get(numeric) if numeric is not None else None
    if known:
        vi, en = known
        return localefmt.chu(f'{vi} ({numeric})', f'{en} ({numeric})')
    suffix = f' ({code})' if code else ''
    return str(fallback or 'error') + suffix


# ---- Domain verification ------------------------------------------------------------------------

_CODE_CHARS = r'[A-Za-z0-9_\-]{6,80}'


def parse_site_code(raw: str) -> str:
    """Extract Zalo's domain verification code from whatever was pasted: the file name
    `zalo_verifier<code>.html`, the meta tag, or the code on its own."""
    text = str(raw or '').strip()
    patterns = (
        rf'zalo_verifier({_CODE_CHARS})\.html',
        rf'zalo-platform-site-verification[^>]*content\s*=\s*["\']({_CODE_CHARS})["\']',
    )
    for pattern in patterns:
        found = re.search(pattern, text)
        if found:
            return found.group(1)
    if re.fullmatch(_CODE_CHARS, text):
        return text
    return ''


def verifier_html(code: str) -> str:
    meta = f'<meta name="zalo-platform-site-verification" content="{code}" />'
    return (
        '<!DOCTYPE html>\n<html><head>\n'
        + meta
        + '\n</head><body>There Is No Limit To What You Can Accomplish Using Zalo!</body></html>\n'
    )
