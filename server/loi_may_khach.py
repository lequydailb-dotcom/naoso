"""Flight recorder for dashboard errors: JavaScript failures in the user's browser, kept on the server.

Why: a customer once reported "it froze" with a screenshot, and only rebuilding the scene from that
picture showed the page had received an HTML error page instead of JSON. A browser-side error lives
only in that one browser; unless someone screenshots it nobody ever sees it. dashboard/loi-may-khach.js
catches `error` and `unhandledrejection` and posts them here; the Health page (health-panel.js)
lists them grouped.

Bounded so the recorder cannot grow without end: errors are grouped by (message, file, line), at
most 100 groups are kept (oldest dropped), one post carries at most 20 errors, and every field is
cut to a fixed length. Only technical data is stored (message, file, line, stack, browser), never
chat content."""

import hashlib
import json
import time
from pathlib import Path
from threading import Lock

import config as cfgmod

TOI_DA_NHOM: int = 100  # groups kept
TOI_DA_MOI_LUOT: int = 20  # errors taken from one post

_FILE_NAME = 'client_errors.json'
# Field caps, in characters.
_CAP_VERSION = 40
_CAP_AGENT = 200
_CAP_MESSAGE = 500
_CAP_SOURCE = 200
_CAP_KIND = 20
_CAP_STACK = 2000
_CAP_PAGE = 60

_store_lock = Lock()


def _store_path() -> Path:
    return Path(cfgmod.STATE_DIR) / _FILE_NAME


def _load() -> list:
    try:
        data = json.loads(_store_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        data = None
    return data if isinstance(data, list) else []


def _save(groups: list) -> None:
    target = _store_path()
    staging = target.with_suffix('.tmp')
    staging.write_text(json.dumps(groups, ensure_ascii=False), encoding='utf-8')
    staging.replace(target)


def _text(value, cap: int) -> str:
    return ('' if value is None else str(value))[:cap]


def _count(value) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = 0
    return number if number > 0 else 0


def _seq(group: dict) -> int:
    return group.get('seq') or 0


def _group_key(message: str, source: str, line: int) -> str:
    digest = hashlib.sha1(f'{message}|{source}|{line}'.encode('utf-8'))
    return digest.hexdigest()[:16]


def _usable(reports: list):
    """Yield (report, trimmed message) for each report that is a dict with a message."""
    for report in reports:
        if isinstance(report, dict):
            message = _text(report.get('msg'), _CAP_MESSAGE).strip()
            if message:
                yield report, message


def ghi(payload: dict, ua: str = '') -> int:
    """Take one post {version, errors: [...]}; returns how many errors were recorded."""
    recorded = 0
    reports = payload.get('errors') if isinstance(payload, dict) else None
    if not isinstance(reports, list):
        return recorded
    version = _text(payload.get('version'), _CAP_VERSION)
    agent = _text(ua or payload.get('ua'), _CAP_AGENT)
    stamp = int(time.time())
    with _store_lock:
        groups = _load()
        valid = [group for group in groups if isinstance(group, dict)]
        by_key = {group.get('key'): group for group in valid}
        # "Newest" is ordered by a rising counter, not by seconds, so two errors in the same second
        # still sort correctly.
        counter = max((int(group.get('seq') or 0) for group in valid), default=0)
        for report, message in _usable(reports[:TOI_DA_MOI_LUOT]):
            source = _text(report.get('src'), _CAP_SOURCE)
            line = _count(report.get('dong'))
            key = _group_key(message, source, line)
            group = by_key.get(key)
            if group is None:
                group = dict(
                    key=key,
                    msg=message,
                    src=source,
                    dong=line,
                    cot=_count(report.get('cot')),
                    loai=_text(report.get('loai'), _CAP_KIND),
                    stack=_text(report.get('stack'), _CAP_STACK),
                    count=0,
                    first_at=stamp,
                )
                by_key[key] = group
                groups.append(group)
            counter += 1
            group.update(
                count=int(group.get('count') or 0) + 1,
                last_at=stamp,
                seq=counter,
                version=version,
                ua=agent,
                trang=_text(report.get('trang'), _CAP_PAGE),
            )
            recorded += 1
        if recorded:
            groups.sort(key=_seq)
            _save(groups[-TOI_DA_NHOM:])
    return recorded


def danh_sach() -> list[dict]:
    """Every error group, newest first."""
    with _store_lock:
        groups = _load()
    return sorted(groups, key=_seq, reverse=True)


def xoa_het() -> None:
    with _store_lock:
        try:
            _store_path().unlink()
        except OSError:  # already gone, or not removable: nothing more to do
            pass
