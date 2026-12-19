"""Chụp một bản trước khi phần chat team thêm cột vào một kho đã có (spec team-chat-design mục 18).

`task_store.TaskStore` (cột làn `team` của bảng `tasks`) và `sessions.SessionStore` (cột người gửi
của `messages`) gọi `snapshot_once` TRƯỚC khi mở kết nối và chạy migration. Lần đầu mã mới gặp một kho
cũ (có bảng mà chưa có cột đánh dấu), kho được chép nguyên ra `<tên>.pre-<mốc>` bằng backup API của
SQLite (lấy luôn phần còn nằm trong WAL). Đã có bản chụp thì không ghi đè; kho mới tinh thì không chép."""

from __future__ import annotations

import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Callable, Optional

SNAPSHOT_SUFFIX = '.pre-team-chat'


def _snapshot_if(path, suffix: str, is_old: Callable, label: str) -> Optional[Path]:
    """Chép kho `path` ra `<tên><suffix>` khi `is_old(kết nối)` đúng; lỗi chỉ in ra, không chặn mở kho."""
    source_path = Path(path)
    copy_path = source_path.with_name(source_path.name + suffix)
    try:
        nothing_to_do = (
            copy_path.exists() or not source_path.is_file() or source_path.stat().st_size == 0
        )
        if nothing_to_do:
            return None
        with closing(sqlite3.connect(str(source_path), timeout=10)) as source:
            if not is_old(source):
                return None
            partial = copy_path.with_name(copy_path.name + '.tmp')
            with closing(sqlite3.connect(str(partial))) as target:
                source.backup(target)
            os.replace(partial, copy_path)
        return copy_path
    except Exception as error:  # noqa: BLE001 - mất bản chụp còn hơn kho không mở được
        reason = f'{type(error).__name__}: {error}'
        print(f'[{label}] không chụp được {source_path.name}: {reason}', file=sys.stderr)
        return None


def snapshot_once(
    path: Path, table: str, marker_column: str, suffix: str = SNAPSHOT_SUFFIX
) -> Optional[Path]:
    """Chép kho `path` ra `<tên><suffix>` (mặc định `SNAPSHOT_SUFFIX`) khi bảng `table` có mà chưa có cột
    `marker_column`. Trả đường dẫn bản vừa chụp, hay None. T2 dùng `suffix` riêng cho `team.sqlite3`
    (cột mới của reaction)."""

    def lacks_marker(connection) -> bool:
        columns = {row[1] for row in connection.execute(f'PRAGMA table_info({table})').fetchall()}
        return bool(columns) and marker_column not in columns

    return _snapshot_if(path, suffix, lacks_marker, 'team migration')


def snapshot_before_table(
    path: Path, base_table: str, marker_table: str, suffix: str
) -> Optional[Path]:
    """Chép kho `path` ra `<tên><suffix>` lần đầu mã mới gặp kho cũ: có bảng `base_table` mà chưa có
    bảng `marker_table` (T2 dùng cho `conversations.db`, bảng `dm_reactions`). Cùng luật với
    `snapshot_once`."""

    def lacks_table(connection) -> bool:
        query = "SELECT name FROM sqlite_master WHERE type='table'"
        tables = {row[0] for row in connection.execute(query).fetchall()}
        return base_table in tables and marker_table not in tables

    return _snapshot_if(path, suffix, lacks_table, 'migration')
