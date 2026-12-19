"""Clean up the media cache of a brain.

Pictures Naota generates (image_gen.py) and files that arrive over Telegram (main.py) land in
`<brain>/attachments/` and `<brain>/inbox/` and used to stay there forever. Nobody removed them,
and since they were once committed to the brain's git, deleting a file did not even give the
space back. The decision: those two folders are a CACHE, not knowledge. Knowledge is the .md
files; anything in the cache may disappear and the brain is still whole.

Two layers, so the rules can be tested without a disk:
  - plan_deletions is PURE: it takes (path, size, mtime) tuples and returns what to delete. It
    touches no files and reads no clock.
  - scan / media_dirs / sweep do the disk work with os.scandir and must run via
    asyncio.to_thread.

Standard library only."""

from __future__ import annotations

import os
import re
import time
from contextlib import suppress

# Text files the sweeper never deletes while keep_md is on. Knowledge is words, not pictures;
# .txt sits next to .md because it is the owner's default plain text format.
TEXT_SUFFIXES = ('.md', '.txt')

# Same rule as image_gen.py and main.py for spotting the attachments folder: "attachments",
# "Attachments", or with a numbered prefix such as "05 - attachments".
_ATTACH_RE = r'^(\d+\s*[-_.]\s*)?attachments$'

_DAY_SECONDS = 86400.0
_MB = 1024 * 1024


def _canonical(path) -> str:
    return os.path.normcase(os.path.abspath(path))


def _protection(giu_path):
    """(exact paths, folder prefixes) that must survive. A path ending in a slash is a folder."""
    exact = {_canonical(item) for item in giu_path or ()}
    folders = tuple(
        _canonical(item) + os.sep for item in giu_path or () if str(item).endswith(('/', '\\'))
    )
    return exact, folders


def plan_deletions(entries, now, max_age_days, max_mb, keep_md=True, giu_path=None):
    """Pick the files to delete. Pure function: no disk, no clock.

    entries      : [(path, size_bytes, mtime)] for every file in ONE brain's cache.
    now          : reference time (time.time()).
    max_age_days : files older than this many days go. <= 0 switches the age rule off.
    max_mb       : size cap for the cache. <= 0 switches the cap off.
    keep_md      : True (default) never deletes TEXT files (.md and .txt): a note can stray into
                   the cache and notes are knowledge. Only .md used to be spared, so a .txt
                   article dropped into attachments/ was wiped like an old picture, silently.
                   Pass False for a pure staging folder, where an .md is just something pasted
                   into the chat.
    giu_path     : absolute paths that are never deleted, whatever their age or the cap. A path
                   ending in "/" (or "\\") is a FOLDER attached as a document (2026-11-12) and
                   everything under it is kept.

    giu_path exists because "anything in the cache may vanish" only holds while nothing points at
    it. A document attached to a project is pointed at: deleting it leaves a project row leading
    nowhere, and pinning it loads an empty prompt. The age rule cannot know that by itself.

    Returns the paths in deletion order: expired files first, then those cut by the cap (oldest
    first)."""
    exact, folders = _protection(giu_path)

    def protected(path) -> bool:
        if keep_md and str(path).lower().endswith(TEXT_SUFFIXES):
            return True
        full = _canonical(str(path))
        return full in exact or bool(folders) and full.startswith(folders)

    candidates = [item for item in entries if not protected(item[0])]
    doomed = []
    survivors = list(candidates)
    if (max_age_days or 0) > 0:
        cutoff = now - max_age_days * _DAY_SECONDS
        doomed = [item for item in candidates if item[2] < cutoff]
        survivors = [item for item in candidates if not item[2] < cutoff]

    if (max_mb or 0) > 0:
        # The cap is the safety valve for a day that produces hundreds of pictures, before the
        # age rule can help. Remove the oldest first until the total fits under the cap.
        budget = max_mb * _MB
        used = sum(item[1] for item in survivors)
        for item in sorted(survivors, key=lambda entry: entry[2]):
            if used > budget:
                doomed.append(item)
                used -= item[1]
    return [item[0] for item in doomed]


