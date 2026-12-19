"""Owner locale: clock zone, currency and number style, deliberately separate from UI language.

People mix the two up, but they vary on their own. An owner may read every screen in English
while living in Vietnam, on UTC+7, paying in VND; binding locale to language would make them
choose between text they can read and clock times that are right. This module also replaced
about a dozen copies of a hard-coded UTC+7 offset spread through the server.

Keep the file name. Server modules are imported flat (`import config`), so calling this
`locale.py` would hide the standard library `locale` from every module that imports it.
"""

from __future__ import annotations

import contextlib
import contextvars
import zoneinfo
from datetime import datetime, timedelta, timezone, tzinfo

import config as cfgmod
import lang_registry

DEFAULT_ZONE_NAME = 'Asia/Ho_Chi_Minh'
# Used when no zone is set or it cannot be loaded. Vietnam has no daylight saving time, so a
# fixed +07:00 offset is exact and needs no tz database on the host.
FALLBACK_ZONE = timezone(timedelta(hours=7))

# Zones already built, keyed by name. Building one reads tz data from disk, and `now()` is called
# on every chat turn.
_CACHE: dict[str, tzinfo] = {}

# UI language of the device behind the current request, taken from the `naota_lang` cookie by a
# middleware in main.py. Settings keep a single machine-wide `ui_lang`, while each browser may
# want its own. Outside a request (Telegram, background jobs) it stays empty.
_UI_YEU_CAU: contextvars.ContextVar = contextvars.ContextVar('naota_ui_lang', default='')

# code -> (symbol, symbol after the amount, digits after the point). Only the currencies Naota
# really deals in; any other code is written after a two-decimal amount, plain but never wrong.
_MONEY_STYLES = {
    'VND': ('đ', True, 0),
    'USD': ('$', False, 2),
    'EUR': ('€', False, 2),
}


def _load_zone(zone_name: str) -> tzinfo | None:
    """Build the IANA zone, or give None when the name or the host tz data is unusable."""
    zone = None
    with contextlib.suppress(Exception):
        zone = zoneinfo.ZoneInfo(zone_name)
    return zone


def _tu_ten(ten: str) -> tzinfo:
    """Zone for a name (blank means the default). An unloadable name gives the fixed +07:00 zone,
    so a typo in settings or a slim image without tzdata never breaks a reply."""
    name = str(ten or '').strip() or DEFAULT_ZONE_NAME
    if name not in _CACHE:
        _CACHE[name] = _load_zone(name) or FALLBACK_ZONE
    return _CACHE[name]


def _cau_hinh() -> dict:
    """The `locale` block of settings; empty when settings cannot be read."""
    block = None
    with contextlib.suppress(Exception):
        block = cfgmod.read_settings().get('locale')
    return block or {}


def _setting_language(key: str) -> str:
    return lang_registry.chuan_hoa(_cau_hinh().get(key) or '')


def dat_ngon_ngu_yeu_cau(ma: str) -> contextvars.Token:
    """Fix the UI language for the running request. Pass the returned token to
    `bo_ngon_ngu_yeu_cau` when the request ends."""
    return _UI_YEU_CAU.set(lang_registry.chuan_hoa(ma or ''))


def bo_ngon_ngu_yeu_cau(token: contextvars.Token) -> None:
    # A token made in another context (e.g. a child task) cannot be reset here; that context is
    # dropped on its own, so the failure is safe to ignore.
    with contextlib.suppress(Exception):
        _UI_YEU_CAU.reset(token)


def ngon_ngu_giao_dien() -> str:
    """Language for on-screen words: the requesting device first, then the machine setting,
    then the registry default."""
    return _UI_YEU_CAU.get() or _setting_language('ui_lang') or lang_registry.MAC_DINH


