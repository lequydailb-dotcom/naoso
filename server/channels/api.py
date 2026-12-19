"""The internal API channel: one of the owner's own servers puts questions to ONE Chatbot over HTTP.

Typical use is a staff web app. A staff member asks something inside that app, the app's backend
posts the question to `TURN_PATH`, and shows whatever comes back. Still experimental: the request
and reply shapes may change.

Why this is a channel instead of reusing an API token: a token with the `chat` scope drives `/chat`
as the owner, with the shell, every tool and every brain. Here a Chatbot answers, so the bot's usual
fences stay up (its own brain only, no shell, no low-level data sources). The two never overlap:
a key minted here opens `TURN_PATH` alone, and an API token is refused on `TURN_PATH`.

Keys. Naota mints the key itself (`new_key`) and shows it to the owner once. The account store holds
one encrypted secret per account, and for this channel that secret is only the key's SHA-256, so the
key cannot be recovered from disk. A request is matched to its account by hashing the presented key
and comparing digests in constant time (`account_for_key`). Each account is bound to exactly one
bot; the caller has no say in which.

What the code enforces (the model is never trusted with any of it):
  1. A ceiling of "Chỉ đọc" (suggest) or "Đọc tài liệu" (read_docs). A bot set higher, or a per-chat
     exception lifting it higher, gets a 403 and a red bot card that says why. `chatbot_runtime`
     reads `PERMISSION_CEILING` again inside the turn, so skipping this module does not help.
  2. `scopes` travel with the key and are therefore trusted. They unlock private documents, but only
     in this channel's own namespace: files in `rieng-theo-nhom/api-<scope>/` or tagged
     `chat_scope: api:<scope>`. Without the prefix a key holder could reach documents that belong to
     a Zalo or Telegram chat of the same bot, since those use bare ids. `conversation_id` never
     counts as a scope.
  3. `context` is untrusted. The model sees it inside a fenced data block
     (`chatbot_runtime.attached_data_block`) and it never lands in the inbox. Limits: 4,000
     characters of `text`, 8,000 of `context`.
  4. Turn limits per conversation and per account, edited on the account form.
  5. Callers must come from `NAOTA_CHATBOT_API_ALLOW` (CIDR list, this machine by default) and must
     not arrive through a proxy or tunnel: a forwarding header means the request started outside.
     Docker's 172.16.0.0/12 is deliberately missing from the default. With a published port, traffic
     relayed by Docker's userland proxy (IPv6 for example) appears to come from the bridge gateway
     172.x.0.1, which would let the whole Internet through. A caller in another container has to be
     listed by hand.
  6. Nothing about the host leaks. The bot runs with `giau_trang_thai`, and any failure returns a
     plain sentence while the details go to the server log.
  7. Guessed keys hit the same per-IP counter and `auth_audit.jsonl` as API tokens (10 misses in 5
     minutes bans the IP for 15 minutes; only the first 12 characters are logged).
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import os
import re
import secrets
import sys
import time
from collections import deque

import localefmt
from channels import KenhSpec

# The callers are the owner's own systems, so there is no social network behind this channel.
NETWORKS = ()

SPEC = KenhSpec(
    id='api',
    nhan='API nội bộ',
    kind='bot',
    logo='api',
    mau='#475569',
    lay_token=(
        'Naota tự sinh khoá khi bạn bấm Lưu và chỉ hiện đúng một lần. '
        'Dán khoá đó vào máy chủ sẽ gọi bot (header Authorization: Bearer).'
    ),
    tom_tat=(
        'Thử nghiệm. Cho một máy chủ của bạn (vd web nội bộ) hỏi bot qua HTTP. '
        'Bot chỉ chạy ở mức Chỉ đọc hoặc Đọc tài liệu, không gửi tin ra ngoài.'
    ),
    nang_luc={'nhom': False, 'gui_chu': False, 'gui_file': False},
    en={
        'nhan': 'Internal API',
        'lay_token': (
            'Naota generates a key when you click Save and shows it exactly once. '
            'Put that key on the server that calls the bot (header Authorization: Bearer).'
        ),
        'tom_tat': (
            'Experimental. Lets one of your servers (an internal web app, say) ask the bot over '
            'HTTP. The bot runs at Read only or Read documents, and sends nothing out.'
        ),
    },
)

TURN_PATH = '/chatbot-api/v1/turn'
# routes/channels.py reads this flag: the add-account form shows no token field, Naota mints the key.
GENERATED_KEY = True
# Top permission level allowed on this channel; chatbot_runtime checks it again during every turn.
PERMISSION_CEILING = 'read_docs'
ALLOWED_LEVELS = ('suggest', 'read_docs')
GUIDE = {'vi': '25-chatbot.md', 'en': '25-chatbots.md'}

KEY_PREFIX = 'ntc_'
KEY_BYTES = 32
TEXT_MAX = 4_000
CONTEXT_MAX = 8_000
BODY_MAX = 64_000
TURN_TIMEOUT_S = 90
# With the "api:" prefix added, this still fits the chat id length chatbot_store._clean_ma keeps.
CONVERSATION_ID_MAX = 60
SCOPES_MAX = 20
DEDUPE_MAX = 5_000
DEDUPE_TTL_S = 24 * 3600

ENV_ALLOW = 'NAOTA_CHATBOT_API_ALLOW'
# Loopback only. Anything else (another container, a LAN host) is added by the owner to
# NAOTA_CHATBOT_API_ALLOW, kept as tight as possible: one address or the one shared Docker network.
DEFAULT_ALLOW = '127.0.0.0/8,::1/128'
# Headers a reverse proxy or tunnel stamps on a request; a direct server-to-server call carries none.
# Mirrors main._FORWARD_HEADERS. Nginx Proxy Manager sits on the same Docker network, so without this
# test every visitor it relays would look like an allowed local address.
_PROXY_MARKERS = ('x-forwarded-for', 'x-real-ip', 'forwarded', 'cf-connecting-ip')

_CONVERSATION_SHAPE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:@-]*$')
_SCOPE_SHAPE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,79}$')
_CONTROL_CHARS = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')

# The account form edits these; the values live in the account's `meta`.
SETTINGS = (
    {
        'key': 'conv_limit',
        'default': 20,
        'min': 1,
        'max': 1000,
        'vi': 'Số lượt mỗi hội thoại',
        'en': 'Turns per conversation',
    },
    {
        'key': 'conv_window_min',
        'default': 10,
        'min': 1,
        'max': 1440,
        'vi': 'trong (phút)',
        'en': 'within (minutes)',
    },
    {
        'key': 'account_per_hour',
        'default': 300,
        'min': 1,
        'max': 100_000,
        'vi': 'Số lượt cả tài khoản mỗi giờ',
        'en': 'Turns per hour, whole account',
    },
)

# Live transports by account id. `ApiBot._stay_registered` adds itself, `handle_http` looks bots up here.
_REGISTRY: dict = {}
# Replies by (account id, message id), as {'ts', 'fut'}. The first request with a given message id
# does the work; a repeat waits on the same future and receives the same answer.
_DONE: dict = {}
# Turn timestamps per rate-limit bucket (a deque each).
_HITS: dict = {}


# ---- keys -------------------------------------------------------------------------------------


def key_hash(raw: str) -> str:
    digest = hashlib.sha256(str(raw or '').encode('utf-8')).hexdigest()
    return f'sha256:{digest}'


def new_key() -> tuple:
    """Mint a key. Returns (key for the owner, value to store); the key itself is never persisted."""
    fresh = f'{KEY_PREFIX}{secrets.token_urlsafe(KEY_BYTES)}'
    return fresh, key_hash(fresh)


def key_meta(raw: str) -> dict:
    """The safe-to-show facts about a key for the account card (12-char prefix, like API tokens)."""
    shown = str(raw or '')[:12]
    return {'key_prefix': shown, 'key_created_at': time.time()}


def account_for_key(raw: str) -> dict | None:
    """Find this channel's account owning `raw`, or None. Digests are compared in constant time."""
    presented = str(raw or '').strip()
    if not presented.startswith(KEY_PREFIX):
        return None
    import channel_accounts

    wanted = key_hash(presented)
    match = None
    # Every account is compared even after a hit, so timing says nothing about the list.
    for candidate in channel_accounts.list_accounts(SPEC.id):
        stored = channel_accounts.get_token(candidate.get('id') or '')
        if not stored:
            continue
        if secrets.compare_digest(stored, wanted) and match is None:
            match = candidate
    return match


