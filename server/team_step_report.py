"""Báo cáo có cấu trúc ở cuối một bước Work/Help của team.

Bước kết thúc bằng một chỉ thị, cùng dạng với mọi khối NAOTA_TEAM:
    <!-- NAOTA_TEAM: {"op": "done", "outcome": "succeeded", "summary": "...", "files": ["..."]} -->

Ý tưởng lấy từ `worker_done` của Orca: kết quả nói rõ thành hay bại, kèm thân ba câu (đã làm gì,
thấy gì, còn gì). Được hai điều:
- Bước báo `failed` thì dừng việc lại cho chủ xem, chứ không trôi vào bước tổng hợp như thể là kết
  quả ("đừng giấu thất bại trong lời văn"). Như vậy còn đỡ một lượt tổng hợp chỉ để tóm một thất bại.
- Khi câu trả lời đầy đủ dài quá giới hạn ký tự của một đầu vào, bước tổng hợp đọc bản tóm tắt ngắn
  cộng danh sách file, thay vì một đoạn bị cắt giữa chừng (kết luận thường nằm cuối, đúng phần bị cắt).

Bước không có khối này vẫn chạy như cũ: tính là thành công và cả chữ của nó là đầu vào."""

from __future__ import annotations

from typing import Any, Optional

OP = 'done'
OUTCOMES = ('succeeded', 'failed')
SUMMARY_MAX = 800
FILES_MAX = 20
FILE_CHARS = 300
# Gắn vào ghi chú hệ thống của Work/Help (chữ cố định để cache prompt giữ được). Chữ prompt để tiếng
# Việt như các prompt team khác (docs/dev/them-mot-ngon-ngu.md).
HINT = (
    'Kết thúc bước bằng MỘT khối báo cáo: <!-- NAOTA_TEAM: {"op": "done", "outcome": "succeeded", '
    '"summary": "<tối đa 3 câu: đã làm gì, thấy gì, còn gì>", "files": ["<đường dẫn file đã ghi>"]} -->. '
    'Chỉ ghi "outcome": "failed" khi bước KHÔNG làm ra được kết quả dùng được (thiếu quyền, thiếu dữ liệu, lỗi '
    'không vượt qua được); làm được một phần thì vẫn "succeeded" và ghi phần còn lại vào summary. Đừng giấu thất bại '
    'trong lời văn.'
)


def _clean_files(raw) -> list:
    """Danh sách đường dẫn file: bỏ rỗng và trùng, cắt mỗi cái FILE_CHARS, tối đa FILES_MAX cái."""
    if not isinstance(raw, (list, tuple)):
        return []
    kept: list = []
    for entry in raw:
        if len(kept) >= FILES_MAX:
            break
        path = str(entry or '').strip()[:FILE_CHARS]
        if path and path not in kept:
            kept.append(path)
    return kept


def parse(op: Any) -> Optional[dict]:
    """Báo cáo của một chỉ thị `done`, hoặc None khi nó không mang gì dùng được."""
    if not isinstance(op, dict):
        return None
    said = str(op.get('outcome') or '').strip().lower()
    outcome = said if said in OUTCOMES else 'succeeded'
    summary = ' '.join(str(op.get('summary') or '').split())[:SUMMARY_MAX]
    files = _clean_files(op.get('files'))
    empty = not (summary or files)
    if empty and outcome == 'succeeded':
        return None
    return {'outcome': outcome, 'summary': summary, 'files': files}


def take(ops: list, notes: list) -> tuple:
    """Trả (các op còn lại, báo cáo hợp lệ đầu tiên hoặc None). Báo cáo đến sau bị bỏ, kèm ghi chú."""
    others = [op for op in ops if op.get('op') != OP]
    first = None
    for op in ops:
        if op.get('op') != OP:
            continue
        report = parse(op)
        if report is None:
            notes.append("Khối báo cáo 'done' không có nội dung, đã bỏ")
        elif first is not None:
            notes.append('Mỗi bước chỉ báo cáo một lần, đã dùng khối đầu')
        else:
            first = report
    return others, first


def input_text(content: str, report: Optional[dict], limit: int, msg_id: Any) -> str:
    """Phần một bước sau đọc từ kết quả bước trước.

    Vừa giới hạn thì lấy cả chữ; dài quá mà bước có báo cáo (tóm tắt, file) thì lấy báo cáo; còn
    không thì cắt chữ ở `limit` như cũ."""
    text = str(content or '')
    summary = (report or {}).get('summary')
    files = (report or {}).get('files')
    if len(text) <= limit or not (summary or files):
        return text[:limit]
    pieces = [summary or '', 'File: ' + ', '.join(files) if files else '']
    pieces.append(
        f'(Bản tóm tắt của bước; câu trả lời đầy đủ dài {len(text)} ký tự ở tin #{msg_id}.)'
    )
    return ' '.join(piece for piece in pieces if piece)[:limit]
