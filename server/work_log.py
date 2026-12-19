"""Nhật ký chỉ ghi thêm của việc nền đã xong, mỗi bộ não một file.

Phần thống kê trang Công việc (task_stats.py) đếm Naota đã làm gì trong một khoảng ngày bất kỳ. Job
Kanban có sự kiện riêng và loop có nhật ký markdown, nhưng nhắc việc chỉ giữ lần chạy cuối còn theo
dõi trang chỉ có bộ đếm, nên mỗi lần nhắc việc chạy xong và mỗi lần theo dõi trang báo động thêm một
dòng JSON vào đây:

    <brain>/Naota/work-log.jsonl   {"ts": epoch, "kind": "reminder"|"watch", "ref": id, "title": "...",
                                    "status": "ok"|"fail"|"retry"|"stopped", "seconds": n, "mode": "task"|"notify"|...}

Ghi không bao giờ ném lỗi (thống kê không được làm hỏng chính việc nó đếm). File lớn quá MAX_BYTES
thì được cắt lại còn KEEP dòng cuối."""

from __future__ import annotations

import json
import time
from pathlib import Path

FILE = 'work-log.jsonl'
MAX_BYTES = 4_000_000
KEEP = 20000


def path(brain_root: str) -> Path:
    return Path(brain_root) / 'Naota' / FILE


def _entry(kind, ref, title, status, seconds, mode, ts) -> dict:
    entry = {
        'ts': round(float(ts or time.time()), 1),
        'kind': kind,
        'ref': str(ref or '')[:80],
        'title': str(title or '')[:160],
        'status': status,
        'seconds': round(float(seconds or 0), 1),
    }
    if mode:
        entry['mode'] = mode
    return entry


def _trim(log: Path) -> None:
    """Giữ KEEP dòng cuối; ghi qua file tạm rồi thay, để không bao giờ còn nửa file."""
    tail = log.read_text(encoding='utf-8').splitlines()[-KEEP:]
    scratch = log.with_suffix('.tmp')
    scratch.write_text('\n'.join(tail) + '\n', encoding='utf-8')
    scratch.replace(log)


def append(
    brain_root: str,
    kind: str,
    ref: str,
    title: str,
    status: str,
    seconds: float = 0,
    mode: str = '',
    ts: float = 0,
) -> None:
    try:
        log = path(brain_root)
        log.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(_entry(kind, ref, title, status, seconds, mode, ts), ensure_ascii=False)
        with log.open('a', encoding='utf-8') as handle:
            handle.write(line + '\n')
        if log.stat().st_size > MAX_BYTES:
            _trim(log)
    except Exception as error:  # noqa: BLE001
        print(f'[work-log] not written: {type(error).__name__}: {error}')


def _parsed(handle):
    """Các dòng đọc được thành dict; dòng hỏng bị bỏ qua."""
    for raw in handle:
        try:
            yield json.loads(raw)
        except Exception:
            continue


def read(brain_root: str, since: float = 0, until: float = float('inf')) -> list:
    found = []
    try:
        with path(brain_root).open(encoding='utf-8') as handle:
            for entry in _parsed(handle):
                if since <= float(entry.get('ts') or 0) < until:
                    found.append(entry)
    except FileNotFoundError:
        return []
    except Exception as error:  # noqa: BLE001
        print(f'[work-log] unreadable: {type(error).__name__}: {error}')
    return found