def chu(vi: str, en: str, **bien) -> str:
    """On-screen text for the current reader, e.g. `chu('Đã lưu {n} mục', 'Saved {n} items', n=3)`.

    The Vietnamese and English versions are written side by side at each call site, since each
    server string appears once and keeping the pair together stops them drifting. Any other
    language uses the English text through `lang_registry.chon_ban_dich`. Placeholders are only
    filled when keyword values are passed, so plain text with literal braces is left alone.
    """
    picked = lang_registry.chon_ban_dich(ngon_ngu_giao_dien(), {'vi': vi, 'en': en})
    if bien:
        try:
            picked = picked.format(**bien)
        except (KeyError, IndexError, ValueError):
            pass
    return picked


def ngon_ngu_tra_loi() -> str:
    """Reply language from settings only; prefer `lang.resolve()` when the turn's text is known."""
    # `reply_lang` defaults to "auto", which names no language, so `ui_lang` comes next. Without
    # that step English machines described tools and picked voices in Vietnamese.
    return _setting_language('reply_lang') or _setting_language('ui_lang') or lang_registry.MAC_DINH


def valid_tz(name: object) -> str:
    """The IANA name when the local tz database can load it, else ""."""
    # Checked on save because `_tu_ten` quietly falls back to +07:00: a misspelt zone would seem
    # accepted and then be ignored.
    wanted = str(name or '').strip()
    usable = 0 < len(wanted) <= 64 and _load_zone(wanted) is not None
    return wanted if usable else ''


def ten_tz() -> str:
    return str(_cau_hinh().get('tz') or DEFAULT_ZONE_NAME)


def tz() -> tzinfo:
    """The configured zone; never raises."""
    return _tu_ten(ten_tz())


def tz_of(name: str = '') -> tzinfo:
    """Zone for an IANA `name`, or the configured zone when `name` is blank. Never raises."""
    return _tu_ten(name) if str(name or '').strip() else tz()


def now() -> datetime:
    """The current moment on the owner's clock."""
    return datetime.now(tz=tz())


def today_str() -> str:
    return f'{now():%Y-%m-%d}'


def format_ts(ts: float | str | None, fmt: str) -> str:
    """Write an epoch time on the owner's clock instead of the server's; bad input gives ""."""
    # Servers tend to run on UTC: a plain `fromtimestamp` once showed 14:47 on a notice read at
    # 21:47 in Vietnam. A notice must never fail because of its timestamp.
    try:
        local = datetime.fromtimestamp(float(ts), tz())
    except (TypeError, ValueError, OverflowError, OSError):
        return ''
    return local.strftime(fmt)


def doi_mui(moc: datetime) -> datetime:
    """Move a datetime onto the configured zone. A naive value counts as UTC, as in `usage_parsers`."""
    aware = moc.replace(tzinfo=timezone.utc) if moc.tzinfo is None else moc
    return aware.astimezone(tz())


# Money


def ma_tien() -> str:
    return str(_cau_hinh().get('currency') or 'VND').upper()


def fmt_tien(so: float, ma: str = '') -> str:
    """An amount written in its currency, the configured one when `ma` is blank."""
    # Nothing is converted between currencies on purpose: that needs a real rate of the day. A fixed
    # USD rate once shown on the Limits page was taken out because its figures matched no real bill.
    currency = (ma or ma_tien()).upper()
    try:
        value = float(so)
    except (TypeError, ValueError):
        value = 0.0
    style = _MONEY_STYLES.get(currency)
    if not style:
        return f'{value:,.2f} {currency}'
    symbol, after, places = style
    number = format(value, f',.{places}f')
    return number + symbol if after else symbol + number


# Dashboard


def cho_giao_dien() -> dict:
    """Locale facts sent with /settings so the dashboard writes numbers and dates the owner's way."""
    # The dashboard must not infer locale from language: they are independent (see the top of file).
    ui_lang = _cau_hinh().get('ui_lang') or lang_registry.MAC_DINH
    offset_minutes = int(now().utcoffset().total_seconds() // 60)
    return dict(
        tz=ten_tz(),
        currency=ma_tien(),
        number_locale=lang_registry.get(ui_lang).number_locale,
        utc_offset_minutes=offset_minutes,
    )
