"""Health check for the npx cache folder an `npx -y <package>` MCP connector runs from.

On its first run of a package npx installs it into `<npm cache>/_npx/<hash>/`; every later run
reuses that folder without looking inside. If the first install is interrupted (the process tree
killed mid-download, the container stopped, a full disk), the folder is left with package
directories that have no package.json. npx still sees the connector's own package.json, takes the
folder as installed and runs it, and Node fails with MODULE_NOT_FOUND on every start. Pressing
Check only respawns npx, which picks the same broken folder again.

Seen on a VPS: `mcp-server-gsc` had `node_modules/ajv` and `node_modules/hono` with no
package.json after the hub killed npx during its first install.

`prepare()` runs just before a stdio session spawns its process. It works out which folder npx
will use and, when that folder is a broken install nobody is writing to, moves it aside so npx
installs the package afresh. A healthy-looking folder, a folder another session of this server is
starting from, and a folder written to in the last few minutes are never touched.

Known limits, each failing safe (the folder then reads as absent or healthy and is never
"repaired" by mistake): the npm cache location is taken only from `npm_config_cache`, `--cache`
and the `cache=` line of ~/.npmrc, and a package interrupted after every one of its own files was
already written still reads as healthy.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Callable, Iterable, Iterator, Mapping, Optional, Sequence, TypeVar

# What package_specs reads from a command line: the package specs and a cache override.
NpxLine = tuple[list[str], Optional[str]]
_T = TypeVar('_T')


def _attempt(default: _T, errors, action: Callable[[], _T]) -> _T:
    """`action()`, or `default` when it raises one of `errors`."""
    try:
        return action()
    except errors:
        return default


NPX_NAMES = {'npx', 'npx.cmd', 'npx.exe', 'npx.ps1'}

# npx flags that take no value. Any other argument that starts with "-" and is not --key=value
# makes the parser give up, because guessing which argument is the package would aim the check
# at the wrong folder.
_VALUELESS_FLAGS = frozenset(
    {
        '-y',
        '--yes',
        '-q',
        '--quiet',
        '-s',
        '--silent',
        '--no',
        '-n',
        '--prefer-offline',
        '--prefer-online',
        '--offline',
        '--no-update-notifier',
        '--ignore-scripts',
        '--no-audit',
        '--no-fund',
    }
)
_LOCAL_SPEC_PREFIXES = ('.', '/', '~', 'file:')
_MISSING = object()

# Two minutes: a folder with an entry newer than that may still be mid-install by a process this
# server knows nothing about (a second Naota, a terminal), so it is left alone.
QUIET_SECONDS = 2 * 60

# How many sessions of this server are starting from each folder right now: two connections can
# run the same package (see claim/release).
_STARTING = Counter()
_STARTING_LOCK = threading.Lock()


def _is_local_spec(spec: str) -> bool:
    """npm hashes a local directory spec by its resolved absolute path; not worth mirroring."""
    drive_letter = len(spec) > 1 and spec[1] == ':'
    return spec.startswith(_LOCAL_SPEC_PREFIXES) or '\\' in spec or drive_letter


class _Unreadable(Exception):
    """The command line has a shape this parser will not guess about."""


def _read_npx_args(items: Sequence[str]):
    """(explicit packages, cache override, first positional); _Unreadable when unsure."""
    specs: list[str] = []
    cache = None
    stream = iter(items)
    for item in stream:
        if item == '--':
            return specs, cache, next(stream, None)
        if item in ('-p', '--package', '--cache'):
            value = next(stream, _MISSING)
            if value is _MISSING:
                raise _Unreadable
            if item == '--cache':
                cache = value
            else:
                specs.append(value)
        elif item.startswith('--package='):
            specs.append(item.partition('=')[2])
        elif item.startswith('--cache='):
            cache = item.partition('=')[2]
        elif item in ('-c', '--call') or item.startswith('--call='):
            raise _Unreadable
        elif not item.startswith('-'):
            return specs, cache, item
        elif item not in _VALUELESS_FLAGS and not (item.startswith('--') and '=' in item):
            raise _Unreadable
    return specs, cache, None


def _is_npx(command) -> bool:
    return Path(str(command or '')).name.lower() in NPX_NAMES


def package_specs(command: Optional[str], args: Optional[Iterable]) -> Optional[NpxLine]:
    """(package specs, cache override) for an npx command line.

    None when the command is not npx, or when the line cannot be read with certainty."""
    try:
        if not _is_npx(command):
            raise _Unreadable
        specs, cache, positional = _read_npx_args([str(item) for item in args or []])
        if not specs:
            if not positional:
                raise _Unreadable
            specs = [positional]
        if any(_is_local_spec(spec) for spec in specs):
            raise _Unreadable
    except _Unreadable:
        return None
    return specs, cache


def _npmrc_cache(home: str) -> Optional[str]:
    """The `cache=` value of ~/.npmrc, if one is set."""
    npmrc = Path(home, '.npmrc')
    text = _attempt('', OSError, lambda: npmrc.read_text(encoding='utf-8', errors='replace'))
    for line in text.splitlines():
        name, equals, value = line.partition('=')
        value = value.strip()
        if equals and value and name.strip().lower() == 'cache':
            return value
    return None


def _default_cache(env: dict, home: str) -> str:
    """npm's own default cache folder for this platform, or '' when no home is known."""
    if os.name != 'nt':
        return os.path.join(home, '.npm') if home else ''
    local = env.get('LOCALAPPDATA') or (os.path.join(home, 'AppData', 'Local') if home else '')
    return os.path.join(local, 'npm-cache') if local else ''


