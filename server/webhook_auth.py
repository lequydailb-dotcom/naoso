"""Who may post to a webhook, and how each provider's signature is checked (webhook platform M4).

Spec §10 puts two locks in front of storage, checked in this order:

1. The Naota token, sent as `Authorization: Bearer <token>` or in a header the owner picks
   (`X-Naota-Token` unless changed). `?token=` in the query string still works, but only for hooks
   created back when senders were set up that way; the dashboard warns that a token in a URL lands
   in access logs. Naota keeps only the SHA-256 of a token.
2. A provider profile (`verify`), checked against the RAW body:

    {"provider": "stripe",  "secret": ref}       Stripe-Signature t=..,v1=.. (any v1 may match, 5 min window)
    {"provider": "github",  "secret": ref}       X-Hub-Signature-256: sha256=<hex>; id from X-GitHub-Delivery
    {"provider": "shopify", "secret": ref}       X-Shopify-Hmac-Sha256: <base64>; id X-Shopify-Event-Id or Webhook-Id
    {"provider": "systeme_io", "secret": ref}    X-Webhook-Signature, see SYSTEME_IO (NOT production verified)
    {"provider": "hmac_sha256", "secret": ref, "header": "X-Signature", "encoding": "hex"|"base64", "prefix": "",
     "timestamp_header": "", "tolerance_s": 300}  for any sender that signs the raw body
    {"provider": "none"}                          the Naota token alone (the default)

   The algorithm, header and secret always come from the hook, never from the payload. Rotating a
   signing secret leaves a bounded overlap: the old secret is still accepted until
   `previous_until` (spec §10: two keys, finite overlap), and the event records which key matched
   (`current` or `previous`) and when.

POSCake: this code does NOT know its webhook contract (signature header, event names, payload) and
does not guess it. Use `none` (the Naota token), or `hmac_sha256` once the contract has been
confirmed on a real POSCake account; see docs/webhook-platform/poscake-migration.md.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import secrets as _rand
import time
from typing import Any, Optional
from urllib.parse import parse_qs

PROVIDERS = ('none', 'hmac_sha256', 'stripe', 'github', 'shopify', 'systeme_io')
# `spec`: written from the provider's published documentation and checked against its documented
# example or scheme. `unverified`: the documented scheme could not be checked from here (docs host
# unreachable, no real delivery). None of them is "production verified" yet; that takes a real
# delivery from the provider (the staging pack).
ADAPTER_STATUS = {
    'none': 'spec',
    'hmac_sha256': 'spec',
    'stripe': 'spec',
    'github': 'spec',
    'shopify': 'spec',
    'systeme_io': 'unverified',
}
STRIPE_TOLERANCE_S = 300
OVERLAP_DEFAULT_H = 24
OVERLAP_MAX_H = 168
DEFAULT_TOKEN_HEADER = 'x-naota-token'
# Systeme.io (spec §10, [S5]) signs with HMAC-SHA256 hex in `X-Webhook-Signature`, over the JSON as
# Systeme normalises it (Unicode and slash escaping). Deliveries are deduplicated on
# `X-Webhook-Message-Id`, which stays the same across retries (never on the attempt id). The exact
# normalisation could not be read from developer.systeme.io here, so the raw body and both PHP
# json_encode forms (default escaping, and JSON_UNESCAPED_UNICODE|JSON_UNESCAPED_SLASHES) are
# accepted and the matching one is recorded. The staging run will settle it; until then the
# adapter stays `unverified`.
SYSTEME_IO = {
    'sig': 'x-webhook-signature',
    'event': 'x-webhook-event',
    'id': 'x-webhook-message-id',
}
SYSTEME_FORMS = ('raw', 'php_default', 'php_unescaped')
# Request headers that may be kept with an event (spec §4.1): never credentials or signatures.
STORED_HEADERS = (
    'content-type',
    'user-agent',
    'x-github-event',
    'x-github-delivery',
    'x-github-hook-id',
    'x-shopify-topic',
    'x-shopify-webhook-id',
    'x-shopify-event-id',
    'x-shopify-triggered-at',
    'x-shopify-shop-domain',
    'x-shopify-api-version',
    'x-webhook-event',
    'x-webhook-message-id',
    'x-webhook-attempt-id',
    'x-request-id',
    'idempotency-key',
)
# Headers that already carry something else, so they can never hold the Naota token.
_RESERVED_HEADERS = ('authorization', 'cookie', 'content-length', 'host', 'x-forwarded-for')
_SECRET_MIN, _SECRET_MAX = 8, 500
_CONTACT_FIELD_SLUGS = ('first_name', 'surname', 'last_name', 'phone_number')
_CONTACT_PLAIN_KEYS = ('first_name', 'last_name', 'phone', 'phone_number')
_CONTACT_PATHS = (('data', 'contact'), ('contact',), ('data', 'customer'), ('customer',), ('data',))


class VerifyError(ValueError):
    """The verify config itself is wrong (reported when the hook is saved)."""


def _is_header_name(text: str) -> bool:
    return len(text) <= 64 and all(ch.isalnum() or ch == '-' for ch in text)


# ---------------------------------------------------------------- the Naota token


def hash_token(token: str) -> str:
    return hashlib.sha256(str(token or '').encode('utf-8')).hexdigest()


def new_token() -> str:
    return _rand.token_urlsafe(24)


def token_header_name(name: Any) -> str:
    """The owner's token header, checked: letters, digits and '-', and no header used for anything else."""
    wanted = str(name or '').strip().lower()
    if not wanted:
        return DEFAULT_TOKEN_HEADER
    # A header Naota stores with the event (or keys deliveries on) would copy the token into the
    # event log and exports.
    if not _is_header_name(wanted) or wanted in _RESERVED_HEADERS or wanted in STORED_HEADERS:
        raise VerifyError(
            'the token header is a plain header name (letters, digits and -) that Naota does not '
            'store or use for anything else'
        )
    return wanted


