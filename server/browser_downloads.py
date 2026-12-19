"""Files the Browser page saved into a brain: listing, which ones are in use, clean up, delete.

A download is stored as `<brain>/<attachments>/browser/<YYYY-MM-DD>/<name>` (spec
docs/dev/2026-12-trinh-duyet-tren-naota-spec.txt, D9 and 5.9). The attachments folder is chosen
because the brain's git backup already ignores it (git_brain.py): a downloaded .csv full of
customer data must never reach git history. The media sweeper (media_gc) treats attachments/ as
a cache and removes files older than 30 days; `kept_dirs()` is how it learns to leave this folder
alone, since a downloaded report is for the owner to delete, from the Downloads panel.

All of it is plain Python over paths, so the tests need no browser. The disk work blocks, so
callers run it through asyncio.to_thread.
"""

from __future__ import annotations

import contextlib
import os
import re
import time
import unicodedata
from collections.abc import Iterable, Iterator
from pathlib import Path
from urllib.parse import unquote

from media_gc import _ATTACH_RE

SUBDIR = 'browser'  # the downloads folder inside each attachments folder
MAX_LIST = 2000  # most files the panel lists
# Reading every note to learn which files are in use stops at a ceiling, so a brain with a very
# large vault cannot freeze the panel. Past the ceiling every file counts as in use: keeping too
# much is better than deleting a file some note still points to.
MAX_MD_FILES = 5000  # notes
MAX_MD_BYTES = 50 << 20
MAX_NAME = 150  # characters in a saved file name
# Notes under these folders never count as "using" a file: caches, raw chat logs, machine logs.
# A file named only in yesterday's chat transcript is not kept alive by it. Matched lowercase
# against the folder path from the brain root.
_SKIP_REL = ('inbox', 'memory/conversations', 'naota/loop-log', 'naota/learn-log')
_SKIP_NAMES = {'node_modules', '__pycache__'}  # tool folders, never notes
_UNSAFE = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]')  # characters a saved name may not keep
_SHORT_EXT = re.compile(r'[a-z0-9]{1,10}')
_DRIVE_PREFIX = re.compile(r'^[A-Za-z]:')
_LONGEST_KEPT_EXT = 12  # a longer "extension" is just part of the name when trimming
_LOOKBEHIND = 600  # characters before an extension searched for a file name
_DAY_SECONDS = 86400.0
_RESOLVE_ERRORS = (OSError, RuntimeError)


def _is_attachments_name(name: str) -> bool:
    return re.match(_ATTACH_RE, name.strip(), re.IGNORECASE) is not None


def _is_real_dir(entry: os.DirEntry) -> bool:
    """A directory entry that is a folder itself, not a link to one; unreadable entries are not."""
    with contextlib.suppress(OSError):
        return entry.is_dir(follow_symlinks=False)
    return False


def attachments_dirs(brain_root: str | Path) -> list[Path]:
    """Every attachments folder at the top of the brain ("attachments", "Attachments",
    "05 - attachments"): plain "attachments" first, then by name, so every call picks the same.
    A brain folder that cannot be read has none."""
    found: list[Path] = []
    with contextlib.suppress(OSError), os.scandir(Path(brain_root)) as entries:
        found = [
            Path(entry.path)
            for entry in entries
            if _is_real_dir(entry) and _is_attachments_name(entry.name)
        ]
    return sorted(found, key=lambda folder: (folder.name != 'attachments', folder.name.lower()))


def downloads_dir(brain_root: str | Path) -> Path:
    """The folder new downloads go to: <first attachments folder>/browser (not created here)."""
    candidates = attachments_dirs(brain_root) or [Path(brain_root) / 'attachments']
    return candidates[0] / SUBDIR


def _browser_dirs(brain_root: str | Path) -> list[Path]:
    return [folder / SUBDIR for folder in attachments_dirs(brain_root)]


def _resolved(path: Path) -> Path | None:
    """`path` with every link resolved; None when it does not exist or cannot be resolved."""
    with contextlib.suppress(*_RESOLVE_ERRORS):
        return path.resolve(strict=True)
    return None


