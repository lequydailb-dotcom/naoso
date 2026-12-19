"""Skill usage telemetry kept in a sidecar file: which skills are really used.

The file is <brain>/Naota/skill-usage.json, next to Naota/loop-state.json, following Naota's existing rule that
runtime state lives apart and belongs to the server (see self_improve.py). It is NOT written into SKILL.md
frontmatter: the brain is a git repository, so every use would create a junk commit and invite conflicts with
files people write by hand.

The signal only points one way. The counter is bumped solely by the naota_use_skill tool (mcp_hub). Claude Code
also loads skills natively from the mirror in <brain>/.claude/skills without passing through that tool, so:

- use_count > 0 means the skill was certainly used;
- use_count == 0 means there is no evidence either way. Never conclude the skill is useless, never switch it off
  or archive it automatically. The stale label is only a hint shown to people, who decide for themselves.

Every function is best effort: a missing, damaged or unwritable sidecar yields an empty result and work goes on.
A broken sidecar must never break a skill call.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

# A skill with no recorded use that is older than this many days gets the "not seen in use" label. The margin is
# generous on purpose: a new skill may simply not have met its trigger yet (a rule borrowed from Hermes).
SKILL_STALE_AFTER_DAYS = 30
_DAY_S = 86400

# read-modify-write of the sidecar is serialised within this process
_WRITE_LOCK = threading.Lock()


def usage_path(brain_root) -> Path:
    return Path(brain_root).joinpath('Naota', 'skill-usage.json')


def read_usage(brain_root) -> dict:
    """The sidecar as {slug: record}; {} when it is missing, unreadable or not a JSON object. Never raises."""
    try:
        target = usage_path(brain_root)
        if not target.is_file():
            return {}
        loaded = json.loads(target.read_text(encoding='utf-8'))
    except Exception:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _replace_file(target: Path, text: str) -> None:
    """Write `text` to a temp file beside `target`, fsync it, then os.replace it into place (an atomic rename on the
    same drive). The temp file is removed if anything fails."""
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, staging = tempfile.mkstemp(
        dir=str(target.parent), prefix='.skill-usage-', suffix='.tmp'
    )
    try:
        with os.fdopen(handle, 'w', encoding='utf-8') as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(staging, target)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(staging)
        raise


def _count_of(record: dict) -> int:
    """The record's use_count, with a damaged value (for example the text "abc") read as 0."""
    try:
        return int(record.get('use_count', 0) or 0)
    except (TypeError, ValueError):
        return 0


def _fresh_record(now: float, created_by: str) -> dict:
    return {
        'use_count': 0,
        'created_at': now,
        'created_by': created_by,
        'first_used_at': None,
        'last_used_at': None,
        'pinned': False,
    }


def bump(brain_root, slug: str, created_by: str = '') -> None:
    """Count one use of a skill. Best effort: every error is swallowed and only logged to stderr.
    Call it where the mcp_hub _skill handler succeeds, never for an unknown slug.

    This function BLOCKS: it holds the lock while reading, writing and fsyncing the file. Calling it straight
    from an async handler stalls the event loop, so async callers should hand it to a thread
    (asyncio.to_thread or run_in_executor).
    """
    name = str(slug or '').strip()
    if not name:
        return
    try:
        now = time.time()
        with _WRITE_LOCK:
            usage = read_usage(brain_root)
            record = usage.get(name)
            if not isinstance(record, dict):
                record = _fresh_record(now, created_by)
            # a damaged count restarts from 0 and is overwritten right here, so the record heals itself
            record['use_count'] = _count_of(record) + 1
            record['last_used_at'] = now
            for stamp in ('first_used_at', 'created_at'):
                if not record.get(stamp):
                    record[stamp] = now
            usage[name] = record
            _replace_file(usage_path(brain_root), json.dumps(usage, ensure_ascii=False, indent=2))
    except Exception as exc:
        print(f'[skill usage] bump {name}: {type(exc).__name__}: {exc}', file=sys.stderr)


def is_stale(rec: dict, skill_md_mtime: Optional[float], now: Optional[float] = None) -> bool:
    """Pure function. True means "no use seen and old enough", for display only, never for switching off.

    Rules:
    - a pinned skill is never stale;
    - a skill with use_count > 0 is never stale, however old last_used_at is (native loads are invisible here,
      so last_used_at cannot be trusted as evidence of disuse);
    - with no created_at (skills older than this feature) the SKILL.md mtime is used instead; with neither, the
      answer is False, since there is nothing to judge by.
    A damaged use_count counts as 0 and the age rule still applies.
    """
    record = rec if isinstance(rec, dict) else {}
    if record.get('pinned') or _count_of(record) > 0:
        return False
    born = record.get('created_at') or skill_md_mtime
    if not born:
        return False
    current = time.time() if now is None else now
    return current - float(born) > SKILL_STALE_AFTER_DAYS * _DAY_S