def _header_value(headers: Any, name: str) -> str:
    return str(headers.get(name) or '').strip()


def token_from_request(
    headers: Any, query: str, header: str = DEFAULT_TOKEN_HEADER, allow_query: bool = True
) -> str:
    """The token from Bearer (which keeps it out of access logs), then the hook's header, then ?token= if allowed."""
    authorization = str(headers.get('authorization') or '')
    if authorization[:7].lower() == 'bearer ':
        return authorization[7:].strip()
    found = _header_value(headers, header or DEFAULT_TOKEN_HEADER)
    if not found and header != DEFAULT_TOKEN_HEADER:
        found = _header_value(headers, DEFAULT_TOKEN_HEADER)
    if found:
        return found
    if not allow_query:
        return ''
    values = parse_qs(query or '').get('token') or []
    return str(values[0]).strip() if values else ''


def token_ok(stored_hash: str, token: str) -> bool:
    return bool(token) and hmac.compare_digest(str(stored_hash or ''), hash_token(token))


def stored_headers(headers: Any) -> dict:
    kept = {}
    for name in STORED_HEADERS:
        try:
            value = headers.get(name)
        except Exception:
            value = None
        if value:
            kept[name] = str(value)[:300]
    return kept


# ---------------------------------------------------------------- provider profiles


def _is_secret_ref(value: Any) -> bool:
    return isinstance(value, dict) and '$secret' in value


def _is_plain_secret(value: Any) -> bool:
    return isinstance(value, str) and _SECRET_MIN <= len(value) <= _SECRET_MAX


def _overlap_hours(cfg: dict) -> int:
    try:
        hours = int(cfg.get('overlap_h') or OVERLAP_DEFAULT_H)
    except (TypeError, ValueError):
        raise VerifyError('overlap_h must be hours')
    if not 1 <= hours <= OVERLAP_MAX_H:
        raise VerifyError(f'overlap_h from 1 to {OVERLAP_MAX_H} hours')
    return hours


def _previous_until(cfg: dict) -> float:
    """When the old secret stops working, capped at the longest overlap from now (spec §10)."""
    try:
        until = float(cfg.get('previous_until') or 0)
    except (TypeError, ValueError):
        raise VerifyError('previous_until must be a time')
    if not math.isfinite(until):
        raise VerifyError('previous_until must be a time')
    # Whatever was stored, the overlap never runs past the longest one counted from now.
    return min(until, time.time() + OVERLAP_MAX_H * 3600)


def _generic_hmac_options(cfg: dict) -> dict:
    header = str(cfg.get('header') or '').strip()
    if not header or not _is_header_name(header):
        raise VerifyError('hmac_sha256 needs the signature header name')
    encoding = str(cfg.get('encoding') or 'hex')
    if encoding not in ('hex', 'base64'):
        raise VerifyError('encoding is hex or base64')
    options = {
        'header': header.lower(),
        'encoding': encoding,
        'prefix': str(cfg.get('prefix') or '')[:20],
    }
    stamp_header = str(cfg.get('timestamp_header') or '').strip().lower()
    if stamp_header:
        try:
            tolerance = int(cfg.get('tolerance_s') or 300)
        except (TypeError, ValueError):
            raise VerifyError('tolerance_s must be seconds')
        options['timestamp_header'] = stamp_header
        options['tolerance_s'] = max(30, min(tolerance, 3600))
    return options