def npx_root(
    env: Optional[Mapping[str, str]] = None, cache_override: Optional[str] = None
) -> Optional[Path]:
    """`<npm cache>/_npx` for the environment the process will be started with."""
    env = dict(os.environ if env is None else env)
    by_lower_name = {name.lower(): value for name, value in env.items()}
    cache = cache_override or by_lower_name.get('npm_config_cache')
    home = env.get('HOME') or env.get('USERPROFILE') or os.path.expanduser('~')
    from_npmrc = _npmrc_cache(home) if home and not cache else None
    cache = cache or from_npmrc or _default_cache(env, home)
    return Path(os.path.expanduser(cache)) / '_npx' if cache else None


def _hash(specs: Sequence[str]) -> str:
    joined = '\n'.join(specs).encode('utf-8')
    return hashlib.sha512(joined).hexdigest()[:16]


def install_dir(packages: Sequence[str], root: Path) -> Path:
    """The folder npx uses: the first 16 hex chars of sha512 over the sorted specs, one per line
    (libnpmexec).

    npm sorts with `localeCompare(b, 'en')`. With several packages, try the two orders that
    collation can produce for plain package names and keep whichever folder exists."""
    orders = [sorted(packages)]
    if len(packages) > 1:
        orders.append(sorted(packages, key=lambda spec: (spec.lower(), spec)))
    existing = (root / _hash(order) for order in orders)
    return next((folder for folder in existing if folder.exists()), root / _hash(orders[0]))


def _sorted_names(folder: Path) -> Optional[list[str]]:
    names = _attempt(None, OSError, lambda: os.listdir(folder))
    return sorted(names) if names is not None else names


def _with_nested(package: Path) -> Iterator[Path]:
    yield package
    yield from _package_dirs(package / 'node_modules')


