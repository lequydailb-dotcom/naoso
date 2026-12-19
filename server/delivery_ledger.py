"""A short memory of what already reached each chat, so the end of a turn does not send it there twice.

When a turn ends, the channel's transport sends the reply: its text, then the files it carries (files an owner turn
wrote or named, `channel_context.collect_turn_files`; images a bot's Agent embedded, `bot_images.pick`). The turn may
have delivered some of that to the same chat already: a model sends a photo with `zalo_send_image` and then shows it in
its reply, or sends its answer with `zalo_send_message` / `inbox_reply` and then repeats it as the reply. Customer or
owner then received everything twice.

An earlier fix dropped, at the end of the turn, the paths handed to tools NAMED like `zalo_send_image`. This module
covers every tool and every channel without knowing any tool by name, by recording deliveries where they happen:

  - `note_call`: a tool call that may act outside (a hub tool not classed `read`, a plugin tool above `readonly`),
    and did not fail, records the chat ids its arguments name (any short scalar value), the files they point to and the
    texts they carry. A call naming no chat delivered to no chat;
  - the channel registry's `gui` / `send_file` (the inbox and the `inbox_reply` tool) and the Telegram send-file
    endpoint know their chat and call `note`.

The end of a turn asks `trim_reply` about ITS chat since the moment the turn started. A file already delivered (same
path, or the same bytes under another name) is left out, and a text equal to one already delivered (compared as a
chat app shows it: no Markdown, no mention markup, spaces folded, case ignored) is not sent again.

Kept in memory only, and bounded: an entry lives TTL_S seconds and at most MAX_ENTRIES are kept. A restart forgets,
and the worst case is the old behaviour of one duplicate. Nothing here raises: recording or checking must never cost
a send.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from collections import deque
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

# Longer than any real turn: tool timeouts are shorter than this.
TTL_S = 1800
MAX_ENTRIES = 2000
# Chat ids, files or texts taken from one tool call.
MAX_VALUES = 40
# How deep the arguments of a tool call are searched.
MAX_DEPTH = 3
# A longer value is not a chat id.
MAX_CHAT_ID = 200
# Larger files are matched by path only, never hashed.
MAX_HASH_BYTES = 50 * 1024 * 1024

# Containers wider than this are only read this far.
_MAX_ITEMS = 100
_MAX_PATH_CHARS = 4096
_FILE_SCHEME = 'file://'
_HASH_BLOCK = 1 << 20

_CONTROL = re.compile(r'<!--[\s\S]*?-->')
_SPLIT_MARK = re.compile(r'\[\s*tach_tin\s*\]', re.I)

_guard = threading.Lock()
_ledger: deque = deque(maxlen=MAX_ENTRIES)


def chat_keys(chat: Any) -> frozenset:
    """Every form one chat id takes: as given, and without the prefix Naota puts in front (`zalo:`, `slack:`, the page
    of a Messenger chat), because a tool names the chat by the platform's raw id."""
    raw = '' if chat is None else str(chat)
    raw = raw.strip()
    if not raw or len(raw) > MAX_CHAT_ID or any(ch.isspace() for ch in raw):
        return frozenset()
    forms = {raw}
    if ':' in raw:
        forms.update((raw.split(':', 1)[1], raw.rsplit(':', 1)[1]))
    return frozenset(form for form in forms if form)


def norm_text(text: Any) -> str:
    """A text as a chat app displays it, for comparing two sends: control blocks and split markers gone, no Markdown,
    and no Zalo mention markup; spaces folded and case ignored."""
    shown = _SPLIT_MARK.sub('\n', _CONTROL.sub(' ', str(text or '')))
    try:
        import zalo_markup

        shown = zalo_markup.plain_text(zalo_markup.strip_mention_markup(shown))
    except Exception:  # noqa: BLE001 - comparing the raw text beats comparing nothing
        pass
    return ' '.join(shown.split()).casefold()


def _text_key(text: Any) -> str:
    folded = norm_text(text)
    if not folded:
        return ''
    return hashlib.sha256(folded.encode('utf-8')).hexdigest()