async def verify_token(token: str) -> dict:
    """Part of the kind="bot" contract. Pasted tokens are always refused: keys are minted on Save."""
    reason = localefmt.chu(
        'Kênh API nội bộ không dùng token dán vào: Naota tự sinh khoá khi lưu.',
        'The internal API channel takes no pasted token: Naota generates the key on Save.',
    )
    return {'ok': False, 'error': reason}


# ---- per-account rate-limit settings ----------------------------------------------------------


def default_settings() -> dict:
    return dict((field['key'], field['default']) for field in SETTINGS)


def _as_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def settings_of(account: dict | None) -> dict:
    stored = (account or {}).get('meta') or {}
    result = default_settings()
    for field in SETTINGS:
        number = _as_int(stored.get(field['key']))
        if number is not None and field['min'] <= number <= field['max']:
            result[field['key']] = number
    return result


def clean_settings(data) -> tuple:
    """Check what the account form sent. Gives (settings, '') or (None, reason); out-of-range values
    are rejected, never silently clamped."""
    unreadable = (None, localefmt.chu('Cài đặt không đọc được.', 'The settings cannot be read.'))
    if isinstance(data, str):
        try:
            data = json.loads(data or '{}')
        except ValueError:
            return unreadable
    if not isinstance(data, dict):
        return unreadable
    accepted = {}
    for field in SETTINGS:
        name = field['key']
        if name not in data:
            continue
        number = _as_int(str(data[name]).strip())
        low, high = field['min'], field['max']
        if number is None or not low <= number <= high:
            reason = localefmt.chu(
                f'"{field["vi"]}" phải từ {low} đến {high}.',
                f'"{field["en"]}" must be {low} to {high}.',
            )
            return None, reason
        accepted[name] = number
    return accepted, ''