def _resolved_bases(brain_root: str | Path) -> list[Path]:
    """The browser folders that exist, with links resolved."""
    resolved = (_resolved(folder) for folder in _browser_dirs(brain_root))
    return [folder for folder in resolved if folder is not None]


def kept_dirs(brain_root: str | Path) -> list[str]:
    """The folders media_gc must never touch, as its `giu_path` wants them (absolute, separator
    at the end)."""
    return [f'{os.path.abspath(str(folder))}{os.sep}' for folder in _browser_dirs(brain_root)]


def safe_name(name: str | None) -> str:
    """A file name safe to write: no folders, no control or reserved characters, not hidden,
    not too long."""
    text = unicodedata.normalize('NFC', str(name or '')).replace('\\', '/')
    cleaned = _UNSAFE.sub('_', text.rsplit('/', 1)[-1]).strip().strip('.').strip() or 'download'
    if len(cleaned) <= MAX_NAME:
        return cleaned
    head, dot, ext = cleaned.rpartition('.')
    if dot and 0 < len(ext) <= _LONGEST_KEPT_EXT:
        return f'{head[: MAX_NAME - len(ext) - 1]}.{ext}'
    return cleaned[:MAX_NAME]


def unique_path(folder: str | Path, name: str) -> Path:
    """folder/name, or folder/name (1).ext, (2)... when that one is taken."""
    target = Path(folder)
    if not (target / name).exists():
        return target / name
    head, dot, tail = name.rpartition('.')
    if dot and head:
        stem, suffix = head, (f'.{tail}' if tail else '')
    else:
        stem, suffix = name, ''
    numbered = (target / f'{stem} ({number}){suffix}' for number in range(1, 10000))
    free = next((candidate for candidate in numbered if not candidate.exists()), None)
    return free or target / f'{int(time.time())}-{name}'


def _brain_relative(root, path) -> str:
    return Path(os.path.relpath(path, root)).as_posix()


def _entries(folder: str) -> Iterator[os.DirEntry]:
    """Entries of `folder`; listing stops quietly at the first read error."""
    with contextlib.suppress(OSError), os.scandir(folder) as found:
        yield from found


def _classify(entry: os.DirEntry):
    """('dir', None), ('file', stat) or (None, None) for links, others and unreadable entries."""
    with contextlib.suppress(OSError):
        if entry.is_dir(follow_symlinks=False):
            return 'dir', None
        if entry.is_file(follow_symlinks=False):
            return 'file', entry.stat(follow_symlinks=False)
    return None, None


def _files_under(base: Path) -> Iterator[tuple]:
    """(entry, stat) of every plain file below `base`; folders that cannot be read are skipped."""
    pending = [str(base)]
    while pending:
        for entry in _entries(pending.pop()):
            kind, info = _classify(entry)
            if kind == 'dir':
                pending.append(entry.path)
            elif kind == 'file':
                yield entry, info


def list_downloads(brain_root: str | Path) -> list[dict]:
    """[{path, name, size, mtime}] of every downloaded file, newest first, at most MAX_LIST.
    `path` is relative to the brain root with forward slashes (as the file viewer and notes
    write it)."""
    found = [
        {
            'path': _brain_relative(brain_root, entry.path),
            'name': entry.name,
            'size': info.st_size,
            'mtime': info.st_mtime,
        }
        for base in _browser_dirs(brain_root)
        for entry, info in _files_under(base)
    ]
    found.sort(key=lambda item: (-item['mtime'], item['path']))
    return found[:MAX_LIST]


def _skip_dir(rel_lower: str, folder_name: str) -> bool:
    hidden_or_tooling = folder_name.startswith('.') or folder_name in _SKIP_NAMES
    top_attachments = '/' not in rel_lower and _is_attachments_name(folder_name)
    return hidden_or_tooling or top_attachments or rel_lower in _SKIP_REL


def _note_paths(brain_root) -> Iterator[str]:
    """Every .md file of the brain outside the skipped folders, walking top down."""
    for folder, subdirs, names in os.walk(brain_root):
        here = os.path.relpath(folder, brain_root)
        prefix = '' if here == '.' else Path(here).as_posix().lower() + '/'
        subdirs[:] = [sub for sub in subdirs if not _skip_dir(prefix + sub.lower(), sub)]
        yield from (os.path.join(folder, name) for name in names if name.lower().endswith('.md'))


