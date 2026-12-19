"""A bell notice when an installed Store pack has a newer version.

New plugin versions in the store have to be announced in the notifications. The Store page already
shows a banner of packs that can be updated, but only to whoever opens it. This module checks quietly
and drops ONE notice in the bell (the inbox) listing what can be updated; pressing it opens the
Store, where the banner and the "Có bản mới" filter take over.

There is no background scan: notify only when a new version exists, and spend nothing otherwise. An
earlier version hung a timer on the 30-second scheduler loop that fetched the catalog every six
hours whether or not anyone used NAOTA. Now nothing runs by itself. The check rides on the dashboard
opening (the `/version` call it already makes for the version label), at most once per `INTERVAL`,
and reads the catalog through `packs_store.lay`, whose cache answers with no network for six hours.
A NAOTA that nobody opens does no work at all.

The rules:
  - Only packs installed from the Store or a zip count (they have a row in the install ledger,
    `pack_install.doc_so`); connectors shipped with the app update with the app.
  - Each version is announced once. `STATE` remembers the last version told per pack, so the same
    update does not ring every six hours, while the next version rings again.
  - NAOTA never updates anything by itself: an update installs new code and passes the same confirm
    screen as a first install.
  - A stale catalog (its last fetch failed) is ignored: a notice that comes late beats one built on
    old data."""

from __future__ import annotations

import contextlib
import json
import sys
from time import time as _now

import localefmt
from config import STATE_DIR

STATE = STATE_DIR / 'pack-update-notices.json'
# At most one check per six hours, matching the catalog cache (`packs_store.TTL`).
INTERVAL = 6 * 3600
# A bell item on this channel opens the Store in the dashboard (notifications.js).
CHANNEL = 'store:updates'
MAX_LINES = 8

_RUN = {'last': 0.0, 'busy': False}


def _display_name(pack: dict) -> str:
    """The pack name in the interface language, falling back to English, any name, then the id."""
    names = pack.get('name') or {}
    pack_id = pack.get('id')
    if isinstance(names, dict):
        wanted = names.get(localefmt.ngon_ngu_giao_dien()) or names.get('en')
        return str(wanted or next(iter(names.values()), '') or pack_id or '')
    return str(names or pack_id or '')


def _installed_row(pack: dict, installed: dict):
    """(ledger row, renamed) for a Store pack, following `replaces` when the pack changed its id."""
    row = installed.get(pack.get('id'))
    if row:
        return row, False
    old_id = next((old for old in pack.get('replaces') or [] if old in installed), '')
    return (installed.get(old_id), True) if old_id else (None, False)


def find_updates(store_packs, installed: dict) -> list[dict]:
    """Installed packs whose Store version is newer, as [{id, name, from, to}]."""
    # Versions compare as numbers (`packs._ver`): 1.10.0 is newer than 1.9.0, and a Store entry
    # with a lower number is never an "update". A renamed pack always updates the old id.
    from packs import _ver

    ledger = installed or {}
    found = []
    for pack in (entry for entry in store_packs or [] if isinstance(entry, dict)):
        row, renamed = _installed_row(pack, ledger)
        current = str((row or {}).get('version') or '')
        offered = str(pack.get('version') or '')
        if row and current and offered and (renamed or _ver(offered) > _ver(current)):
            entry = {'id': str(pack['id']), 'name': _display_name(pack)}
            found.append({**entry, 'from': current, 'to': offered})
    return found


def _load() -> dict[str, str]:
    """{pack id: last version announced}, empty when the file is missing or unreadable."""
    saved = None
    with contextlib.suppress(OSError, ValueError):
        saved = json.loads(STATE.read_text(encoding='utf-8'))
    return {str(k): str(v) for k, v in saved.items()} if isinstance(saved, dict) else {}


def _remember(told: dict[str, str]) -> None:
    """Write the announced versions back atomically; a failure is only logged."""
    partial = STATE.with_suffix('.json.tmp')
    try:
        partial.parent.mkdir(parents=True, exist_ok=True)
        partial.write_text(json.dumps(told, ensure_ascii=False), encoding='utf-8')
        partial.replace(STATE)
    except OSError as err:
        print(f'[pack updates] could not save {STATE}: {err}', file=sys.stderr)


def _title(fresh: list) -> str:
    count = len(fresh)
    if count > 1:
        return localefmt.chu(
            f'Store có bản mới cho {count} gói đã cài',
            f'Store has updates for {count} installed packs',
        )
    label = f"{fresh[0]['name']} {fresh[0]['to']}"
    return localefmt.chu(f'Store có bản mới: {label}', f'Store update: {label}')


def _body(fresh: list) -> str:
    rows = [f"- {u['name']}: {u['from']} → {u['to']}" for u in fresh[:MAX_LINES]]
    hidden = len(fresh) - MAX_LINES
    if hidden > 0:
        rows.append(localefmt.chu(f'- và {hidden} gói khác', f'- and {hidden} more'))
    advice = localefmt.chu(
        'Bấm để mở Naota Store và cập nhật. Naota không tự cập nhật: mỗi bản mới vẫn qua màn hình '
        'xác nhận.',
        'Press to open the Naota Store and update. Naota never updates on its own: each new version '
        'still goes through the confirm screen.',
    )
    return '\n'.join(rows) + '\n\n' + advice


def _announce(fresh: list[dict], told: dict[str, str]):
    """Ring (or file, as Naota Core rules say) one notice for `fresh`, then remember it as told."""
    from inbox import add as add_to_inbox
    from notify_policy import decide

    title = _title(fresh)
    # An update is an "info" notice of group "update"; the Naota Core rules decide if it rings.
    ruling = decide('update', 'info', title)
    notice = None
    if ruling['verdict'] != 'drop':
        stamp = ','.join(sorted(f"{u['id']}@{u['to']}" for u in fresh))
        notice = add_to_inbox(
            _body(fresh),
            kind='system',
            title=title,
            label='Naota Store',
            source='store',
            channel=CHANNEL,
            dedup='pack-updates:' + stamp,
            group=ruling['group'],
            level=ruling['level'],
            sig=ruling['sig'],
            filtered=ruling['verdict'] != 'loud',
            why=ruling['why'],
        )
    told.update((u['id'], u['to']) for u in fresh)
    _remember(told)
    return notice


def notify(updates: list[dict]) -> dict | None:
    """One bell notice for the updates not announced yet: the inbox item, or None if none is new."""
    announced = _load()
    fresh = [u for u in updates or [] if announced.get(u['id']) != u['to']]
    return _announce(fresh, announced) if fresh else None


async def check() -> dict | None:
    """A single check of the Store catalog (cached for `INTERVAL`) against the install ledger."""
    from pack_install import doc_so
    from packs_store import lay

    catalog = await lay()
    usable = catalog.get('ok') and not catalog.get('stale')
    return notify(find_updates(catalog.get('packs') or [], doc_so())) if usable else None


async def on_open(now: float | None = None) -> None:
    """Run when the owner opens the dashboard (main's `/version`, as a background task)."""
    # At most one check per `INTERVAL`; any other call returns at once. A failed check is only
    # logged, and the next open after six hours tries again.
    moment = _now() if now is None else now
    last = _RUN['last']
    if _RUN['busy'] or (last and moment - last < INTERVAL):
        return
    _RUN.update(busy=True, last=moment)
    try:
        await check()
    except Exception as err:  # noqa: BLE001 - a broken check must never stop the scheduler
        print(f'[pack updates] {type(err).__name__}: {err}', file=sys.stderr)
    finally:
        _RUN['busy'] = False
