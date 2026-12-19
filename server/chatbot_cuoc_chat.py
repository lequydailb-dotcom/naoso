"""Chats offered by the "people and groups" picker on the bot form.

The owner ticks who a bot answers instead of pasting ids. Names come from the inbox (``conversations``), which
holds every chat a bot has seen together with its display name. The picker draws one list built from three
sources:

- chats in the inbox of the bot's channel accounts;
- chats waiting for approval (the bot saw them, the owner has not allowed them yet) that the inbox lacks, such as
  a Telegram group the bot was just added to where nobody has written;
- ids saved earlier by hand (``groups`` / ``people``) the inbox does not know. They still have to appear so the
  owner can untick them; otherwise an orphan id would sit in the data with no screen able to reach it.

Rows waiting for approval come first, since those are what the owner needs to look at.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import conversations

_CHAT_TYPES = ('group', 'private')


def _clean_ids(values) -> set:
    return {str(value).strip() for value in (values or [])}


def _inbox_account_keys(accounts: List[dict]) -> List[str]:
    """The inbox key ("<channel>:<id>") of every usable channel account."""
    keys = []
    for account in accounts or []:
        if not isinstance(account, dict):
            continue
        channel, account_id = account.get('channel'), account.get('id')
        if channel and account_id:
            keys.append(conversations._tai_khoan_id(str(channel or ''), str(account_id or '')))
    return keys


def ten_da_chon(accounts: List[dict], chat_ids: Any) -> Dict[str, str]:
    """Display names ``{chat_id: name}`` for the chats ticked on the form (or saved on the bot), regardless of the
    search text or page size. The form needs it for a ticked chat missing from the current page, which it once drew
    as a bare id (owner, 18/11/2026: "lúc thì hiện tên lúc chỉ hiện id"). Never raises."""
    try:
        found = conversations.ten_theo_chat_id(_inbox_account_keys(accounts), list(chat_ids or []))
        return {chat_id: info['ten'] for chat_id, info in found.items()}
    except Exception:  # noqa: BLE001 - a missing name must never break the picker
        return {}


class _PickerRows:
    """Rows keyed by chat id, merged from the inbox, the approval queue and the saved lists."""

    def __init__(self, bot: Optional[dict]):
        record = bot or {}
        self.saved = {
            'group': record.get('groups') or [],
            'private': record.get('people') or [],
        }
        self.rows: Dict[str, Dict[str, Any]] = {}

    def __contains__(self, chat_id) -> bool:
        return chat_id in self.rows

    def add(self, chat_id, kind, name, channel, last_at, waiting, account=''):
        row = self.rows.get(chat_id)
        if row is None:
            # `tk` is the channel account the inbox saw the chat on (per-chat exceptions are scoped to it); it stays
            # empty for chats known only from the approval queue or the saved lists.
            row = {
                'id': chat_id,
                'loai': kind,
                'ten': name,
                'kenh': channel,
                'luc': last_at or 0,
                'da_chon': self._is_saved(kind, chat_id),
                'cho': False,
                'tk': account,
            }
            self.rows[chat_id] = row
        if waiting:
            row['cho'] = True
        if name and not row.get('ten'):
            row['ten'] = name

    def _is_saved(self, kind: str, chat_id) -> bool:
        wanted = str(chat_id or '').strip()
        return bool(wanted) and wanted in _clean_ids(self.saved[kind])

    def ordered(self, page: int) -> List[Dict[str, Any]]:
        """Waiting rows first, then newest first. A ticked row is never dropped by the page size, since beyond it
        the form would fall back to showing a bare id."""
        ranked = sorted(
            self.rows.values(), key=lambda row: (not row['cho'], -float(row.get('luc') or 0))
        )
        return [row for place, row in enumerate(ranked) if place < page or row['da_chon']]


def _add_inbox_chats(rows: _PickerRows, accounts, query: str, page: int, chat_type: str) -> None:
    for account in accounts or []:
        channel = str((account or {}).get('channel') or '')
        account_id = str((account or {}).get('id') or '')
        if not channel or not account_id:
            continue
        try:
            chats = conversations.cuoc_chat_cua_tai_khoan(
                channel, account_id, query, page, chat_type=chat_type
            )
        except Exception:
            chats = []
        for chat in chats:
            chat_id = str(chat.get('external_chat_id') or '')
            if not chat_id:
                continue
            kind = 'group' if chat.get('chat_type') == 'group' else 'private'
            name = str(chat.get('title') or chat.get('customer_name') or chat_id)
            seen_at = chat.get('last_message_at') or chat.get('updated_at')
            rows.add(chat_id, kind, name, channel, seen_at, False, account_id)


def _add_waiting_chats(rows: _PickerRows, queue, needle: str, chat_type: str) -> None:
    for item in queue or []:
        kind = 'private' if item.get('loai') == 'private' else 'group'
        if chat_type and kind != chat_type:
            continue
        chat_id = str(item.get('chat_id') or '')
        if not chat_id:
            continue
        name = str(item.get('ten') or '')
        matches = (
            not needle or needle in name.lower() or needle in chat_id.lower() or chat_id in rows
        )
        if matches:
            rows.add(chat_id, kind, name or chat_id, '', item.get('ts'), True)


def _add_saved_chats(rows: _PickerRows, accounts, needle: str, chat_type: str) -> None:
    """Saved ids the inbox page did not return (older than the newest `page` chats, or matched by name only) get
    their name straight from the inbox, so none of them is drawn as a bare id."""
    kinds = (chat_type,) if chat_type else _CHAT_TYPES
    lists = {kind: rows.saved[kind] for kind in kinds}
    missing = []
    for ids in lists.values():
        for raw in ids:
            chat_id = str(raw).strip()
            if chat_id and chat_id not in rows:
                missing.append(chat_id)
    known = {}
    if missing:
        try:
            known = conversations.ten_theo_chat_id(_inbox_account_keys(accounts), missing)
        except Exception:  # noqa: BLE001
            known = {}
    for kind, ids in lists.items():
        for raw in ids:
            chat_id = str(raw).strip()
            if not chat_id or chat_id in rows:
                continue
            info = known.get(chat_id) or {}
            name = str(info.get('ten') or chat_id)
            if needle and needle not in chat_id.lower() and needle not in name.lower():
                continue
            account_key = str(info.get('tk') or '')
            channel, _sep, account_id = account_key.partition(':')
            rows.add(chat_id, kind, name, channel, info.get('luc') or 0, False, account_id)


def danh_sach(
    accounts: List[dict],
    q: str = '',
    limit: int = 60,
    cho: Optional[List[dict]] = None,
    bot: Optional[dict] = None,
    *,
    chat_type: str = '',
) -> List[Dict[str, Any]]:
    """Known chats of ``accounts`` (public channel-account records carrying ``id`` and ``channel``).

    ``cho`` is the bot's approval queue (``chatbot_runtime.nhom_cho``); ``bot`` is the bot record, used to mark
    ``da_chon`` for chats listed in its ``groups`` / ``people``. Each row is
    {id, loai, ten, kenh, luc, da_chon, cho, tk}.
    """
    query = str(q or '').strip()
    page = max(1, min(int(limit or 60), 200))
    wanted_type = chat_type if chat_type in _CHAT_TYPES else ''
    rows = _PickerRows(bot)
    _add_inbox_chats(rows, accounts, query, page, wanted_type)
    needle = query.lower()
    _add_waiting_chats(rows, cho, needle, wanted_type)
    _add_saved_chats(rows, accounts, needle, wanted_type)
    return rows.ordered(page)
