"""Deletes old Codex session logs.

Background
----------
Codex CLI keeps a `rollout-*.jsonl` file for every session, under
`<CODEX_HOME>/sessions/YYYY/MM/DD/` and `archived_sessions/`, and never removes one. Each file
carries all messages, every command the model ran with its full output, plus reasoning and token
counts per turn. Naota makes them pile up quickly: `codex exec` has no system prompt, so Naota
places its whole prompt at the top of each turn's message (claude_cli.CodexCLI._query_exec), and
each background job run on Codex (loops, reminders, Kanban, teams, judges) gets a session file of
its own. One VPS reached tens of GB this way, gaining hundreds of MB a day.

What gets removed
-----------------
Once a day, in the Codex folder of each ChatGPT account (account 1 plus every extra account in
plan_accounts):

- **Age:** a log untouched for `NAOTA_CODEX_LOG_DAYS` days (7 by default) is deleted. A chat that
  resumes its Codex session appends to the same file, so a chat in use keeps its log. A chat idle
  for longer gets re-seeded from Naota's own history on its next turn (the "no rollout found" path
  in claude_cli): one turn of cost, nothing lost.
- **Size:** while a folder's logs still exceed `NAOTA_CODEX_LOG_MAX_GB` (3 by default), the oldest
  are deleted until the rest fits.
- **Kept always:** a log written within the last hour (its session may still be running), and
  anything other than a regular `rollout-*` file under `sessions/` or `archived_sessions/`
  (config, logins, Codex's own databases), symlinks included.

Main refreshes the token statistics (usage_index) just before each run, because they are read
from these files; rows indexed already survive the file's removal.

`NAOTA_CODEX_LOG_CLEANUP=0` disables the whole thing; `NAOTA_CODEX_LOG_DAYS=0` or
`NAOTA_CODEX_LOG_MAX_GB=0` disables one rule. Standard library only: no FastAPI, no main import.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from config import STATE_DIR

REPORT_PATH = STATE_DIR / 'codex_log_janitor.json'
INTERVAL_SECONDS = 24 * 3600

_DAYS_DEFAULT = 7.0
_GB_DEFAULT = 3.0
_SPARE_RECENT_S = 3600
_DAY_S = 86400
_SUBFOLDERS = ('sessions', 'archived_sessions')
_NAME_START = 'rollout-'
_OFF_WORDS = frozenset({'0', 'false', 'off', 'no'})
_UNITS = ('B', 'KB', 'MB', 'GB', 'TB')


def _warn(text: str) -> None:
    print(f'[codex logs] {text}', file=sys.stderr)


def enabled() -> bool:
    """False only when NAOTA_CODEX_LOG_CLEANUP holds an off word."""
    switch = str(os.environ.get('NAOTA_CODEX_LOG_CLEANUP', ''))
    return switch.strip().lower() not in _OFF_WORDS


def _number_from_env(var: str, fallback: float) -> float:
    """A non-negative number from the environment; `fallback` when unset, bad or negative."""
    raw = str(os.environ.get(var, '')).strip()
    parsed = fallback
    with contextlib.suppress(ValueError):
        parsed = float(raw or fallback)
    return parsed if parsed >= 0 else fallback


def keep_days() -> float:
    return _number_from_env('NAOTA_CODEX_LOG_DAYS', _DAYS_DEFAULT)


def max_bytes() -> int:
    gigabytes = _number_from_env('NAOTA_CODEX_LOG_MAX_GB', _GB_DEFAULT)
    return int(gigabytes * 1e9)


def _resolved(folder: Any) -> str:
    shown = str(folder)
    with contextlib.suppress(OSError):
        shown = str(Path(folder).resolve())
    return shown


def _cli_default_home() -> Path:
    configured = (os.environ.get('CODEX_HOME') or '').strip()
    if configured:
        return Path(configured).expanduser()
    return Path.home() / '.codex'


def codex_homes() -> list[Path]:
    """Codex folders of all ChatGPT accounts here: account 1 first, then every extra account."""
    found: list[Path] = []
    try:
        import plan_accounts

        found.append(Path(plan_accounts.default_home('openai-oauth')))
        accounts_root = plan_accounts.root()
        if accounts_root.is_dir():
            extra = (entry / 'codex' for entry in accounts_root.iterdir())
            found.extend(sorted(folder for folder in extra if folder.is_dir()))
    except Exception as exc:  # noqa: BLE001 - use the CLI's own default instead
        _warn(f'accounts: {type(exc).__name__}: {exc}')
        found.append(_cli_default_home())
    unique: dict[str, Path] = {}
    for folder in found:
        unique.setdefault(_resolved(folder), folder)
    return list(unique.values())


def _log_roots(home: Path):
    """The log subfolders of `home` that exist and are real folders, not symlinks."""
    for name in _SUBFOLDERS:
        folder = home / name
        if folder.is_dir() and not folder.is_symlink():
            yield folder


def _log_entry(full_path: str):
    """{path, bytes, mtime} of a regular file, or None (gone, unreadable, a symlink)."""
    entry = None
    with contextlib.suppress(OSError):
        info = os.lstat(full_path)
        if os.path.isfile(full_path) and not os.path.islink(full_path):
            entry = dict(path=full_path, bytes=int(info.st_size), mtime=float(info.st_mtime))
    return entry


def _logs(home: Path) -> list[dict[str, Any]]:
    """All Codex session logs under `home`, least recently written first."""
    entries = []
    for folder in _log_roots(home):
        for parent, _subdirs, names in os.walk(str(folder), followlinks=False):
            for name in names:
                if name.startswith(_NAME_START):
                    entry = _log_entry(os.path.join(parent, name))
                    if entry is not None:
                        entries.append(entry)
    return sorted(entries, key=lambda entry: entry['mtime'])


def _drop_empty_folders(home: Path) -> None:
    """Drop the year/month/day folders left empty by deletions (the log roots themselves stay)."""
    for folder in _log_roots(home):
        walk = os.walk(str(folder), topdown=False, followlinks=False)
        inner = [parent for parent, _subdirs, _names in walk if Path(parent) != folder]
        for parent in inner:
            # rmdir refuses unless the folder is empty, which is the point.
            with contextlib.suppress(OSError):
                os.rmdir(parent)


def _reason_to_drop(age: float, days: float, cap: int, remaining: int) -> str | None:
    """'age', 'size' or None (keep it) for a log `age` seconds old."""
    if age < _SPARE_RECENT_S:
        return None
    if days > 0 and age >= days * _DAY_S:
        return 'age'
    return 'size' if cap > 0 and remaining > cap else None


def plan(home: Path, *, now: float, days: float, cap: int) -> dict[str, Any]:
    """What one folder would lose: logs past the age limit, then the oldest until the rest is
    under the cap."""
    found = _logs(home)
    total = sum(entry['bytes'] for entry in found)
    remaining = total
    doomed: list[dict[str, Any]] = []
    # Sorted oldest first, so the first log too recent or within both limits ends the scan.
    for entry in found:
        age = now - entry['mtime']
        reason = _reason_to_drop(age, days, cap, remaining)
        if reason is None:
            break
        doomed.append(dict(entry, why=reason))
        remaining -= entry['bytes']
    return dict(home=str(home), files=len(found), bytes=total, doomed=doomed, bytes_after=remaining)


def _delete(doomed: list, dry_run: bool) -> tuple[int, int]:
    """(bytes freed, files deleted) for one folder; a dry run only adds the sizes up."""
    freed = deleted = 0
    for entry in doomed:
        if dry_run or _removed(entry['path']):
            freed += entry['bytes']
            deleted += 0 if dry_run else 1
    return freed, deleted


def _removed(path: str) -> bool:
    try:
        os.remove(path)
    except OSError as exc:
        _warn(f'{path}: {exc}')
        return False
    return True


def _folder_summary(outcome: dict, freed: int) -> dict[str, Any]:
    reasons = [entry['why'] for entry in outcome['doomed']]
    return {
        'home': outcome['home'],
        'files': outcome['files'],
        'bytes': outcome['bytes'],
        'removed': len(reasons),
        'freed': freed,
        'by_age': reasons.count('age'),
        'by_size': reasons.count('size'),
    }


def sweep(
    *,
    now: float | None = None,
    dry_run: bool = False,
    homes: Iterable[Path] | None = None,
    days: float | None = None,
    cap: int | None = None,
) -> dict[str, Any]:
    """Run once over all Codex folders and return the report, saving it when files went."""
    moment = time.time() if now is None else now
    age_limit = keep_days() if days is None else days
    size_cap = max_bytes() if cap is None else cap
    targets = codex_homes() if homes is None else list(homes)
    summaries = []
    total_freed = total_deleted = 0
    for target in targets:
        folder = Path(target)
        outcome = plan(folder, now=moment, days=age_limit, cap=size_cap)
        freed, deleted = _delete(outcome['doomed'], dry_run)
        if outcome['doomed'] and not dry_run:
            _drop_empty_folders(folder)
        total_freed += freed
        total_deleted += deleted
        summaries.append(_folder_summary(outcome, freed))
    would_remove = sum(summary['removed'] for summary in summaries)
    outcome_doc = dict(
        at=moment,
        dry_run=dry_run,
        keep_days=age_limit,
        max_bytes=size_cap,
        freed=total_freed,
        removed=would_remove if dry_run else total_deleted,
        folders=summaries,
    )
    if total_deleted and not dry_run:
        _save(outcome_doc)
        _warn(f'removed {total_deleted} session log(s), freed {human(total_freed)}')
    return outcome_doc


def usage() -> dict[str, Any]:
    """How much the Codex logs take in each account folder, with the settings in force."""
    sizes = []
    for folder in codex_homes():
        found = _logs(folder)
        weight = sum(entry['bytes'] for entry in found)
        sizes.append(dict(home=str(folder), files=len(found), bytes=weight))
    return dict(enabled=enabled(), keep_days=keep_days(), max_gb=max_bytes() / 1e9, folders=sizes)


def _save(report: dict[str, Any]) -> None:
    staging = REPORT_PATH.with_suffix('.json.tmp')
    body = json.dumps(report, ensure_ascii=False, indent=2)
    try:
        os.makedirs(REPORT_PATH.parent, exist_ok=True)
        staging.write_text(body, encoding='utf-8')
        staging.replace(REPORT_PATH)
    except OSError as exc:
        _warn(f'report not saved: {exc}')


def last_report() -> dict[str, Any]:
    loaded: dict[str, Any] = {}
    with contextlib.suppress(OSError, ValueError):
        loaded = json.loads(REPORT_PATH.read_text(encoding='utf-8'))
    return loaded


def human(n: int) -> str:
    """A byte count for people: "512 B", "3 KB", "1.4 GB"."""
    amount = float(max(0, int(n or 0)))
    unit = _UNITS[0]
    for unit in _UNITS[:-1]:
        if amount < 1024:
            break
        amount /= 1024
    else:
        unit = _UNITS[-1]
    digits = 0 if unit in ('B', 'KB') else 1
    return f'{amount:.{digits}f} {unit}'