def validate(cfg: Any) -> dict:
    """The normalised config, or VerifyError. Secrets stay as given (a string or a {"$secret"} ref)."""
    if cfg in (None, '', {}):
        return {}
    if not isinstance(cfg, dict):
        raise VerifyError('verify must be an object')
    provider = str(cfg.get('provider') or 'none')
    if provider == 'poscake':
        raise VerifyError(
            "POSCake's webhook signature is not known yet: use provider none (the Naota token) or "
            "hmac_sha256 once POSCake's contract is confirmed"
        )
    if provider not in PROVIDERS:
        raise VerifyError(f"provider is one of {', '.join(PROVIDERS)}")
    if provider == 'none':
        return {'provider': 'none'}
    secret = cfg.get('secret')
    if not (_is_plain_secret(secret) or _is_secret_ref(secret)):
        raise VerifyError("verify needs the provider's signing secret (8 to 500 characters)")
    result = {'provider': provider, 'secret': secret, 'overlap_h': _overlap_hours(cfg)}
    previous = cfg.get('previous_secret')
    if previous is not None:
        if not (_is_secret_ref(previous) or _is_plain_secret(previous)):
            raise VerifyError('previous_secret is set by Naota when the secret changes')
        result['previous_secret'] = previous
        result['previous_until'] = _previous_until(cfg)
    if provider == 'hmac_sha256':
        result.update(_generic_hmac_options(cfg))
    return result


# ---------------------------------------------------------------- signature checks


def _read_header(headers: Any, name: str) -> str:
    """A request header as text ('' when missing or when the headers object misbehaves)."""
    try:
        return str(headers.get(name) or headers.get(name.lower()) or '')
    except Exception:
        return ''


def _same(expected: str, received: str) -> bool:
    """Constant-time text comparison."""
    return hmac.compare_digest(
        expected.encode('utf-8', 'replace'), received.encode('utf-8', 'replace')
    )


def _sign(key: bytes, message: bytes) -> bytes:
    return hmac.new(key, message, hashlib.sha256).digest()


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


class _RawNumber(str):
    """A JSON number kept as the exact text received, so writing it back changes nothing."""


class _OrderedObject:
    """A decoded JSON object as its (key, value) pairs, in the order they arrived."""

    __slots__ = ('pairs',)

    def __init__(self, pairs):
        self.pairs = pairs


def _php_text(value: str, unescaped: bool) -> str:
    if unescaped:
        # UTF-8 and slashes stay as they are, but U+2028/U+2029 are still escaped, as PHP 7.1+
        # does without JSON_UNESCAPED_LINE_TERMINATORS.
        encoded = json.dumps(value, ensure_ascii=False)
        return encoded.replace('\u2028', '\\u2028').replace('\u2029', '\\u2029')
    return json.dumps(value, ensure_ascii=True).replace('/', '\\/')


def _php_json(value: Any, unescaped: bool) -> str:
    """PHP json_encode of a decoded document: compact, key order kept, `\\/` and `\\uXXXX` by default,
    or with JSON_UNESCAPED_SLASHES|JSON_UNESCAPED_UNICODE when `unescaped`."""
    # _RawNumber is a str, so it has to be recognised before plain strings.
    if isinstance(value, _RawNumber):
        return str(value)
    if value is None or isinstance(value, bool):
        return {True: 'true', False: 'false', None: 'null'}[value]
    if isinstance(value, str):
        return _php_text(value, unescaped)
    if isinstance(value, _OrderedObject):
        members = (
            _php_json(key, unescaped) + ':' + _php_json(item, unescaped)
            for key, item in value.pairs
        )
        return '{' + ','.join(members) + '}'
    if isinstance(value, list):
        return '[' + ','.join(_php_json(item, unescaped) for item in value) + ']'
    return json.dumps(value)


def systeme_forms(body: bytes) -> dict:
    """{form name: bytes} for each body form a Systeme.io signature may cover (see SYSTEME_IO)."""
    forms = {'raw': bytes(body or b'')}
    try:
        document = json.loads(
            bytes(body).decode('utf-8'),
            object_pairs_hook=_OrderedObject,
            parse_float=_RawNumber,
            parse_int=_RawNumber,
            parse_constant=_RawNumber,
        )
    except (ValueError, UnicodeDecodeError, RecursionError):
        return forms
    try:
        forms['php_default'] = _php_json(document, False).encode('utf-8')
        forms['php_unescaped'] = _php_json(document, True).encode('utf-8')
    except RecursionError:
        pass
    return forms


