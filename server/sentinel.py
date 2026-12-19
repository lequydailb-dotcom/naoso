"""Read-only health check that folds scattered failures into a short list of issues.

Naota records failures in five places: blocked Kanban jobs, reminders that errored, loops that
paused themselves, webhooks whose last run failed, and open incidents. Each normally appears only
on its own card. This scan reads them all, treats failures with the same cause (error text with
ids and numbers masked) as one issue, and ranks issues by how often they happened. An expired Zalo
token is then one line counted 14 times, not 14 cards spread over three pages.

No model is involved and nothing is written: SQLite opens with mode=ro and JSON files are only
read. It runs in the server (GET /sentinel/scan) or standalone (`python tools/sentinel.py`), so it
also works while the server is down. Every location is passed in; nothing is imported from the
server.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Iterable, List, Optional

WINDOW_S = 24 * 3600
EXAMPLES_PER_ISSUE = 3
SIGNATURE_CHARS = 140

_VOLATILE_ID = re.compile(r'\b(?:[0-9a-f]{8,}|[A-Za-z]+_[0-9a-f]{6,})\b', re.I)
_DIGITS = re.compile(r'\d+')
_WHITESPACE = re.compile(r'\s+')

_KANBAN_QUERY = (
    'SELECT id, brain_root, title, block_kind, block_reason, updated_at FROM tasks '
    "WHERE status IN ('blocked', 'failed') AND updated_at >= ? "
    # Waiting for the owner, a plan limit, or a failed acceptance check are not faults.
    "AND block_kind NOT IN ('needs_input', 'limit', 'acceptance_failed')"
)
_LIVE_INCIDENT = ('open', 'retrying', 'needs_you')
_EXAMPLE_FIELDS = ('source', 'ref', 'brain', 'title', 'at')


def signature(error: str) -> str:
    """Grouping key for an error: first line, ids and numbers masked, lower case, trimmed."""
    text = str(error or '').strip()
    head = text.splitlines()[0] if text else ''
    head = _DIGITS.sub('#', _VOLATILE_ID.sub('*', head))
    key = _WHITESPACE.sub(' ', head).strip().lower()[:SIGNATURE_CHARS]
    return key if key else '(no error text)'


def _load_json(path: Path) -> Optional[object]:
    try:
        raw = path.read_text(encoding='utf-8')
        return json.loads(raw)
    except (OSError, ValueError):
        return None


def _list_in(path: Path, key: str) -> list:
    """`data[key]` of a JSON object file, or [] when the file is missing or not an object."""
    data = _load_json(path)
    if not isinstance(data, dict):
        return []
    return data.get(key, [])


def _failure(source, ref, brain, title, error, at) -> dict:
    return {
        'source': source,
        'ref': ref,
        'brain': brain,
        'title': title,
        'error': error,
        'at': float(at or 0),
    }


def kanban_failures(state_dir: Path, since: float) -> List[dict]:
    db_path = Path(state_dir) / 'kanban.sqlite3'
    if not db_path.exists():
        return []
    try:
        conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=2)
        try:
            rows = conn.execute(_KANBAN_QUERY, (since,)).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    return [
        _failure('kanban', task_id, brain, title, reason or kind or '', updated)
        for task_id, brain, title, kind, reason, updated in rows
    ]


def reminder_failures(brains: Iterable[Path], since: float) -> List[dict]:
    found = []
    for brain in brains:
        for item in _list_in(Path(brain) / 'Naota' / 'reminders.json', 'reminders'):
            if not item.get('error'):
                continue
            fired = float(item.get('fired_at') or 0)
            if fired < since:
                continue
            title = item.get('label') or str(item.get('text') or '')[:80]
            found.append(
                _failure('reminder', item.get('id'), str(brain), title, item.get('error'), fired)
            )
    return found


def _loop_error(state: dict) -> str:
    return state.get('auto_paused_reason') or state.get('last_summary') or 'loop failed'


def loop_failures(brains: Iterable[Path]) -> List[dict]:
    found = []
    for brain in brains:
        states = _load_json(Path(brain) / 'Naota' / 'loop-state.json')
        if not isinstance(states, dict):
            continue
        for slug, state in states.items():
            if not isinstance(state, dict):
                continue
            troubled = state.get('auto_paused_reason') or int(state.get('fail_streak') or 0) > 0
            if troubled:
                found.append(
                    _failure(
                        'loop', slug, str(brain), slug, _loop_error(state), state.get('last_run')
                    )
                )
    return found


def webhook_failures(state_dir: Path, since: float) -> List[dict]:
    found = []
    for hook in _list_in(Path(state_dir) / 'webhooks.json', 'hooks'):
        for run in hook.get('history') or []:
            if run.get('status') != 'failed':
                continue
            if float(run.get('at') or 0) < since:
                continue
            found.append(
                _failure(
                    'webhook',
                    hook.get('id'),
                    hook.get('brain', ''),
                    hook.get('name', ''),
                    run.get('result', ''),
                    run.get('at'),
                )
            )
    return found


def open_incidents(state_dir: Path) -> List[dict]:
    incidents = _list_in(Path(state_dir) / 'incidents.json', 'incidents')
    return [entry for entry in incidents if entry.get('status') in _LIVE_INCIDENT]


def _group(failures: List[dict]) -> List[dict]:
    """Fold failures by signature; most frequent first, then most recent."""
    by_key: dict = {}
    for item in failures:
        key = signature(item['error'])
        issue = by_key.get(key)
        if issue is None:
            issue = by_key[key] = {
                'signature': key,
                'count': 0,
                'sources': set(),
                'examples': [],
                'first_at': item['at'],
                'last_at': item['at'],
                'error': str(item['error'])[:300],
            }
        issue['count'] += 1
        issue['sources'].add(item['source'])
        issue['first_at'] = min(issue['first_at'], item['at'])
        issue['last_at'] = max(issue['last_at'], item['at'])
        if len(issue['examples']) < EXAMPLES_PER_ISSUE:
            issue['examples'].append({field: item[field] for field in _EXAMPLE_FIELDS})
    ranked = sorted(by_key.values(), key=lambda issue: (-issue['count'], -issue['last_at']))
    for issue in ranked:
        issue['sources'] = sorted(issue['sources'])
    return ranked


def scan(
    state_dir: Path, brains: Iterable[Path], now: Optional[float] = None, window_s: float = WINDOW_S
) -> dict:
    """Run one scan: {"scanned_at", "window_h", "issues", "counts", "incidents"}."""
    moment = time.time() if now is None else float(now)
    since = moment - window_s
    brain_paths = [Path(item) for item in brains]
    failures = [
        *kanban_failures(state_dir, since),
        *reminder_failures(brain_paths, since),
        *loop_failures(brain_paths),
        *webhook_failures(state_dir, since),
    ]
    per_source: dict = {}
    for item in failures:
        per_source[item['source']] = per_source.get(item['source'], 0) + 1
    return {
        'scanned_at': moment,
        'window_h': round(window_s / 3600, 1),
        'issues': _group(failures),
        'counts': per_source,
        'incidents': len(open_incidents(state_dir)),
    }


def to_markdown(report: dict) -> str:
    stamp = time.strftime('%Y-%m-%d %H:%M', time.localtime(report['scanned_at']))
    out = [f'# Naota health scan ({stamp})', '']
    issues = report['issues']
    if not issues:
        out.append(f'No failures in the last {report["window_h"]} hours.')
    for issue in issues:
        out.append(f'- **{issue["count"]}x** [{", ".join(issue["sources"])}] {issue["error"]}')
        out.extend(
            f'  - {sample["source"]} {sample["ref"]}: {sample["title"]}'
            for sample in issue['examples']
        )
    if report.get('incidents'):
        out.extend(['', f'Open incidents: {report["incidents"]}'])
    return '\n'.join(out) + '\n'
