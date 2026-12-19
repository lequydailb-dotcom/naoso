"""Find a customer in the bot inbox by phone number, asking Zalo when the inbox has not seen it.

The owner wanted the inbox search box to find people by phone ("Zalo người ta có sđt là tìm đc"). A
Zalo chat never carries the other side's phone number, so the inbox had nothing to match against.
Zalo itself can tell whose account a number is (the same search as typing a number into the Zalo
app), and its answer is a user id, which is exactly the id of that person's private chat here.

When the search box holds a complete Vietnamese mobile number that no inbox customer has yet, the
inbox route calls `lookup()`. For every connected personal Zalo account (or just the one the inbox
is filtered to) it runs `friend find <84xxxxxxxxx>` in that account's session, saves the number on
the matching customer (`conversations.gan_sdt_khach`) and reports who owns the number, so the inbox
can say "this is X's Zalo, no chat yet" for someone who never wrote.

What keeps it cheap and quiet:
  - Every answer is remembered in the inbox store (`sync_state`): a found number for `POS_TTL`,
    "no Zalo account" for `NEG_TTL`, any other failure for `ERR_TTL`, so retyping a number never
    asks Zalo twice.
  - Zalo caps how many numbers one account may look up a day, so live lookups are limited to
    `MAX_LIVE_PER_HOUR` for the whole server; past that the inbox says so instead of asking.
  - Only one lookup per account and number runs at a time; a second search for it waits.
  - Only an explicit full number triggers it: `conversations.chuan_hoa_sdt` rejects a number that
    is still being typed."""

from __future__ import annotations

import asyncio
import contextlib
import json
from time import time as _clock
from typing import Any

import conversations
import localefmt
import zalo_cli

# A number found on Zalo: owners rarely change, so it is checked again monthly.
POS_TTL = 30 * 86400
# "No Zalo account for this number": people sign up, so it is checked again daily.
NEG_TTL = 86400
# Any other failure (rate limit, session down): Zalo is not hammered while the owner retypes.
ERR_TTL = 600
# Seconds allowed for one CLI call.
CLI_TIMEOUT = 20
# Live Zalo lookups per hour, all accounts together.
MAX_LIVE_PER_HOUR = 20
# What naota-zalo `friend find` prints when Zalo has no account for the number.
_NOT_FOUND = 'No Zalo user found'
_NAME_FIELDS = ('display_name', 'displayName', 'zalo_name', 'zaloName')
_HOUR = 3600
_MISSING = object()

_live: list[float] = []
_IN_FLIGHT: dict[str, asyncio.Future] = {}


def _state_key(conn_id: str, phone: str) -> str:
    return f'zalo_phone:{conn_id}:{phone}'


def _cached(conn_id: str, phone: str, now: float) -> dict | None:
    """The remembered answer for this account and number, or None when absent or expired."""
    stored = conversations.doc_trang_thai(_state_key(conn_id, phone))
    answer = _MISSING
    if stored:
        with contextlib.suppress(ValueError):
            answer = json.loads(stored)
    stale = answer is _MISSING or now - float(answer.get('ts') or 0) > _lifetime(answer)
    return None if stale else answer


def _lifetime(answer: dict) -> int:
    """How long a remembered answer stays valid, by its kind."""
    if answer.get('uid'):
        return POS_TTL
    return ERR_TTL if answer.get('error') else NEG_TTL


def parse_find(data: Any) -> tuple[str, str]:
    """`(uid, name)` from `friend find --json` output: the user object itself or `{data: {...}}`."""
    user = data if isinstance(data, dict) else {}
    nested = user.get('data')
    if not user.get('uid') and isinstance(nested, dict):
        user = nested
    names = (str(user.get(field) or '').strip() for field in _NAME_FIELDS)
    return str(user.get('uid') or '').strip(), next((name for name in names if name), '')


def _spend_lookup(now: float) -> bool:
    """Count one live lookup, or return False when the hourly cap is already reached."""
    _live[:] = [stamp for stamp in _live if now - stamp < _HOUR]
    if len(_live) < MAX_LIVE_PER_HOUR:
        _live.append(now)
        return True
    return False


