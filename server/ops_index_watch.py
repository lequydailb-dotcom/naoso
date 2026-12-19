"""Keep the operations index (Naota/index.md) of every brain up to date, rebuilding only on change.

The scheduler used to rebuild the index every 30 s, but only for brains the loop scheduler knew:
the default brain and any brain that had ever held a loop or a reminder. Every other brain kept
the index from the day it was made, so it read "0 agents" while the brain grew to 18, and an AI
checking it for duplicates was led astray.

Rebuilding all brains on each tick would cure that, at the price of parsing every agent,
workflow, skill and plugin manifest over and over, more with each brain added. Instead:

- Every sweep takes a cheap SIGNATURE of the index inputs using stat calls alone; nothing is read
  or parsed. Adding, deleting or renaming a file changes its folder's mtime, and editing one
  changes its own mtime and size.
- Only brains whose signature changed are rebuilt, at most `max_rebuilds` per sweep, oldest
  rebuild first, so a wave of edits across many brains is spread over several ticks rather than
  one long one.
- Inputs the signature cannot notice (say, a plugin tool that only shows while a per-brain
  setting is on) are caught by `refresh_s`: once that long has passed a brain is rebuilt anyway.
  `rebuild_naota_index` still writes only when something changed, so an idle refresh leaves the
  disk alone.

Nothing here knows main.py: the caller supplies how to sign one brain, how to sign what all
brains share, and how to rebuild one brain, which keeps it testable on plain folders."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable
from contextlib import ExitStack, suppress
from hashlib import blake2b
from pathlib import Path
from threading import Lock
from time import monotonic

MAX_REBUILDS_PER_SWEEP = 4
REFRESH_S = 30 * 60

# Where skills may live, in skill_router._READ_BASES order; a disabled one is in
# <base>/.disabled/<slug>.
SKILL_BASES = ('skills', '.claude/skills', '.agents')
# The files that mark a folder as a plugin, the same set plugins_host signs.
PLUGIN_FILES = ('plugin.yaml', 'plugin.yml', 'plugin.py', '__init__.py')
_SKILL_MANIFEST = ('SKILL.md',)


class _Parts(list):
    """The list of stat facts a signature is hashed from."""

    def stat(self, path, keep_missing: bool = True) -> None:
        """(path, mtime_ns, size); a missing path adds (path, None) unless keep_missing is off."""
        info = None
        with suppress(OSError):
            info = os.stat(path)
        if info is not None:
            self.append((str(path), info.st_mtime_ns, info.st_size))
        elif keep_missing:
            self.append((str(path), None))

    def md_folder(self, folder) -> None:
        """The folder (adds, removes, renames) and each .md file right inside it (edits)."""
        if folder:
            self.stat(folder)
            with suppress(OSError):
                self.extend(sorted(_markdown_stats(folder)))

    def manifests(self, folder, names: tuple[str, ...]) -> None:
        """The folder and the manifest in each subfolder (skills/<slug>/SKILL.md,
        plugins/<slug>/plugin.yaml)."""
        subfolders = None
        if folder:
            self.stat(folder)
            with suppress(OSError), os.scandir(folder) as listing:
                subfolders = sorted(entry.path for entry in listing if entry.is_dir())
        for sub in subfolders or ():
            for name in names:
                self.stat(os.path.join(sub, name), keep_missing=False)


def _markdown_stats(folder) -> list:
    """All (path, mtime_ns, size) of .md files in `folder`; raises OSError if it cannot be read."""
    stats = []
    with os.scandir(folder) as listing:
        for entry in listing:
            if entry.name.endswith('.md') and entry.is_file():
                info = entry.stat()
                stats.append((entry.path, info.st_mtime_ns, info.st_size))
    return stats


def brain_signature(root, agents_dir, workflows_dir, plugins_dir: Path | None = None) -> str:
    """A signature of one brain's index inputs: equal signatures mean nothing listed in the index
    changed on disk."""
    base = Path(root)
    naota = base / 'Naota'
    parts = _Parts()
    parts.md_folder(agents_dir)
    parts.md_folder(workflows_dir)
    for skills in SKILL_BASES:
        parts.manifests(base / skills, _SKILL_MANIFEST)
        parts.manifests(base / skills / '.disabled', _SKILL_MANIFEST)
    parts.md_folder(naota / 'loops')
    # A loop that paused itself shows up in the index.
    parts.stat(naota / 'loop-state.json')
    parts.manifests(plugins_dir, PLUGIN_FILES)
    # An index deleted or hand-edited has to be written again.
    parts.stat(naota / 'index.md')
    return blake2b(repr(list(parts)).encode('utf-8'), digest_size=16).hexdigest()


def _quietly(work, *args):
    """work(*args), or None when it raises."""
    with suppress(Exception):
        return work(*args)


def _no_shared_signature() -> None:
    return None


class IndexWatcher:
    """Per brain, the signature seen at its last rebuild and the time of that rebuild."""

    def __init__(
        self,
        signature_of: Callable[[str], str],
        rebuild: Callable[[str], dict],
        shared_signature: Callable[[], object] = _no_shared_signature,
        max_rebuilds: int = MAX_REBUILDS_PER_SWEEP,
        refresh_s: float = REFRESH_S,
        clock: Callable[[], float] = monotonic,
    ):
        self._signature_of, self._rebuild, self._shared = signature_of, rebuild, shared_signature
        self._limit = max(1, int(max_rebuilds))
        self._refresh_s, self._clock = refresh_s, clock
        self._seen: dict[str, tuple[object, float]] = {}
        # Sweeps run on a worker thread; two must never overlap.
        self._busy = Lock()

    def _sign(self, brain: str, shared) -> tuple | None:
        """(shared, own) signature of a brain, or None when signing it failed."""
        with suppress(Exception):
            return shared, self._signature_of(brain)

    def sweep(self, brains: Iterable[str]) -> list[str]:
        """Rebuild the brains whose index inputs changed or whose refresh is due; returns them."""
        with ExitStack() as release_later:
            if self._busy.acquire(blocking=False):
                release_later.callback(self._busy.release)
                return self._sweep_locked(brains)
        return []

    def _sweep_locked(self, brains: Iterable[str]) -> list[str]:
        shared = _quietly(self._shared)
        started = self._clock()
        current: dict[str, tuple] = {}
        for brain in brains:
            if brain not in current:
                current[brain] = self._sign(brain, shared)
        for forgotten in set(self._seen) - set(current):
            del self._seen[forgotten]
        pending = []
        for brain, signature in current.items():
            last = self._seen.get(brain)
            stale = last is None or last[0] != signature or started - last[1] >= self._refresh_s
            if signature is not None and stale:
                pending.append((float('-inf') if last is None else last[1], brain))
        pending.sort(key=lambda item: item[0])
        done = []
        for _when, brain in pending[: self._limit]:
            outcome = _quietly(self._rebuild, brain)
            if isinstance(outcome, dict) and outcome.get('ok'):
                # Signed AFTER the rebuild, which may itself have rewritten index.md. A failed
                # rebuild is not remembered, so the next sweep tries it again.
                signature = self._sign(brain, shared)
                if signature is not None:
                    self._seen[brain] = (signature, started)
                done.append(brain)
        return done