def account_settings_spec() -> list:
    """Form fields for the account card, labelled in the UI language (channels.cho_giao_dien)."""
    fields = []
    for field in SETTINGS:
        fields.append(
            {
                'key': field['key'],
                'nhan': localefmt.chu(field['vi'], field['en']),
                'min': field['min'],
                'max': field['max'],
                'default': field['default'],
            }
        )
    return fields


# ---- permission ceiling -----------------------------------------------------------------------

_EXCEPTION_TOO_HIGH = (
    'Ngoại lệ của cuộc chat này nâng bot lên quá mức Đọc tài liệu. '
    'Kênh API nội bộ chỉ chạy Chỉ đọc hoặc Đọc tài liệu: '
    'hạ ngoại lệ đó trên trang Chatbot.',
    "This chat's exception raises the bot above Read documents. "
    'The internal API channel only runs Read only or Read documents: '
    'lower that exception on the Chatbot page.',
)
_BOT_TOO_HIGH = (
    'Bot đang ở mức quyền cao hơn Đọc tài liệu. '
    'Kênh API nội bộ chỉ chạy Chỉ đọc hoặc Đọc tài liệu: hạ mức quyền của bot '
    'trên trang Chatbot thì kênh mới trả lời.',
    'The bot runs above Read documents. '
    'The internal API channel only runs Read only or Read documents: '
    "lower the bot's level on the Chatbot page and the channel answers again.",
)


def ceiling_problem(cfg: dict | None, meta: dict | None = None) -> str:
    """Explain why the bot may not answer here, or return '' when it may. With `meta`, the turn's
    per-chat exception is applied first: it can lower a chat but never lift it past the ceiling."""
    if not cfg:
        return ''
    import chatbot_store

    effective = chatbot_store.ap_ngoai_le(cfg, meta) if meta else cfg
    if str(effective.get('muc_quyen') or chatbot_store.MUC_QUYEN_DEFAULT) in ALLOWED_LEVELS:
        return ''
    base_level_ok = str(cfg.get('muc_quyen') or '') in ALLOWED_LEVELS
    blame_exception = effective is not cfg and base_level_ok
    vi, en = _EXCEPTION_TOO_HIGH if blame_exception else _BOT_TOO_HIGH
    return localefmt.chu(vi, en)


def _bound_bot(account_id: str) -> dict | None:
    import chatbot_store

    candidates = chatbot_store.bots_using_account(account_id)
    if not candidates:
        return None
    for bot_cfg in candidates:
        if bot_cfg.get('enabled'):
            return bot_cfg
    return candidates[0]


# ---- where a request comes from ---------------------------------------------------------------


