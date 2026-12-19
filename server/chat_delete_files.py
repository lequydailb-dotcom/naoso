"""chat_delete_files.py - deleting a chat also deletes the files that came in through it.

Anything dropped, pasted or picked in the chat box is saved in the staging folder
(STATE_DIR/.staging), and the message keeps its absolute path. Deleting the chat used to drop the
messages while the files waited for the staging sweep (media_gc.sweep_staging, 3 days by default).
A deleted chat cannot come back, and the owner expects a photo of an ID card or a contract sent
there to vanish with it, so those files are removed straight away. Kept regardless:
  - a file that a remaining chat still mentions, or that pending background work names (an
    unfinished Kanban task, a reminder, a loop): "remind me tomorrow to send this file" has to
    find the file tomorrow;
  - anything outside the staging folder: a brain file sent from the composer's "+" menu, a file
    saved to Sources or Attachments, a project or team document. Those are the brain's own copies
    and live their own life.
An archived chat keeps all of its files.

Names get reused: `_unique_path` gives out `image.jpg` again once the sweep has freed it, and every
iPhone photo arrives as `image.jpg`. So a mention only counts for the file it was written about:
a message older than the file (by more than SLACK_S) refers to an earlier file with that name.
That applies to the deleted chat's own mentions (an old chat never claims a fresh upload still
sitting in a composer) and to the remaining ones (an old mention never protects a new file).

It takes two calls because the messages disappear with the chat: `files_of` collects the chat's
files BEFORE the delete and `remove_unused` runs AFTER it, so "still mentioned" only looks at the
chats that remain.

Standard library only. `remove_unused` never raises: in doubt, every file stays for the sweep."""

from __future__ import annotations

import os
import re
from contextlib import suppress
from itertools import takewhile
from pathlib import Path
from unicodedata import normalize

# What a staged file name may contain (main.py `_sanitize_filename`), up to 255 characters. Spaces
# are allowed, so a path quoted mid-sentence can run into the following words; `_candidates`
# trims it back to an actual file.
_NAME = re.compile(r'[\w\-. ()À-ỹ]{1,255}', re.UNICODE)
# A file is written just before the message carrying it, so its mtime is slightly earlier than
# the message. A message older than the file by more than this is about a previous namesake.
SLACK_S = 60.0
_TRIM = ' .)'


def _nfc(text) -> str:
    return normalize('NFC', text or '')


def _roots(staging) -> list:
    """Every way a message may spell the staging folder (as set and resolved, with "/" or "\\"),
    longest first."""
    spellings = set()
    for form in (str(staging), str(Path(staging).resolve())):
        base = form.rstrip('/\\')
        if base:
            spellings.update(_nfc(base) + sep for sep in ('/', '\\'))
    return sorted(spellings, key=len, reverse=True)


def _regular_files(staging):
    with os.scandir(str(staging)) as entries:
        for entry in entries:
            with suppress(OSError):
                if entry.is_file(follow_symlinks=False):
                    yield _nfc(entry.name), (entry.path, entry.stat(follow_symlinks=False).st_mtime)


def _entries(staging) -> dict:
    """{name: (path, mtime)} for the regular files right inside staging, read once. Symlinks are
    never files someone sent; a folder that cannot be read in full gives nothing."""
    listing: dict = {}
    with suppress(OSError):
        listing = dict(_regular_files(staging))
    return listing


def _candidates(raw: str) -> list:
    """The names a path that ran on into prose might stand for, longest first: as written, with
    trailing dots, brackets and spaces removed, then shortened word by word from the right."""
    names: list = []
    piece = raw
    while True:
        for option in (piece, piece.rstrip(_TRIM)):
            option = option.strip()
            if option and option not in names:
                names.append(option)
        if ' ' not in piece:
            return names
        piece = piece.rsplit(' ', 1)[0]


def _named_in(text: str, roots: list):
    """Each raw name that follows a spelling of the staging folder in `text`."""
    for root in roots:
        at = text.find(root)
        while at >= 0:
            found = _NAME.match(text, at + len(root))
            if found:
                yield found.group(0)
            at = text.find(root, at + 1)


def files_of(dated_texts, staging) -> dict:
    """{name: (path, mtime)} of the staged files that these (ts, text) messages were written
    about: regular files present right now directly in staging and no newer than the message."""
    on_disk = _entries(staging)
    picked: dict = {}
    roots = _roots(staging) if on_disk else []
    for ts, text in (dated_texts or ()) if on_disk else ():
        for raw in _named_in(_nfc(text), roots) if text else ():
            # Only the longest candidate that exists counts, too new or not.
            name = next((option for option in _candidates(raw) if option in on_disk), None)
            if name is not None and float(ts or 0) >= on_disk[name][1] - SLACK_S:
                picked[name] = on_disk[name]
    return picked


def _counts(ts, mtime: float) -> bool:
    """A text speaks for a file unless it is older than the file; undated texts always do."""
    return ts is None or float(ts) >= mtime - SLACK_S


def still_mentioned(found: dict, dated_texts) -> set:
    """The names in `found` that a remaining text still mentions, counting only texts no older
    than the file; an undated text (pending background work) always counts. Matching the bare
    name keeps files more often than strictly needed: a kept file costs a little disk, a deleted
    one breaks a chat."""
    waiting = dict(found or {})
    named: set = set()
    for when, text in takewhile(lambda _item: waiting, dated_texts or ()):
        body = _nfc(text) if text else ''
        for name, (_path, mtime) in list(waiting.items()) if body else ():
            if _counts(when, mtime) and name in body:
                named.add(name)
                waiting.pop(name)
    return named


def remove(found: dict) -> dict:
    """Delete these files, except one changed since it was read (a new upload with the same name).
    Returns {"files", "bytes"}."""
    deleted = freed = 0
    for target, stamp in (found or {}).values():
        size = None
        with suppress(OSError):
            info = os.stat(target, follow_symlinks=False)
            if info.st_mtime == stamp:
                Path(target).unlink()
                size = info.st_size
        if size is not None:
            deleted += 1
            freed += size
    return {'files': deleted, 'bytes': freed}


def remove_unused(store, found: dict, staging, pending_texts=None) -> dict:
    """After the chat is gone, delete its staged files that no remaining chat and no pending
    background work mentions.

    `store` is the SessionStore (`texts_mentioning`); `pending_texts`, when given, returns the
    texts of pending background work (Kanban tasks, reminders, loops). Any error keeps every
    file. Never raises."""
    if not found:
        return {'files': 0, 'bytes': 0, 'kept': 0}
    try:
        since = min(mtime for _path, mtime in found.values()) - SLACK_S
        folder_name = Path(str(staging)).name or '.staging'
        texts = list(store.texts_mentioning(folder_name, since=since))
        extra = pending_texts() if pending_texts is not None else ()
        texts += [(None, item) for item in extra]
        protected = still_mentioned(found, texts)
    except Exception:  # noqa: BLE001 - in doubt keep them all; the sweep collects them later
        return {'files': 0, 'bytes': 0, 'kept': len(found)}
    result = remove({name: hit for name, hit in found.items() if name not in protected})
    result['kept'] = len(protected)
    return result