def _check_stripe(cfg: dict, key: bytes, headers: Any, body: bytes, now: float) -> tuple:
    fields: dict = {}
    for item in _read_header(headers, 'stripe-signature').split(','):
        name, _, value = item.strip().partition('=')
        fields.setdefault(name, []).append(value)
    stamp = (fields.get('t') or [''])[0]
    if not stamp.isdigit():
        return False, 'Stripe-Signature missing or malformed', ''
    if abs(now - int(stamp)) > STRIPE_TOLERANCE_S:
        return False, 'Stripe signature too old (replay window)', ''
    expected = _sign(key, stamp.encode() + b'.' + body).hex()
    matched = any(_same(expected, candidate) for candidate in fields.get('v1', []))
    return matched, 'Stripe signature does not match', 'v1'


def _check_github(cfg: dict, key: bytes, headers: Any, body: bytes, now: float) -> tuple:
    received = _read_header(headers, 'x-hub-signature-256')
    expected = 'sha256=' + _sign(key, body).hex()
    return bool(received) and _same(expected, received), 'GitHub signature does not match', 'sha256'


def _check_shopify(cfg: dict, key: bytes, headers: Any, body: bytes, now: float) -> tuple:
    received = _read_header(headers, 'x-shopify-hmac-sha256')
    expected = _b64(_sign(key, body))
    return (
        bool(received) and _same(expected, received),
        'Shopify signature does not match',
        'base64',
    )


def _check_systeme(cfg: dict, key: bytes, headers: Any, body: bytes, now: float) -> tuple:
    received = _read_header(headers, SYSTEME_IO['sig']).strip().lower()
    if not received:
        return False, 'Systeme.io signature header missing', ''
    for form, data in systeme_forms(body).items():
        if _same(_sign(key, data).hex(), received):
            return True, '', form
    return False, 'Systeme.io signature does not match', ''


def _check_generic(cfg: dict, key: bytes, headers: Any, body: bytes, now: float) -> tuple:
    message = body
    stamp_header = cfg.get('timestamp_header')
    if stamp_header:
        stamp = _read_header(headers, stamp_header).strip()
        # the tolerance is read only once the stamp is known to be digits
        if not stamp.isdigit() or abs(now - int(stamp)) > int(cfg.get('tolerance_s') or 300):
            return False, 'signature timestamp missing or outside the replay window', ''
        message = stamp.encode() + b'.' + body
    encoding = cfg.get('encoding', 'hex')
    digest = _sign(key, message)
    expected = cfg.get('prefix', '') + (digest.hex() if encoding == 'hex' else _b64(digest))
    received = _read_header(headers, cfg['header']).strip()
    if encoding == 'hex':
        # hex compares case-insensitively; base64 does not
        expected, received = expected.lower(), received.lower()
    return bool(received) and _same(expected, received), 'signature does not match', encoding


_CHECKS = {
    'stripe': _check_stripe,
    'github': _check_github,
    'shopify': _check_shopify,
    'systeme_io': _check_systeme,
    'hmac_sha256': _check_generic,
}


def _check(prov: str, cfg: dict, key: bytes, headers: Any, body: bytes, now: float) -> tuple:
    """(ok, reason, scheme) for one secret."""
    checker = _CHECKS.get(prov)
    if checker is None:
        return False, 'unknown provider', ''
    return checker(cfg, key, headers, body, now)


def verify(
    cfg: dict,
    secret: Any,
    headers: Any,
    body: bytes,
    now: Optional[float] = None,
    previous: str = '',
) -> tuple:
    """(ok, reason), the older shape; verify_ex also says which key matched. Never raises."""
    ok, reason, _key_version, _scheme = verify_ex(cfg, secret, headers, body, now, previous)
    return ok, reason


