"""Bundled plugin: today's date and time in the configured timezone. Standard library only, read only.

It is also the TEMPLATE for the simplest tool plugin: two read tools, no hook, no state. A handler
is handler(args: dict, ctx) -> str, where ctx is the PluginContext (slug, vault_root, data_dir...).

The timezone and the weekday names COME FROM THE SETTINGS, no longer pinned to Vietnam: once the
owner changes the timezone in Settings the tools answer in it straight away, no restart needed.

The slug stays `datetime-vn` on purpose even though the plugin is no longer Vietnam-only: renaming
it would force a migration on every running brain for nothing but a nicer name. The tool names
`naota_now` / `naota_date_add` stay too, since prompts and habits already rely on them.

When the settings cannot be loaded (a plugin may run outside the server process) it falls back to
UTC+7: that is still Naota's default, and Vietnam has no daylight saving, so the offset is a
constant that can be trusted."""

import json
from contextlib import suppress
from datetime import datetime, timedelta, timezone

_FALLBACK_ZONE = timezone(timedelta(hours=7))
_FALLBACK_ZONE_NAME = 'Asia/Ho_Chi_Minh (UTC+7)'
_FALLBACK_WEEKDAYS = ['Thứ Hai', 'Thứ Ba', 'Thứ Tư', 'Thứ Năm', 'Thứ Sáu', 'Thứ Bảy', 'Chủ Nhật']
_DAY_FORMAT = '%Y-%m-%d'


def _from_locale(reader: str, fallback):
    """Call localefmt.<reader>() when the server's settings are reachable, else use `fallback`."""
    with suppress(Exception):
        import localefmt

        return getattr(localefmt, reader)()
    return fallback


def _zone():
    return _from_locale('tz', _FALLBACK_ZONE)


def _zone_name():
    return _from_locale('ten_tz', _FALLBACK_ZONE_NAME)


def _weekday(index):
    """The weekday's name in the interface language currently picked."""
    names = None
    with suppress(Exception):
        import config as cfgmod
        import lang_registry

        ui_lang = (cfgmod.read_settings().get('locale') or {}).get('ui_lang') or ''
        names = lang_registry.get(ui_lang).weekdays
    week = names if names and len(names) == 7 else _FALLBACK_WEEKDAYS
    return week[index]


def _as_json(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _tool_now(params, plugin_ctx):
    moment = datetime.now(_zone())
    snapshot = {
        'iso': moment.isoformat(timespec='seconds'),
        'date': moment.strftime(_DAY_FORMAT),
        'time': moment.strftime('%H:%M:%S'),
        'weekday': _weekday(moment.weekday()),
        'tz': _zone_name(),
    }
    return _as_json(snapshot)


def _start_day(raw):
    """The day to count from: `from` when given, otherwise now. None when `from` is malformed."""
    if not raw:
        return datetime.now(_zone())
    with suppress(ValueError):
        return datetime.strptime(str(raw), _DAY_FORMAT).replace(tzinfo=_zone())
    return None


def _whole_number(value):
    with suppress(TypeError, ValueError):
        return int(value)
    return None


def _tool_date_add(params, plugin_ctx):
    params = params or {}
    offset = _whole_number(params.get('days', 0))
    if offset is None:
        return "ERROR: 'days' phải là số nguyên (âm = lùi về trước)."
    start = _start_day(params.get('from'))
    if start is None:
        return "ERROR: 'from' phải dạng YYYY-MM-DD."
    target = start + timedelta(days=offset)
    return _as_json({'date': target.strftime(_DAY_FORMAT), 'weekday': _weekday(target.weekday())})


_NOW_DESCRIPTION = (
    'Ngày giờ hiện tại theo múi giờ đã cấu hình: iso, date, time, thứ trong tuần. '
    "Dùng khi cần biết 'hôm nay', 'bây giờ mấy giờ', đặt nhắc hẹn, hay đóng dấu thời gian báo cáo."
)
_DATE_ADD_DESCRIPTION = (
    "Tính ngày cách hôm nay (hoặc cách ngày 'from') N ngày. Tham số: days (số nguyên, "
    "âm = trước), from (YYYY-MM-DD, tuỳ chọn). Dùng cho 'ngày mai', '3 ngày nữa', 'tuần trước'."
)
_DATE_ADD_SCHEMA = {
    'type': 'object',
    'properties': {
        'days': {'type': 'integer', 'description': 'Số ngày cộng thêm (âm = lùi)'},
        'from': {'type': 'string', 'description': 'Ngày gốc YYYY-MM-DD (bỏ trống = hôm nay)'},
    },
    'required': ['days'],
}


def register(host):
    for name, description, handler, schema in (
        ('naota_now', _NOW_DESCRIPTION, _tool_now, {'type': 'object', 'properties': {}}),
        ('naota_date_add', _DATE_ADD_DESCRIPTION, _tool_date_add, _DATE_ADD_SCHEMA),
    ):
        host.register_tool(
            name=name,
            description=description,
            handler=handler,
            min_mode='readonly',
            schema=schema,
        )