def _no_session_error() -> dict:
    message = localefmt.chu(
        'kết nối Zalo này chưa có thư mục phiên', 'this Zalo connection has no session folder'
    )
    return {'error': message}


def _capped_error() -> dict:
    message = localefmt.chu(
        'đã tra nhiều số trong một giờ qua, Zalo giới hạn số lần tra mỗi ngày. Thử lại sau',
        'many numbers were looked up in the last hour and Zalo caps lookups per day. '
        'Try again later',
    )
    return {'error': message}


def _answer_from(ok: bool, data: Any, err: Any) -> dict:
    """{uid, name} for a found account, {} when Zalo has none, {error} for anything else."""
    if not ok:
        reason = str(err or '')
        return {} if _NOT_FOUND in reason else {'error': reason[:200]}
    user_id, display = parse_find(data)
    return {'uid': user_id, 'name': display} if user_id else {}


async def _ask_zalo(conn: dict, phone: str, now: float) -> dict:
    """Ask Zalo once and remember the answer: `{uid, name}`, `{}` (no account) or `{error}`."""
    session_home = zalo_cli.home_of(conn)
    if not session_home:
        return _no_session_error()
    if not _spend_lookup(now):
        # Deliberately not remembered: the cap lifts within the hour and then a real answer is due.
        return _capped_error()
    outcome = await zalo_cli.run_cli(
        {'home': session_home},
        ['friend', 'find'],
        [conversations.sdt_84(phone)],
        timeout=CLI_TIMEOUT,
    )
    answer = _answer_from(*outcome)
    record = json.dumps({**answer, 'ts': now}, ensure_ascii=False)
    conversations.ghi_trang_thai(_state_key(str(conn.get('id') or ''), phone), record)
    return answer


def _shared_ask(conn: dict, conn_id: str, phone: str, now: float) -> asyncio.Future:
    """The running lookup for this account and number, started when there is none."""
    key = _state_key(conn_id, phone)
    task = _IN_FLIGHT.get(key)
    if task is None:
        task = _IN_FLIGHT[key] = asyncio.ensure_future(_ask_zalo(conn, phone, now))
        task.add_done_callback(lambda _done, key=key: _IN_FLIGHT.pop(key, None))
    return task


async def _lookup_account(conn: dict, phone: str, now: float) -> dict:
    import zalo_personal_channel as personal

    conn_id = str(conn.get('id') or '')
    answer = _cached(conn_id, phone, now)
    from_cache = answer is not None
    if not from_cache:
        answer = await asyncio.shield(_shared_ask(conn, conn_id, phone, now))
    uid = answer.get('uid') or ''
    if uid:
        conversations.gan_sdt_khach(personal.KENH, conn_id, uid, phone, answer.get('name') or '')
    return {
        'account_id': f'{personal.KENH}:{conn_id}',
        'account_label': conn.get('label') or 'Zalo',
        'uid': uid,
        'name': answer.get('name') or '',
        'error': answer.get('error') or '',
        'cached': from_cache,
    }


async def lookup(phone: str, account_id: str = '', now: float | None = None) -> dict:
    """Who owns `phone` on each connected personal Zalo account."""
    # `account_id` (the inbox filter, `zalo_personal:<id>`) narrows it to one account; a filter on
    # another channel means no Zalo account is asked. Returns
    # `{"phone": "0912345678", "results": [{account_id, account_label, uid, name, error, cached}]}`
    # with empty `results` when the text is not a full number or no personal Zalo is connected.
    import zalo_personal_channel as personal

    number = conversations.chuan_hoa_sdt(phone)
    if not number:
        return {'phone': '', 'results': []}
    accounts = personal._ket_noi()
    if account_id:
        accounts = [acc for acc in accounts if f"{personal.KENH}:{acc.get('id')}" == account_id]
    moment = _clock() if now is None else now
    found = (
        await asyncio.gather(*(_lookup_account(acc, number, moment) for acc in accounts))
        if accounts
        else []
    )
    return {'phone': number, 'results': list(found)}