def verify_ex(
    cfg: dict,
    secret: Any,
    headers: Any,
    body: bytes,
    now: Optional[float] = None,
    previous: str = '',
) -> tuple:
    """(ok, reason, key_version, scheme).

    `secret` is the resolved current secret and `previous` the resolved old one, which is tried
    only until `previous_until` (the bounded overlap after a rotation).
    """
    provider = (cfg or {}).get('provider') or 'none'
    if provider == 'none':
        return True, '', '', ''
    moment = time.time() if now is None else now
    raw = bytes(body or b'')
    candidates = []
    if secret:
        candidates.append(('current', str(secret)))
    if previous and float(cfg.get('previous_until') or 0) > moment:
        candidates.append(('previous', str(previous)))
    if not candidates:
        return False, 'signing secret not available', '', ''
    reason = ''
    for version, value in candidates:
        try:
            ok, reason, scheme = _check(provider, cfg, value.encode('utf-8'), headers, raw, moment)
        except Exception as err:
            return False, f'signature check failed: {type(err).__name__}', '', ''
        if ok:
            return True, '', version, scheme
    return False, reason, '', ''


# ---------------------------------------------------------------- the event itself


def normalize(provider: str, headers: Any, doc: Any) -> dict:
    """{provider, type, id, occurred_at} read from the provider's own shape ('' where it says nothing)."""
    data = doc if isinstance(doc, dict) else {}
    event = {'provider': provider or 'none', 'type': '', 'id': '', 'occurred_at': ''}
    if provider == 'stripe':
        event['type'] = str(data.get('type') or '')
        event['id'] = str(data.get('id') or '')
        event['occurred_at'] = str(data.get('created') or '')
    elif provider == 'github':
        action = data.get('action')
        suffix = ('.' + str(data['action'])) if action else ''
        event['type'] = _read_header(headers, 'x-github-event') + suffix
        event['id'] = _read_header(headers, 'x-github-delivery')
    elif provider == 'shopify':
        event['type'] = _read_header(headers, 'x-shopify-topic')
        event['id'] = _read_header(headers, 'x-shopify-event-id') or _read_header(
            headers, 'x-shopify-webhook-id'
        )
        event['occurred_at'] = _read_header(headers, 'x-shopify-triggered-at')
    elif provider == 'systeme_io':
        kind = _read_header(headers, SYSTEME_IO['event']) or str(
            data.get('type') or data.get('event') or ''
        )
        event['type'] = kind.strip().lower().replace('_', '.')
        event['id'] = _read_header(headers, SYSTEME_IO['id'])
        event['occurred_at'] = str(data.get('created_at') or data.get('createdAt') or '')
        contact = _systeme_contact(data)
        if contact:
            event['contact'] = contact
    return event


TRACE_EVENT_KEYS = ('provider', 'type', 'id', 'occurred_at', 'signed_form')


def trace_event(ev: Optional[dict]) -> dict:
    """The part of a normalised event that may be STORED in the trace (spec §5: no customer data).

    Only ids and the type; the contact block is rebuilt from the body each time the event runs
    (`run_event`).
    """
    if not isinstance(ev, dict):
        return {}
    return {key: ev[key] for key in TRACE_EVENT_KEYS if key in ev}


def run_event(ev: Optional[dict], doc: Any) -> dict:
    """The event as rules and templates see it (`_event`): the stored part, plus for Systeme.io the
    contact block read from the body again (it never goes into the trace)."""
    event = dict(ev or {})
    needs_contact = event.get('provider') == 'systeme_io' and 'contact' not in event
    if needs_contact and isinstance(doc, dict):
        contact = _systeme_contact(doc)
        if contact:
            event['contact'] = contact
    return event


def _dig(data: Any, path: tuple) -> Any:
    node = data
    for key in path:
        node = node.get(key) if isinstance(node, dict) else None
    return node


def _systeme_contact(d: dict) -> dict:
    """Best effort, since public examples put the contact under different keys (data.contact,
    contact, data.customer...). Only plain fields are taken."""
    for path in _CONTACT_PATHS:
        node = _dig(d, path)
        if not isinstance(node, dict) or not (node.get('email') or node.get('fields')):
            continue
        contact = {'email': str(node.get('email') or '')}
        fields = node.get('fields')
        if isinstance(fields, list):  # [{"slug": "first_name", "value": "Lan"}, ...]
            for field in fields[:30]:
                if isinstance(field, dict) and field.get('slug') in _CONTACT_FIELD_SLUGS:
                    contact[str(field['slug'])] = str(field.get('value') or '')
        for key in _CONTACT_PLAIN_KEYS:
            if isinstance(node.get(key), (str, int)):
                contact[key] = str(node[key])
        return contact
    return {}


def idem_key(provider: str, headers: Any, doc: Any) -> str:
    """The provider's own message id (the same on each of its retries), or '' when it has none."""
    if provider in ('none', 'hmac_sha256', ''):
        return ''
    message_id = normalize(provider, headers, doc).get('id')
    return f'{provider}:{message_id}'[:200] if message_id else ''