def _is_real_dir(entry) -> bool:
    with suppress(OSError):
        return entry.is_dir(follow_symlinks=False)
    return False


def media_dirs(brain_root, attachments=True):
    """The brain's top-level CACHE folders: every spelling of attachments, plus inbox.

    attachments=False returns inbox only. That is the case when image sync to GitHub is on
    (backup.sync_images): attachments/ is then something the owner wants to KEEP, and if the
    sweeper deleted expired pictures the next sync would record the deletion and spread it to
    every machine, so backups would vanish on schedule. inbox is still cleaned; it is never
    synced."""
    found = []
    # An unreadable brain folder simply yields what was listed so far.
    with suppress(OSError), os.scandir(brain_root) as listing:
        for entry in listing:
            name = entry.name.strip()
            wanted = name.lower() == 'inbox' or (
                attachments and re.match(_ATTACH_RE, name, re.IGNORECASE)
            )
            if wanted and _is_real_dir(entry):
                found.append(entry.path)
    return found


def _file_stats(root):
    """(path, size, mtime) for every regular file under root, depth first, links not followed."""
    pending = [root]
    while pending:
        # A folder or entry that fails (locked, just removed, no permission) is skipped.
        with suppress(OSError), os.scandir(pending.pop()) as listing:
            for entry in listing:
                with suppress(OSError):
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        info = entry.stat()
                        yield entry.path, info.st_size, info.st_mtime


def scan(dirs):
    """Walk the folders recursively and return [(path, size, mtime)].

    os.scandir rather than glob: glob walks the whole tree before anything can be cut, and the
    stat that comes with a scandir entry is much cheaper than a separate stat per file. A file
    that fails (locked, deleted meanwhile, no permission) is skipped instead of failing the
    whole scan."""
    return [stats for folder in dirs for stats in _file_stats(folder)]


def _remove_all(paths, sizes):
    """Delete the paths and return {"files", "bytes"} for those actually removed.

    A file that cannot go (removed by hand already, held by another process) is left for a later
    round instead of failing this one."""
    removed = freed = 0
    for path in paths:
        with suppress(OSError):
            os.remove(path)
            removed += 1
            freed += sizes.get(path, 0)
    return {'files': removed, 'bytes': freed}


def _clock(now) -> float:
    return float(time.time() if now is None else now)


def _sizes(entries) -> dict:
    return {path: size for path, size, _mtime in entries}


def sweep(brain_root, max_age_days=30, max_mb=300, now=None, attachments=True, giu_path=None):
    """Clean ONE brain's cache. BLOCKING (disk work): call it through asyncio.to_thread.

    attachments=False (image sync on) cleans inbox only, see media_dirs. giu_path lists absolute
    paths to keep (documents attached to a project), see plan_deletions. Returns
    {"files": files deleted, "bytes": bytes freed}."""
    cached = scan(media_dirs(brain_root, attachments=attachments))
    doomed = plan_deletions(cached, _clock(now), max_age_days, max_mb, giu_path=giu_path)
    return _remove_all(doomed, _sizes(cached))


def sweep_staging(staging_root, max_age_days=3, now=None):
    """Clean the temporary staging folder (STATE_DIR/.staging, see main.py), where files pasted or
    uploaded into the chat box wait for the engine to read them.

    This was the fourth place where disk use kept growing; on the dev machine it was bigger than
    attachments (114MB in 62 files, the oldest 27 days old when measured). It lives outside the
    vault, so git never sees it, but it still fills the VPS disk.

    It differs from the brain sweep in two ways, both because staging is pure transit:
      - .md files are NOT spared. Nobody scrolls back to open a staging file (the chat never
        embeds staging paths), so an .md here is litter, not knowledge.
      - Only the age rule applies, no size cap: the default 3 days is strict enough."""
    staged = scan([staging_root])
    doomed = plan_deletions(staged, _clock(now), max_age_days, 0, keep_md=False)
    return _remove_all(doomed, _sizes(staged))
