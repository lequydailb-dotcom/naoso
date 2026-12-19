"""Dọn các câu Whisper TỰ BỊA đã lọt vào kho hội thoại.

Chỉ xem, KHÔNG sửa gì:           .venv/Scripts/python tools/don_ao_giac_stt.py
Sửa thật (tự sao lưu DB trước):  .venv/Scripts/python tools/don_ao_giac_stt.py --xoa

Bộ lọc `stt.loc_ao_giac` chỉ chặn từ lúc nghe trở về sau; những tin đã lọt vào kho trước đó vẫn nằm
trong hội thoại và vẫn được nạp làm ngữ cảnh cho các lượt sau. Công cụ này quét lại kho bằng ĐÚNG
bộ lọc đó, với hai cách xử lý cố ý khác nhau:
  - tin chỉ toàn câu bịa: XOÁ hẳn dòng;
  - tin có câu bịa DÍNH vào lời thật: chỉ cắt phần bịa, GIỮ nguyên lời người dùng.
Chỉ xét tin `role = 'user'`, vì lời trợ lý không đi qua Whisper.

Mặc định chỉ xem. Thêm `--xoa` mới sửa, và trước khi sửa luôn chép DB ra
`conversations.db.bak-aogiac-<thời điểm>` nằm cạnh DB gốc."""

from __future__ import annotations

import shutil
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'server'))

import sessions  # noqa: E402
import stt  # noqa: E402

# Độ dài tối đa một đoạn khi in ra màn hình.
PREVIEW_CHARS = 110


def preview(text: str) -> str:
    flat = ' '.join(str(text or '').split())
    if len(flat) > PREVIEW_CHARS:
        return flat[: PREVIEW_CHARS - 1] + '…'
    return flat


def find_hallucinations(conn):
    """Quét tin người dùng; trả (số tin đã quét, tin cần xoá, tin cần cắt).

    Mỗi tin là (id, session_id, chữ gốc, chữ sau khi lọc)."""
    rows = conn.execute(
        "SELECT id, session_id, content FROM messages WHERE role = 'user'"
    ).fetchall()
    to_delete, to_trim = [], []
    for row in rows:
        original = str(row['content'] or '')
        stripped = original.strip()
        if not stripped:
            continue
        cleaned = stt.loc_ao_giac(original)
        if cleaned == stripped:
            continue
        bucket = to_trim if cleaned else to_delete
        bucket.append((row['id'], row['session_id'], original, cleaned))
    return len(rows), to_delete, to_trim


def report(db, scanned: int, to_delete, to_trim) -> None:
    print(f'Kho: {db}')
    print(f'Đã quét {scanned} tin của người dùng.')
    print(f'  Chỉ toàn câu bịa (sẽ XOÁ):      {len(to_delete)}')
    print(f'  Câu bịa dính lời thật (sẽ CẮT): {len(to_trim)}')
    for message_id, session_id, original, _cleaned in to_delete:
        print(f'  [xoá  #{message_id} {session_id[:8]}] {preview(original)}')
    for message_id, session_id, original, cleaned in to_trim:
        print(f'  [cắt  #{message_id} {session_id[:8]}] {preview(original)}')
        print(f'        còn lại:            {preview(cleaned)}')


def apply_fixes(conn, db: Path, to_delete, to_trim) -> None:
    stamp = time.strftime('%Y%m%d-%H%M%S')
    backup = db.with_name(f'{db.name}.bak-aogiac-{stamp}')
    shutil.copy2(db, backup)
    print(f'\nĐã sao lưu: {backup}')
    with conn:
        conn.executemany('DELETE FROM messages WHERE id = ?', [(entry[0],) for entry in to_delete])
        conn.executemany(
            'UPDATE messages SET content = ? WHERE id = ?',
            [(entry[3], entry[0]) for entry in to_trim],
        )
    print(f'Xong: xoá {len(to_delete)} tin, cắt {len(to_trim)} tin.')


def main() -> int:
    write = '--xoa' in sys.argv[1:]
    db_path = sessions.DB_PATH
    if not db_path.exists():
        print(f'Không thấy kho hội thoại: {db_path}')
        return 1

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    scanned, to_delete, to_trim = find_hallucinations(conn)
    report(db_path, scanned, to_delete, to_trim)

    if not (to_delete or to_trim):
        print('\nKho sạch, không có gì để dọn.')
    elif not write:
        print('\nMới chỉ XEM. Chạy lại kèm --xoa để sửa thật (DB sẽ được sao lưu trước).')
    else:
        apply_fixes(conn, db_path, to_delete, to_trim)
        conn.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