def allowed_networks() -> list:
    """`NAOTA_CHATBOT_API_ALLOW` parsed into networks. Bad entries are logged and dropped; an empty
    list lets nobody in."""
    configured = os.environ.get(ENV_ALLOW)
    if configured is None:
        configured = DEFAULT_ALLOW
    networks = []
    for entry in re.split(r'[\s,;]+', configured.strip()):
        if not entry:
            continue
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            print(
                f'[chatbot-api] {ENV_ALLOW}: skipping a non-CIDR entry: {entry!r}', file=sys.stderr
            )
    return networks


def source_allowed(ip: str, headers: dict | None = None) -> bool:
    lowered = {str(name).lower(): value for name, value in (headers or {}).items()}
    if any(lowered.get(marker) for marker in _PROXY_MARKERS):
        return False
    try:
        address = ipaddress.ip_address(str(ip or '').strip())
    except ValueError:
        return False
    # An IPv4 caller seen through an IPv6 socket is judged by its IPv4 address.
    address = getattr(address, 'ipv4_mapped', None) or address
    for network in allowed_networks():
        if network.version == address.version and address in network:
            return True
    return False


# ---- turn limits and repeated message ids -----------------------------------------------------


def _has_room(key: tuple, limit: int, window_s: float, now: float) -> bool:
    stamps = _HITS.get(key)
    if stamps is None:
        return True
    # Forget turns that have slid out of the window.
    while stamps and now - stamps[0] >= window_s:
        stamps.popleft()
    if stamps:
        return len(stamps) < limit
    del _HITS[key]
    return True


def _record_hit(key: tuple, now: float) -> None:
    if key not in _HITS:
        _HITS[key] = deque()
    _HITS[key].append(now)


def rate_check(account: dict, conversation_id: str, now: float | None = None) -> str:
    """Count a turn if both limits allow it and return ''; otherwise name the limit that was hit
    ('conversation' or 'account') and count nothing."""
    if now is None:
        now = time.time()
    limits = settings_of(account)
    account_id = account.get('id') or ''
    conversation_window = limits['conv_window_min'] * 60
    buckets = (
        (
            'conversation',
            ('conv', account_id, conversation_id),
            limits['conv_limit'],
            conversation_window,
        ),
        ('account', ('acc', account_id), limits['account_per_hour'], 3600),
    )
    for label, bucket, cap, window in buckets:
        if not _has_room(bucket, cap, window, now):
            return label
    for _label, bucket, _cap, _window in buckets:
        _record_hit(bucket, now)
    return ''


def _forget_old_replies(now: float) -> None:
    expired = [key for key, entry in _DONE.items() if now - entry['ts'] > DEDUPE_TTL_S]
    for key in expired:
        _DONE.pop(key, None)
    # Oldest first: dicts keep insertion order.
    overflow = len(_DONE) - DEDUPE_MAX
    for key in list(_DONE)[: max(overflow, 0)]:
        _DONE.pop(key, None)


def reset_for_test() -> None:
    for table in (_REGISTRY, _DONE, _HITS):
        table.clear()


# ---- request parsing --------------------------------------------------------------------------


def _failure(status: int, code: str, vi: str, en: str, **more) -> tuple:
    payload = {'ok': False, 'code': code, 'error': localefmt.chu(vi, en)}
    payload.update(more)
    return status, payload


def _one_line(value, limit: int) -> str:
    without_controls = _CONTROL_CHARS.sub(' ', str(value or ''))
    return ' '.join(without_controls.split())[:limit]


def _field_error(name: str) -> tuple:
    return None, _failure(
        400,
        'bad_request',
        f'Trường {name} thiếu hoặc không hợp lệ.',
        f'Field {name} is missing or invalid.',
        field=name,
    )


def _ok_message_id(value) -> bool:
    if not isinstance(value, str) or len(value) > 200:
        return False
    return bool(value.strip()) and not _CONTROL_CHARS.search(value)


def _ok_conversation_id(value) -> bool:
    if not isinstance(value, str):
        return False
    return 0 < len(value) <= CONVERSATION_ID_MAX and bool(_CONVERSATION_SHAPE.match(value))


def _ok_user_id(value) -> bool:
    # bool is an int subclass, so it is ruled out by name.
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return False
    as_text = str(value)
    return bool(as_text.strip()) and len(as_text) <= 64


def _ok_scopes(value) -> bool:
    if not isinstance(value, list) or len(value) > SCOPES_MAX:
        return False
    return all(isinstance(item, str) and _SCOPE_SHAPE.match(item) for item in value)