def _path_key(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def _file_hash(path: str) -> str:
    """SHA-256 of a file's bytes, or '' when it is missing, unreadable or too large to hash."""
    digest = hashlib.sha256()
    try:
        target = Path(path)
        if not target.is_file() or target.stat().st_size > MAX_HASH_BYTES:
            return ''
        with target.open('rb') as handle:
            while block := handle.read(_HASH_BLOCK):
                digest.update(block)
    except OSError:
        return ''
    return digest.hexdigest()


def _as_file(value: str, base_dir: str | None) -> str:
    """The existing file a string argument points to (absolute, `file://`, or relative to `base_dir`), or ''."""
    text = str(value or '').strip()
    if not text or len(text) > _MAX_PATH_CHARS or '\n' in text:
        return ''
    text = text.removeprefix(_FILE_SCHEME)
    try:
        candidate = Path(text).expanduser()
        if not candidate.is_absolute():
            if not base_dir:
                return ''
            candidate = Path(base_dir) / candidate
        if not candidate.is_file():
            return ''
        return os.path.abspath(str(candidate))
    except (OSError, ValueError):
        return ''


def _scalars(value: Any, depth: int = 0) -> Iterator[str]:
    """Every string or integer inside a tool's arguments, as text, at most MAX_DEPTH levels down."""
    if depth > MAX_DEPTH or value is None or isinstance(value, bool):
        return
    if isinstance(value, (str, int)):
        yield str(value)
        return
    if isinstance(value, dict):
        children = list(value.values())
    elif isinstance(value, (list, tuple)):
        children = list(value)
    else:
        return
    for child in children[:_MAX_ITEMS]:
        yield from _scalars(child, depth + 1)


def _entry(
    chats: Iterable[str], files: Iterable[str], texts: Iterable[str], at: float | None
) -> dict | None:
    """One ledger entry, or None when it names no chat or carries nothing."""
    chat_ids: set = set()
    for chat in chats:
        chat_ids.update(chat_keys(chat))
    paths: set = set()
    hashes: set = set()
    for path in filter(None, files):
        paths.add(_path_key(path))
        digest = _file_hash(path)
        if digest:
            hashes.add(digest)
    said = set(filter(None, map(_text_key, texts)))
    if not chat_ids or not (paths or hashes or said):
        return None
    return {
        'at': time.time() if at is None else float(at),
        'chats': frozenset(chat_ids),
        'paths': frozenset(paths),
        'hashes': frozenset(hashes),
        'texts': frozenset(said),
    }


def _store(entry: dict | None) -> None:
    """Append an entry (None is skipped) and drop the ones past their lifetime."""
    if entry is not None:
        with _guard:
            _ledger.append(entry)
            cutoff = time.time() - TTL_S
            while _ledger and _ledger[0]['at'] < cutoff:
                _ledger.popleft()


def note(
    chat: Any, files: Iterable[str] = (), texts: Iterable[str] = (), at: float | None = None
) -> None:
    """Record that `files` (paths) and `texts` have just reached `chat`. For a send path that knows its chat."""
    try:
        sent_files = [str(path) for path in files or () if path]
        sent_texts = [str(text) for text in texts or () if text]
        _store(_entry([str(chat or '')], sent_files, sent_texts, at))
    except Exception:  # noqa: BLE001 - a failed record only means the old behaviour
        pass


def _as_object(result: Any) -> Any:
    """A tool result that is a JSON object, decoded; any other string gives None, other values pass through."""
    if not isinstance(result, str):
        return result
    body = result.strip()
    if not body.startswith('{'):
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


def failed(result: Any) -> bool:
    """True when a tool's result says nothing went out: `ERROR: ...`, or a JSON object whose `ok` / `success` is
    false, or which carries an `error` without an explicit `ok: true`."""
    if isinstance(result, str) and result.lstrip().startswith('ERROR'):
        return True
    data = _as_object(result)
    if not isinstance(data, dict):
        return False
    if data.get('ok') is False or data.get('success') is False:
        return True
    return bool(data.get('error')) and data.get('ok') is not True


def note_call(
    args: Any, result: Any = '', base_dir: str | None = None, at: float | None = None
) -> None:
    """Record what one tool call that may act outside delivered, unless it failed. Every short scalar argument may be
    the chat it went to, every argument pointing to an existing file is a file it carried, every other text argument a
    text it carried. Nothing more is read into it: the end of a turn only drops a file or a text when the SAME chat the
    turn answers is among the arguments."""
    try:
        if not isinstance(args, dict) or failed(result):
            return
        scalars = list(_scalars(args))
        chats = [value.strip() for value in scalars if chat_keys(value)][:MAX_VALUES]
        files: list[str] = []
        texts: list[str] = []
        for value in scalars:
            path = _as_file(value, base_dir)
            if path:
                files.append(path)
            elif value.strip():
                # A one-word reply ("ok") is shaped like a chat id as well: it counts as both.
                texts.append(value)
        _store(_entry(chats, files[:MAX_VALUES], texts[:MAX_VALUES], at))
    except Exception:  # noqa: BLE001
        pass


def _delivered_since(chat: Any, since: float) -> tuple[set, set, set]:
    """(paths, hashes, texts) delivered to `chat` from `since` on."""
    wanted = chat_keys(chat)
    found: dict[str, set] = {'paths': set(), 'hashes': set(), 'texts': set()}
    if wanted:
        with _guard:
            matching = [e for e in _ledger if e['at'] >= since and e['chats'] & wanted]
        for entry in matching:
            for field, seen in found.items():
                seen.update(entry[field])
    return found['paths'], found['hashes'], found['texts']


def _path_of(item: Any) -> str:
    raw = item.get('path') if isinstance(item, dict) else item
    return str(raw or '')


def trim_reply(chat: Any, since: float, text: Any = '', files: Any = None) -> tuple[bool, list]:
    """`(text_already_sent, files_left)` for the reply that a turn started at `since` is about to send to `chat`.

    `files` keeps its shape (paths or `{"path", ...}` dicts). A file is dropped when that file, or the same bytes, was
    delivered to this chat since `since`; `text_already_sent` is True when the whole text was. Never raises: when
    anything goes wrong everything is sent, as before."""
    outgoing = list(files or [])
    try:
        paths, hashes, texts = _delivered_since(chat, float(since or 0))
        if not (paths or hashes or texts):
            return False, outgoing

        def already_there(item: Any) -> bool:
            path = _path_of(item)
            if not path:
                return False
            return _path_key(path) in paths or bool(hashes and _file_hash(path) in hashes)

        remaining = [item for item in outgoing if not already_there(item)]
        reply_key = _text_key(text)
        return bool(reply_key and reply_key in texts), remaining
    except Exception:  # noqa: BLE001
        return False, outgoing


def forget_all() -> None:
    """Empty the ledger (tests)."""
    with _guard:
        _ledger.clear()