def _real_dir(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def _package_dirs(node_modules: Path) -> Iterator[Path]:
    # Symlinked entries are skipped: npx installs real folders, and a link back up the tree (a
    # cycle) would make the walk recurse until the path gets too long.
    for name in _sorted_names(node_modules) or ():
        entry = node_modules / name
        skipped = name.startswith('.') or entry.is_symlink()
        if skipped:
            continue
        if name.startswith('@'):
            members = (entry / member for member in _sorted_names(entry) or ())
            for scoped in members:
                if _real_dir(scoped):
                    yield from _with_nested(scoped)
        elif _real_dir(entry):
            yield from _with_nested(entry)


def _resolve(root: Path, start: Path, dep: str) -> Optional[Path]:
    """The folder Node would load `dep` from when required inside `start`, walking up to `root`."""
    here = start
    while True:
        candidate = here / 'node_modules' / dep
        if candidate.is_dir():
            return candidate
        if here == root or root not in here.parents:
            return None
        here = here.parent
        # Climb out of "node_modules/<pkg>" (and "@scope") to the folder that holds them.
        while here != root and (here.name == 'node_modules' or here.name.startswith('@')):
            here = here.parent


def _package_problems(folder: Path, package: Path) -> list[str]:
    label = package.relative_to(folder).as_posix()
    manifest = package / 'package.json'
    if not manifest.is_file():
        return [f'{label}: no package.json']

    def parsed():
        return json.loads(manifest.read_text(encoding='utf-8-sig'))

    meta = _attempt(_MISSING, (OSError, ValueError), parsed)
    if meta is _MISSING:
        return [f'{label}: unreadable package.json']
    found: list[str] = []
    if not isinstance(meta, dict):
        return found
    optional = set((meta.get('optionalDependencies') or {}).keys())
    for dependency in meta.get('dependencies') or {}:
        if dependency in optional:
            continue
        resolved = _resolve(folder, package, dependency)
        if resolved is None:
            found.append(f'{label}: dependency {dependency} missing')
        elif not (resolved / 'package.json').is_file():
            found.append(f'{label}: dependency {dependency} has no package.json')
    return found


def inspect_tree(folder: Path, limit: int = 20) -> list:
    """What npx will not repair on its own: package folders without package.json, and declared
    dependencies that do not resolve. An empty list means healthy, or nothing installed yet."""
    node_modules = folder / 'node_modules'
    found: list[str] = []
    packages = _package_dirs(node_modules) if node_modules.is_dir() else ()
    for package in packages:
        found += _package_problems(folder, package)
        if len(found) >= limit:
            break
    return found


def _mtime(path) -> float:
    return _attempt(0.0, OSError, lambda: os.stat(path).st_mtime)


def _newest_mtime(folder: Path, limit: int = 20_000) -> float:
    """The newest mtime among the folder's directories and its two top-level files.

    Unpacking a package adds entries to the directories it writes into, so directory mtimes
    reveal recent writes without a stat on every file. Bounded: a huge tree only has its first
    `limit` directories looked at."""
    latest = max(0.0, _mtime(folder / 'package.json'), _mtime(folder / 'package-lock.json'))
    walked = os.walk(folder, followlinks=False)
    for count, (directory, _subdirs, _files) in enumerate(walked, 1):
        latest = max(latest, _mtime(directory))
        if count >= limit:
            break
    return latest


def claim(folder: Optional[str]) -> None:
    """A session of this server is starting from `folder`: it must not be moved meanwhile."""
    if folder:
        with _STARTING_LOCK:
            _STARTING[folder] += 1


def release(folder: Optional[str]) -> None:
    if folder:
        with _STARTING_LOCK:
            _STARTING[folder] -= 1
            if _STARTING[folder] < 1:
                del _STARTING[folder]


def _remove_old_broken(root: Path, older_than: float = 60 * 60) -> None:
    """Best effort: delete `<hash>.broken-<ts>` folders an earlier repair could not finish
    deleting (a Windows file lock)."""
    cutoff = time.time() - older_than
    for name in _sorted_names(root) or ():
        prefix, marker, stamp = name.partition('.broken-')
        if marker and len(prefix) == 16 and stamp.isdigit() and int(stamp) < cutoff:
            shutil.rmtree(root.joinpath(name), ignore_errors=True)


def _in_use(folder: Path) -> bool:
    with _STARTING_LOCK:
        busy = str(folder) in _STARTING
    return busy


def prepare(
    command: str,
    args: Optional[Iterable],
    env: Optional[Mapping[str, str]] = None,
    quiet_seconds: float = QUIET_SECONDS,
) -> dict:
    """Check the npx folder this command will use, and move it aside when it is a broken install.

    Returns {"state": ..., "dir": ..., "problems": [...]}, where state is one of:
      skipped  - not npx, or a command line this parser cannot read with certainty
      absent   - not installed yet, so npx downloads the package (a cold start)
      ok       - installed, with nothing missing
      busy     - broken, yet possibly being written right now, so it is left as is
      repaired - broken, and moved aside so npx installs it again (also a cold start)
      error    - broken, but the move failed (permissions), so it is left as is
    """
    line = package_specs(command, args)
    root = npx_root(env, line[1]) if line else None
    if root is None:
        return {'state': 'skipped'}
    folder = install_dir(line[0], root)
    report: dict = {'dir': str(folder)}
    if not os.path.exists(folder):
        return dict(report, state='absent')
    faults = inspect_tree(folder)
    if len(faults) == 0:
        return dict(report, state='ok')
    report['problems'] = faults[:5]
    if _in_use(folder) or time.time() - _newest_mtime(folder) < quiet_seconds:
        return dict(report, state='busy')
    aside = folder.with_name(f'{folder.name}.broken-{int(time.time())}')
    try:
        folder.replace(aside)
    except OSError as problem:
        return dict(report, state='error', error=f'{type(problem).__name__}: {problem}')
    shutil.rmtree(str(aside), ignore_errors=True)
    _remove_old_broken(root=root)
    summary = '; '.join(faults[:3])
    print(
        f'[npx cache] {folder.name}: broken install moved aside ({summary}),'
        ' npx will install it again',
        file=sys.stderr,
    )
    return dict(report, state='repaired')


# --- Stale package metadata -----------------------------------------------------------------
# With `--prefer-offline` npm trusts the package list ("packument") it cached on an earlier run,
# however old. Once the connector's package asks for a dependency version published after that
# run (naota-zalo 1.16.0 wants zca-js@^2.4.0 while the list cached by an older connector home
# stops at 2.3.x), npm answers ETARGET "No matching version found" on every start, and Check only
# respawns the same command. One start with `--prefer-online` refreshes the cached list; later
# starts return to `--prefer-offline`.
# Whole words only: a stack trace naming `deleteTarget` must not read as ETARGET, because
# zalo_cli reruns the command when it does.
_STALE_METADATA = re.compile(r'\b(?:etarget|notarget)\b|no matching version found', re.IGNORECASE)
_REFRESH_NEXT: set = set()
_REFRESH_LOCK = threading.Lock()


def stale_metadata(text: object) -> bool:
    """Did npm fail because its cached package list has no version satisfying a range?"""
    return _STALE_METADATA.search(str(text or '')) is not None


def online_args(args: Optional[Iterable]) -> list:
    """The command line with `--prefer-offline` swapped for `--prefer-online`.

    Without that flag it comes back unchanged (npm then judges its cache freshness itself)."""
    swapped = {'--prefer-offline': '--prefer-online'}
    return [swapped.get(str(item), item) for item in args or []]


def want_online(key: Optional[str]) -> None:
    """Make the next start of `key` (a connection, a connector home) fetch fresh metadata."""
    if key:
        with _REFRESH_LOCK:
            _REFRESH_NEXT.add(key)


def online_pending(key: Optional[str]) -> bool:
    if not key:
        return False
    with _REFRESH_LOCK:
        return key in _REFRESH_NEXT


def online_done(key: Optional[str]) -> None:
    """A start went through: back to `--prefer-offline` for `key`."""
    with _REFRESH_LOCK:
        _REFRESH_NEXT.discard(key)