def _read_head(path: str, limit: int) -> bytes | None:
    """At most `limit` bytes from the start of `path`; None when it cannot be opened or read."""
    with contextlib.suppress(OSError), open(path, 'rb') as handle:
        return handle.read(limit)
    return None


def _note_texts(brain_root) -> Iterator[str | None]:
    """Text of every note that could point to a download; a last None means the ceiling was hit."""
    used_bytes = 0
    for count, path in enumerate(_note_paths(brain_root), start=1):
        if count > MAX_MD_FILES or used_bytes > MAX_MD_BYTES:
            yield None
            break
        raw = _read_head(path, MAX_MD_BYTES - used_bytes + 1)
        if raw is not None:
            used_bytes += len(raw)
            yield raw.decode('utf-8', 'replace')


def _extension_pattern(extensions) -> re.Pattern | None:
    """One regex matching any known extension at its end; longest first so ".tar.gz"-like
    overlaps prefer the longer one."""
    if not extensions:
        return None
    choices = sorted((re.escape(ext) for ext in extensions), key=len, reverse=True)
    return re.compile(r'\.(' + '|'.join(choices) + r')(?![a-z0-9])')


def _mentioned(note: str, pattern, named_by_ext: dict, bare_names: list, used: set) -> None:
    """Add to `used` every not yet used file whose name appears in `note` (already lowercase)."""
    # Only look where a known extension ends, then check the text just before it against each
    # name with that extension: one pass over the note rather than one per downloaded file.
    for hit in pattern.finditer(note) if pattern else ():
        before = note[max(0, hit.start() - _LOOKBEHIND) : hit.end()]
        unquoted = unquote(before) if '%' in before else before
        for lowered, path in named_by_ext[hit.group(1)]:
            if path not in used and (before.endswith(lowered) or unquoted.endswith(lowered)):
                used.add(path)
    used.update(path for lowered, path in bare_names if lowered in note)


def in_use_paths(brain_root, files: list, kept: Iterable = ()) -> tuple[set, bool]:
    """Which downloads are in use: (set of their `path` values, scan_complete).

    A file is in use when it is attached to a project or a chat (`kept`: absolute paths, the set
    the media sweeper keeps) or when a note names it: `![[name]]`, `[x](attachments/browser/...
    /name)`, a URL-encoded link, or just the name. Names are compared case-insensitively, so
    the match leans toward keeping. Hitting the ceiling means not every note was read: then
    every file counts as in use and scan_complete is False.
    """
    pinned = {os.path.normcase(os.path.abspath(str(path))) for path in kept or ()}
    found: set[str] = set()
    named_by_ext: dict = {}
    bare_names = []
    for item in files:
        absolute = os.path.abspath(os.path.join(str(brain_root), item['path']))
        if os.path.normcase(absolute) in pinned:
            found.add(item['path'])
            continue
        lowered = item['name'].lower()
        head, dot, ext = lowered.rpartition('.')
        with_ext = bool(dot and head and _SHORT_EXT.fullmatch(ext))
        group = named_by_ext.setdefault(ext, []) if with_ext else bare_names
        group.append((lowered, item['path']))
    if not (named_by_ext or bare_names):
        return found, True
    pattern = _extension_pattern(named_by_ext)
    for note_text in _note_texts(brain_root):
        if note_text is None:
            return {item['path'] for item in files}, False
        _mentioned(note_text.lower(), pattern, named_by_ext, bare_names, found)
        if len(found) >= len(files):
            break
    return found, True


def listing(brain_root, kept: Iterable = ()) -> dict:
    """What the Downloads panel shows: {files: [{path, name, size, mtime, in_use}], total_bytes,
    scan_complete}."""
    entries = list_downloads(brain_root)
    in_use, complete = in_use_paths(brain_root, entries, kept)
    for item in entries:
        item['in_use'] = item['path'] in in_use
    total = sum(item['size'] for item in entries)
    return {'files': entries, 'total_bytes': total, 'scan_complete': complete}


