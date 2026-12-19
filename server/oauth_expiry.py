"""Warn the owner ahead of time when a sign-in Naota cannot renew is about to end.

Most OAuth connections hold a refresh token and keep themselves signed in. A few do not: the
Facebook Pages and Meta Ads connections carry a token of about 60 days that Meta will re-exchange
only while it is still valid, and often for the same end date. Once it lapsed the Page tools simply
failed with "Session has expired", weeks after anyone had looked.

`connect_health.check_one` (the health sweep every few minutes, plus the Check button) calls
`review` for each signed-in OAuth connection. Inside REMIND_DAYS of the end it first tries, at most
once a day, to move the date out (`oauth_mcp.try_extend`); if the date is still inside the window
it files ONE bell notice per connection and end date (both are in the dedup key) with the step to
reconnect. Reconnecting yields a new end date, so a later window rings again; nothing else does.
No token ever goes into a message."""

import asyncio
import sys
import time

import localefmt

REMIND_DAYS: int = 7
DAY: int = 24 * 3600
_DATE_FORMAT = '%d/%m/%Y'

# conn_id -> when an extend was last attempted. Memory only: after a restart it may try once more,
# which does no harm.
_last_try: dict = {}
# Dedup keys already filed. The inbox drops old read items, so it alone would let them ring again.
_filed: set = set()


def dedup_key(conn_id: str, expires_at: float) -> str:
    """One key per connection and end DAY: an end date that shifts by seconds never rings twice."""
    end_day = int(float(expires_at) // DAY)
    return f'oauth-expiry:{conn_id}:{end_day}'


def _clock(now: float | None) -> float:
    return time.time() if now is None else now


def days_left(expires_at: float, now: float | None = None) -> float:
    remaining = float(expires_at or 0) - _clock(now)
    return remaining / DAY


def _fixed_end(info) -> float:
    """End time of a sign-in that cannot renew itself; 0 for anything else."""
    if not info or info.get('renewable'):
        return 0
    return info.get('expires_at') or 0


def due(info: dict, now: float | None = None) -> bool:
    """True for a non-renewable sign-in that ends within REMIND_DAYS, or has already ended."""
    end = _fixed_end(info)
    return bool(end) and days_left(end, now) <= REMIND_DAYS


def card_fields(info: dict, now: float | None = None) -> dict:
    """For the Connections card: the end date of a sign-in Naota cannot renew, and if it is near."""
    end = _fixed_end(info)
    if not end:
        return {}
    return {'expires_at': float(end), 'expires_soon': due(info, now)}


def _calendar_day(when: float) -> str:
    return time.strftime(_DATE_FORMAT, time.localtime(when))


def _whole_days(left: float) -> int:
    """Days left rounded up, never below one."""
    return max(1, int(left + 0.999))


def card_note(expires_at: float, soon: bool, now: float | None = None) -> str:
    """A short line for the card's tooltip: the end date, or when close the days left and the step."""
    day = _calendar_day(float(expires_at))
    left = days_left(expires_at, now) if soon else None
    if left is None:
        return localefmt.chu(f'Đăng nhập dùng được tới {day}', f'Signed in until {day}')
    if left > 0:
        count = _whole_days(left)
        return localefmt.chu(
            f'Đăng nhập hết hạn sau {count} ngày ({day}), bấm Kết nối lại',
            f'Sign-in expires in {count} days ({day}), click Reconnect',
        )
    return localefmt.chu(
        f'Đăng nhập đã hết hạn ({day}), bấm Kết nối lại',
        f'Sign-in expired ({day}), click Reconnect',
    )


def _expired_notice(name: str, day: str) -> tuple:
    heading = localefmt.chu(f'Đăng nhập {name} đã hết hạn', f'{name} sign-in has expired')
    text = localefmt.chu(
        f'Phiên đăng nhập của {name} đã hết hạn ngày {day}, các công cụ dùng kết nối này sẽ '
        'báo lỗi. Mở trang Kết nối, bấm Kết nối lại trên thẻ này để đăng nhập lại.',
        f'The {name} sign-in expired on {day}, so the tools that use this connection will fail. '
        'Open the Connections page and click Reconnect on its card to sign in again.',
    )
    return heading, text


def _expiring_notice(name: str, day: str, count: int) -> tuple:
    heading = localefmt.chu(f'Đăng nhập {name} sắp hết hạn', f'{name} sign-in expires soon')
    text = localefmt.chu(
        f'Phiên đăng nhập của {name} sẽ hết hạn sau {count} ngày ({day}) và Naota không tự gia '
        'hạn được. Mở trang Kết nối, bấm Kết nối lại trên thẻ này trước ngày đó để không bị '
        'gián đoạn.',
        f'The {name} sign-in expires in {count} days ({day}) and Naota cannot renew it on its '
        'own. Open the Connections page and click Reconnect on its card before then to avoid a '
        'gap.',
    )
    return heading, text


def notice_text(label: str, expires_at: float, now: float | None = None) -> tuple:
    """(title, body) of the bell notice in the interface language: an account name and a date, nothing else."""
    remaining = days_left(expires_at, now)
    day = _calendar_day(expires_at)
    name = str(label or '').strip() or localefmt.chu('một kết nối', 'a connection')
    if remaining > 0:
        return _expiring_notice(name, day, _whole_days(remaining))
    return _expired_notice(name, day)


async def _file_notice(inbox, label: str, end: float, at: float, key: str) -> None:
    if inbox is None:
        import inbox
    title, body = notice_text(label, end, at)
    await asyncio.to_thread(
        inbox.add,
        body,
        kind='system',
        source='connections',
        level='important',
        title=title,
        dedup=key,
    )
    _filed.add(key)


async def review(
    conn_id: str, label: str, oauth_mcp, *, inbox=None, now: float | None = None
) -> dict:
    """Look at one signed-in OAuth connection, maybe extend it, maybe file the reminder, and hand
    back the card fields. Never raises."""
    try:
        # Read the token store off the event loop, as the rest of the health check does.
        state = await asyncio.to_thread(oauth_mcp.expiry_info, conn_id)
        at = _clock(now)
        if due(state, at) and at - _last_try.get(conn_id, 0) >= DAY:
            _last_try[conn_id] = at
            state = await oauth_mcp.try_extend(conn_id) or state
        end = state.get('expires_at')
        key = dedup_key(conn_id, end) if end else ''
        if due(state, at) and key not in _filed:
            await _file_notice(inbox, label, end, at, key)
        return card_fields(state, at)
    except Exception as exc:  # noqa: BLE001 - a reminder must never break the health check it rides on
        print(f'[oauth expiry] {type(exc).__name__}: {exc}', file=sys.stderr)
        return {}
