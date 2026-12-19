"""Buttons the owner can tap under a message from their Telegram bot.

When an answer, a reminder or a background report ends with a NAOTA_ASK block or a NAOTA_CARD
buttons block, the owner's Telegram draws it as an inline keyboard (`channel_context.reply_buttons`
reads the block). Tapping a button counts as the owner sending that button's reply in the chat.

Telegram allows at most 64 bytes of callback data per button, so the buttons of a message are kept
here under a short id and each button carries `rp:<id>:<n>`. A set remembers which chat it went to
and expires after `TTL_S`. A tap removes the whole set, so a message can never be answered twice,
not even by a second tap that lands before the keyboard disappears.

The sets live in <STATE_DIR>/telegram_reply_buttons.json, small and replaced atomically, so the
buttons still work after a restart."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from pathlib import Path
from secrets import token_hex
from threading import Lock
from time import time as _now

FILE = 'telegram_reply_buttons.json'
PREFIX = 'rp:'
# A draft sent in the evening is often approved the next day.
TTL_S = 7 * 24 * 3600
# Past this many sets the oldest go first, so the file stays small.
MAX_SETS = 300
# Telegram cuts long button text anyway.
LABEL_MAX = 60
# How much of a button's own reply the "chosen" line shows.
CHOSEN_REPLY_MAX = 100
REPLY_MAX = 2000
# Labels this short in total fit side by side on a phone.
ONE_ROW_CHARS = 24

_GUARD = Lock()


def _store_file() -> Path:
    from config import STATE_DIR

    return Path(STATE_DIR, FILE)


def _read_sets() -> dict:
    found = None
    with contextlib.suppress(Exception):
        found = json.loads(_store_file().read_text(encoding='utf-8'))
    return found if isinstance(found, dict) else {}


def _write_sets(sets: dict) -> None:
    target = _store_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, scratch = tempfile.mkstemp(prefix=FILE + '.', suffix='.tmp', dir=str(target.parent))
    try:
        with os.fdopen(handle, 'w', encoding='utf-8') as out:
            json.dump(sets, out, ensure_ascii=False)
        os.replace(scratch, target)
    finally:
        # Only left behind when the write failed; os.replace already moved it otherwise.
        with contextlib.suppress(OSError):
            os.unlink(scratch)


def _expiry(entry) -> float:
    return float(entry.get('exp') or 0)


def _live_sets(sets: dict, now: float) -> dict:
    """Sets that have not expired, at most MAX_SETS of them (those expiring last are kept)."""
    live = {
        sid: entry
        for sid, entry in sets.items()
        if isinstance(entry, dict) and _expiry(entry) > now
    }
    return live if len(live) <= MAX_SETS else _latest(live)


def _latest(live: dict) -> dict:
    newest = sorted(live, key=lambda sid: _expiry(live[sid]))[-MAX_SETS:]
    return {sid: live[sid] for sid in newest}


def _clean_button(raw: dict) -> dict:
    button = {
        'label': str(raw.get('label') or '').strip()[:LABEL_MAX],
        'reply': str(raw.get('reply') or '').strip()[:REPLY_MAX],
    }
    if raw.get('ask'):
        button['ask'] = True
    return button


def _new_id(taken: dict) -> str:
    candidate = token_hex(4)
    while candidate in taken:
        candidate = token_hex(4)
    return candidate


def _remember(chat: str, buttons: list, now: float):
    """Store the set and return its id, or None when the store cannot be written."""
    saved = False
    with _GUARD:
        sets = _live_sets(_read_sets(), now)
        set_id = _new_id(sets)
        sets[set_id] = {'chat': chat, 'exp': now + TTL_S, 'buttons': buttons}
        with contextlib.suppress(Exception):
            _write_sets(sets)
            saved = True
    return set_id if saved else None


def keyboard(chat, buttons: list, now: float = None):
    """Keep `buttons` ([{"label", "reply"}]) for `chat` and return the `reply_markup` to send."""
    # None when there is nothing to draw or the store cannot be written: the message then still
    # goes out, only without buttons.
    target = str(chat or '').strip()
    raw = [entry for entry in buttons or [] if isinstance(entry, dict)]
    usable = [b for b in map(_clean_button, raw) if b['label'] and b['reply']]
    moment = _now() if now is None else now
    set_id = _remember(target, usable, moment) if target and usable else None
    return None if set_id is None else _markup(set_id, usable)


def _markup(set_id: str, usable: list) -> dict:
    keys = [
        {'text': b['label'], 'callback_data': f'{PREFIX}{set_id}:{n}'} for n, b in enumerate(usable)
    ]
    # Short labels ("Post" / "Edit" / "Drop") share one row; longer ones get a row each so a phone
    # shows each of them whole.
    side_by_side = sum(len(b['label']) for b in usable) <= ONE_ROW_CHARS
    return {'inline_keyboard': [keys] if side_by_side else [[key] for key in keys]}


def _claim(set_id: str, chat, now: float):
    """Remove the set `set_id` sent to `chat` and return it, or None if it is not there or not theirs."""
    with _GUARD:
        sets = _read_sets()
        entry = sets.get(set_id)
        owner = str(entry.get('chat') or '') if isinstance(entry, dict) else None
        if owner != str(chat or '').strip():
            return None
        sets.pop(set_id, None)
        marked = False
        with contextlib.suppress(Exception):
            _write_sets(_live_sets(sets, now))
            marked = True
    # A set that could not be marked as used is refused rather than risk running it twice.
    return entry if marked else None


def _parse(data):
    """(set id, button index) from callback data `rp:<id>:<n>`, or None when it is not ours."""
    text = str(data or '')
    if text.startswith(PREFIX):
        set_id, _, position = text[len(PREFIX) :].partition(':')
        with contextlib.suppress(ValueError):
            return set_id, int(position)
    return None


def take(data: str, chat, now: float = None):
    """The button behind callback data `rp:<id>:<n>` tapped in `chat`, as {"label", "reply"}."""
    # None when it is unknown, expired, already used or belongs to another chat. A hit removes the
    # whole set of that message.
    parsed = _parse(data)
    moment = _now() if now is None else now
    entry = _claim(parsed[0], chat, moment) if parsed else None
    options = (entry or {}).get('buttons') or []
    index = parsed[1] if parsed else -1
    valid = entry is not None and _expiry(entry) > moment and 0 <= index < len(options)
    return dict(options[index]) if valid else None


def chosen_text(hit: dict) -> str:
    """The "chosen" line under a tapped message: its label, plus the reply the tap sent if longer."""
    # A NAOTA_CARD button shows only its label but sends its `reply` as the owner's message, so the
    # owner sees what ran ("Post -> Post draft winter-sale.md to the Fanpage"). A NAOTA_ASK option
    # (`ask`) sends its question and label, and the question is the message right above, so the
    # label alone says it all.
    tapped = hit or {}
    label = str(tapped.get('label') or '').strip()
    reply = ' '.join(str(tapped.get('reply') or '').split())
    label_only = tapped.get('ask') or not reply or reply.casefold() == label.casefold()
    if len(reply) > CHOSEN_REPLY_MAX:
        reply = reply[: CHOSEN_REPLY_MAX - 1].rstrip() + '\u2026'
    return label if label_only else f'{label} \u2192 {reply}'