def plan_cleanup(entries: list, now: float, older_than_days: int) -> tuple[list, int]:
    """(files to delete, how many were kept for being in use). Pure. 0 days means every file;
    a file in use is never chosen."""
    every_age = not older_than_days or older_than_days <= 0
    cutoff = None if every_age else now - older_than_days * _DAY_SECONDS
    old_enough = [entry for entry in entries if cutoff is None or not entry['mtime'] >= cutoff]
    chosen = [entry for entry in old_enough if not entry.get('in_use')]
    return chosen, len(old_enough) - len(chosen)


def _plain_relative(path: str) -> bool:
    """A relative path with no root, drive letter or `..` step."""
    if not path or path.startswith('/') or _DRIVE_PREFIX.match(path):
        return False
    return '..' not in path.split('/')


def _allowed(brain_root, asked) -> Path | None:
    """The real file behind `asked` when it is a plain file inside some attachments/browser/,
    else None."""
    wanted = str(asked or '').replace('\\', '/')
    if not _plain_relative(wanted):
        return None
    candidate = Path(brain_root) / wanted
    real = None
    with contextlib.suppress(*_RESOLVE_ERRORS):
        if not candidate.is_symlink() and candidate.is_file():
            real = candidate.resolve(strict=True)
    inside = real is not None and any(
        real != base and real.is_relative_to(base) for base in _resolved_bases(brain_root)
    )
    return real if inside else None


def _remove(real: Path) -> int | None:
    """Delete one file; its size, or None when it could not be read or removed."""
    with contextlib.suppress(OSError):
        size = real.stat().st_size
        real.unlink()
        return size
    return None


def _prune_empty_parents(start: Path, bases: list[Path]) -> None:
    """Remove now-empty date folders between a deleted file and its browser folder."""
    folder = start
    while folder not in bases and any(folder.is_relative_to(base) for base in bases):
        try:
            folder.rmdir()  # fails (and stops the climb) when the folder is not empty
        except OSError:
            return
        folder = folder.parent


def delete_paths(brain_root, paths: Iterable) -> dict:
    """Delete downloaded files. Only plain files inside attachments/browser/ are accepted, after
    resolving links and `..`; anything else is refused. A date folder left empty goes too.
    {deleted, freed_bytes, refused}."""
    bases = _resolved_bases(brain_root)
    report = {'deleted': [], 'freed_bytes': 0, 'refused': []}
    for asked in paths or ():
        real = _allowed(brain_root, asked)
        size = None if real is None else _remove(real)
        if size is None:
            report['refused'].append(str(asked))
            continue
        report['deleted'].append(str(asked))
        report['freed_bytes'] += size
        _prune_empty_parents(real.parent, bases)
    return report


def cleanup(
    brain_root,
    older_than_days: int,
    kept: Iterable = (),
    dry_run: bool = True,
    now: float | None = None,
    only: Iterable | None = None,
) -> dict:
    """Behind the Clean up button and the daily auto clean. The list is always computed here,
    never accepted from a client. `only` (the paths the owner saw in the preview) can only
    narrow it, so a file that arrived after the preview is kept. Returns {files: [{path, name,
    size}], freed_bytes, kept_in_use, scan_complete} plus `deleted` when files were removed."""
    view = listing(brain_root, kept)
    moment = time.time() if now is None else now
    chosen, kept_count = plan_cleanup(view['files'], moment, older_than_days)
    if only is not None:
        shown = {str(path) for path in only}
        chosen = [item for item in chosen if item['path'] in shown]
    result = {
        'files': [{key: item[key] for key in ('path', 'name', 'size')} for item in chosen],
        'freed_bytes': sum(item['size'] for item in chosen),
        'kept_in_use': kept_count,
        'scan_complete': view['scan_complete'],
    }
    if chosen and not dry_run:
        removed = delete_paths(brain_root, [item['path'] for item in chosen])
        result['deleted'] = len(removed['deleted'])
        result['freed_bytes'] = removed['freed_bytes']
    return result