def _over_length(name: str, limit: int) -> tuple:
    return None, _failure(
        413,
        'too_large',
        f'{name} dài quá {limit} ký tự.',
        f'{name} is longer than {limit} characters.',
        field=name,
    )


def parse_body(raw: bytes) -> tuple:
    """Turn the raw body into a turn dict: (turn, None), or (None, error tuple). A rejected field is
    always named; nothing gets trimmed behind the caller's back."""
    data = raw or b''
    if len(data) > BODY_MAX:
        return None, too_large()
    try:
        body = json.loads(data.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return None, _failure(
            400, 'bad_request', 'Thân request phải là JSON.', 'The request body must be JSON.'
        )
    if not isinstance(body, dict):
        return None, _failure(
            400,
            'bad_request',
            'Thân request phải là một object JSON.',
            'The request body must be a JSON object.',
        )

    message_id = body.get('message_id')
    if not _ok_message_id(message_id):
        return _field_error('message_id')
    conversation_id = body.get('conversation_id')
    if not _ok_conversation_id(conversation_id):
        return _field_error('conversation_id')
    user = body.get('user')
    if not isinstance(user, dict):
        return _field_error('user')
    user_id = user.get('id')
    if not _ok_user_id(user_id):
        return _field_error('user.id')
    user_name = _one_line(user.get('name'), 80)
    scopes = body.get('scopes', [])
    if not _ok_scopes(scopes):
        return _field_error('scopes')

    question = body.get('text')
    if not isinstance(question, str) or not question.strip():
        return _field_error('text')
    if len(question) > TEXT_MAX:
        return _over_length('text', TEXT_MAX)
    extra = body.get('context', '')
    if extra is None:
        extra = ''
    if not isinstance(extra, str):
        return _field_error('context')
    if len(extra) > CONTEXT_MAX:
        return _over_length('context', CONTEXT_MAX)

    turn = {
        'message_id': message_id.strip(),
        'conversation_id': conversation_id,
        'user_id': str(user_id).strip(),
        'user_name': user_name,
        'scopes': list(dict.fromkeys(scopes)),
        'text': question.strip(),
        'context': extra.strip(),
    }
    return turn, None


# `chat_scope` values carry SCOPE_PREFIX; folders under rieng-theo-nhom/ carry SCOPE_DIR_PREFIX
# instead, because Windows forbids ':' in folder names.
SCOPE_PREFIX = 'api:'
SCOPE_DIR_PREFIX = 'api-'


def doc_scope_ids(scopes) -> list:
    """Every id the caller's scopes unlock: `api:<scope>` and `api-<scope>`, never the bare scope.
    Bare ids belong to Zalo or Telegram chats of the same bot, which a key holder must not see."""
    unlocked = []
    for scope in scopes or []:
        for prefix in (SCOPE_PREFIX, SCOPE_DIR_PREFIX):
            candidate = f'{prefix}{scope}'
            if candidate not in unlocked:
                unlocked.append(candidate)
    return unlocked


def build_meta(account_id: str, turn: dict) -> dict:
    """The `meta` the bot receives, same shape every transport uses. The chat id gets an `api:`
    prefix so no conversation id can collide with a Telegram or Zalo session of the same bot."""
    meta = {
        'platform': SPEC.id,
        'chat_id': f'api:{turn["conversation_id"]}',
        'chat_type': 'private',
        'chat_title': '',
        'user_id': turn['user_id'],
        'user_name': turn['user_name'],
        'username': '',
        'message_id': turn['message_id'],
        'mentioned': True,
        'reply_to_bot': False,
        'account_id': account_id,
    }
    # Came with the key, so trusted. Document search and the doc tools use these instead of the chat
    # id, and the prefixes keep them inside this channel's own documents.
    meta['doc_scopes'] = doc_scope_ids(turn['scopes'])
    # Supplied by the caller, so untrusted: the runtime wraps it as data for the model only.
    meta['attached_data'] = turn['context']
    return meta


# ---- HTTP -------------------------------------------------------------------------------------


def _key_from_header(header: str) -> str:
    text = str(header or '')
    scheme, rest = text[:7], text[7:]
    if scheme.lower() != 'bearer ':
        return ''
    return rest.strip()


def _internal_error(turn_id: str) -> tuple:
    return _failure(
        500,
        'internal',
        'Naota gặp lỗi khi xử lý lượt này.',
        'Naota hit an error handling this turn.',
        turn_id=turn_id,
    )


def _turn_failed(turn_id: str) -> tuple:
    return _failure(
        502,
        'turn_failed',
        'Bot chưa trả lời được lúc này.',
        'The bot could not answer right now.',
        turn_id=turn_id,
    )


async def handle_http(
    auth_header: str,
    client_ip: str,
    headers: dict | None,
    body: bytes,
    account: dict | None = None,
) -> tuple:
    """Serve one `POST TURN_PATH` and return (status, JSON body); never raises. Pass `account` when
    the route has already run `gate`."""
    turn_id = f'turn_{secrets.token_hex(8)}'
    try:
        return await _serve_turn(auth_header, client_ip, headers, body, turn_id, account)
    except Exception as exc:  # noqa: BLE001 - details stay in the log, the caller sees a plain line
        print(f'[chatbot-api {turn_id}] {type(exc).__name__}: {exc}', file=sys.stderr)
        return _internal_error(turn_id)


def gate(auth_header: str, client_ip: str, headers: dict | None) -> tuple:
    """Check source and key: (account, None) or (None, error tuple). It needs no body, so the route
    calls it first and an outsider or a caller without a key never makes Naota buffer a body."""
    import config as cfgmod

    if not source_allowed(client_ip, headers):
        print(
            f'[chatbot-api] refused source {client_ip} (outside {ENV_ALLOW} or through a proxy)',
            file=sys.stderr,
        )
        return None, _failure(
            403,
            'forbidden_source',
            'Nguồn gọi không được phép.',
            'This source may not call the API.',
        )
    if cfgmod.token_ip_banned(client_ip):
        return None, _failure(
            429,
            'banned',
            'Sai khoá quá nhiều lần, thử lại sau 15 phút.',
            'Too many wrong keys, try again in 15 minutes.',
        )
    presented = _key_from_header(auth_header)
    owner = account_for_key(presented) if presented else None
    if owner:
        return owner, None
    if presented:
        cfgmod.note_token_failure(client_ip, presented[:12])
    return None, _failure(
        401, 'unauthorized', 'Khoá sai hoặc đã được xoay.', 'Wrong or rotated key.'
    )


def too_large() -> tuple:
    return _failure(413, 'too_large', 'Nội dung gửi lên quá lớn.', 'The request body is too large.')


def _limit_reply(which: str) -> tuple:
    if which == 'conversation':
        return _failure(
            429,
            'rate_limited',
            'Hội thoại này hỏi quá nhanh, thử lại sau ít phút.',
            'This conversation is asking too fast, try again in a few minutes.',
            limit='conversation',
        )
    return _failure(
        429,
        'rate_limited',
        'Tài khoản API đã hết lượt trong giờ này.',
        'The API account has used up its turns for this hour.',
        limit='account',
    )


async def _serve_turn(auth, ip, request_headers, raw_body, turn_id, account=None) -> tuple:
    if account is None:
        account, refusal = gate(auth, ip, request_headers)
        if refusal:
            return refusal
    turn, refusal = parse_body(raw_body)
    if refusal:
        return refusal

    account_id = account['id']
    transport = _REGISTRY.get(account_id)
    bot_cfg = _bound_bot(account_id)
    bot_ready = transport and not transport._stop and bot_cfg and bot_cfg.get('enabled')
    if not bot_ready:
        return _failure(
            403,
            'bot_off',
            'Chưa có bot nào đang bật trên tài khoản API này.',
            'No bot is switched on for this API account.',
        )
    meta = build_meta(account_id, turn)
    problem = ceiling_problem(bot_cfg, meta)
    if problem:
        transport.flag_ceiling(problem)
        return 403, {'ok': False, 'code': 'permission_ceiling', 'error': problem}

    now = time.time()
    _forget_old_replies(now)
    dedupe_key = (account_id, turn['message_id'])
    earlier = _DONE.get(dedupe_key)
    if earlier is not None:
        # Same message id again: share the first request's outcome (shielded, so this caller
        # disconnecting cannot cancel the original turn).
        status, payload = await asyncio.shield(earlier['fut'])
        if status != 200:
            return status, payload
        return 409, dict(payload, duplicate=True)

    limit_hit = rate_check(account, turn['conversation_id'], now)
    if limit_hit:
        return _limit_reply(limit_hit)

    pending = asyncio.get_running_loop().create_future()
    _DONE[dedupe_key] = {'ts': now, 'fut': pending}
    outcome = None
    try:
        outcome = await _ask_bot(transport, turn, meta, account_id, turn_id)
    finally:
        if outcome is None:
            outcome = _internal_error(turn_id)
        pending.set_result(outcome)
        if outcome[0] != 200:
            # Only a successful turn counts as done; after a failure the same id may be retried.
            _DONE.pop(dedupe_key, None)
    return outcome


async def _ask_bot(transport, turn, meta, account_id, turn_id) -> tuple:
    try:
        answer = await asyncio.wait_for(transport.run_turn(turn['text'], meta), TURN_TIMEOUT_S)
    except asyncio.TimeoutError:
        print(f'[chatbot-api {turn_id}] over {TURN_TIMEOUT_S} seconds', file=sys.stderr)
        return _failure(
            504,
            'timeout',
            'Bot trả lời quá lâu, thử lại sau.',
            'The bot took too long, try again later.',
            turn_id=turn_id,
        )
    except Exception as exc:  # noqa: BLE001
        print(f'[chatbot-api {turn_id}] {type(exc).__name__}: {exc}', file=sys.stderr)
        return _turn_failed(turn_id)

    if not isinstance(answer, dict):
        answer = {}
    if answer.get('failed'):
        # The owner has already been alerted and the bot log has the details; the caller only learns
        # that the turn failed.
        print(
            f'[chatbot-api {turn_id}] the bot turn failed (details in the bot log)', file=sys.stderr
        )
        return _turn_failed(turn_id)

    reply = '' if answer.get('im_lang') else str(answer.get('text') or '').strip()
    result = {'ok': True, 'reply': reply, 'turn_id': turn_id, 'silent': not reply}
    if not reply:
        import conversations

        if conversations.che_do(SPEC.id, account_id, meta['chat_id']) == 'human':
            result['handed_over'] = True
    return 200, result


# ---- transport --------------------------------------------------------------------------------


class ApiBot:
    """Speaks the `TelegramBot` transport contract (start / stop / status) without any connection of
    its own. Starting it registers the bot under its account id so `handle_http` can pass turns in.
    It never sees the key: the route resolves the account itself."""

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
        **_ignored,
    ):
        self.answer_fn = answer_fn
        self.giau_trang_thai = bool(giau_trang_thai)
        self.account_id = ''
        self.status = 'off'
        self.last_error = ''
        self.bot_id = ''
        self.bot_username = ''
        self.loi_danh_tinh = ''
        self.doc_moi_tin_nhom = False
        self._task = None
        self._stop = False

    def flag_ceiling(self, problem: str) -> None:
        """Paint the bot card red with `problem` (or back to normal when it is empty)."""
        if problem:
            self.status, self.last_error = 'error', problem
        else:
            self.status, self.last_error = 'polling', ''

    def _recheck(self) -> None:
        self.flag_ceiling(ceiling_problem(_bound_bot(self.account_id)))

    def _leave_registry(self) -> None:
        if _REGISTRY.get(self.account_id) is self:
            _REGISTRY.pop(self.account_id, None)

    async def _stay_registered(self):
        previous = _REGISTRY.get(self.account_id)
        if previous is not None and previous is not self:
            print(f'[chatbot-api] account {self.account_id} moved to a new bot', file=sys.stderr)
        _REGISTRY[self.account_id] = self
        try:
            # Re-read the bot's level every minute so a fixed level clears the red card by itself.
            while not self._stop:
                try:
                    self._recheck()
                except Exception as exc:  # noqa: BLE001 - a bad store read must not unregister us
                    print(
                        f'[chatbot-api] permission check failed: {type(exc).__name__}: {exc}',
                        file=sys.stderr,
                    )
                await asyncio.sleep(60)
        finally:
            self._leave_registry()

    def start(self):
        self._stop = False
        self.status = 'polling'
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._stay_registered())

    def stop(self):
        self._stop = True
        self.status = 'stopped'
        self._leave_registry()
        task, self._task = self._task, None
        if task:
            task.cancel()

    async def run_turn(self, text: str, meta: dict):
        return await self.answer_fn(text, meta, None)

    async def send_text(self, chat, text):
        reason = localefmt.chu(
            'Kênh API nội bộ không gửi tin ra ngoài.', 'The internal API channel sends nothing out.'
        )
        return False, reason


Transport = ApiBot
