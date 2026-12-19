"""Tên hiển thị của một bộ não, tách riêng khỏi thư mục của nó.

Mọi nơi gọi bộ não theo THƯ MỤC: "brain" là `<BRAINS_DIR>/Brain Default`, bộ não khác là
`path:<thư mục tuyệt đối>`. Địa chỉ đó nằm trong trình duyệt, chatbot, lời nhắc, vòng lặp, việc
Kanban, phiên chat, bản sao lưu git (bia mộ, đường dẫn gương) và trong các link Naota ghi vào note
và chat (`/brains/<thư mục>/wiki/x.md`). Đổi tên thư mục sẽ âm thầm cắt đứt tất cả, nên dashboard
chưa bao giờ cho đổi, và Brain Default thì không đổi tên được.

Vì thế đổi tên chỉ đổi một NHÃN. Thư mục và mọi địa chỉ, link dựa trên nó giữ nguyên. Nhãn nằm
ngay trong bộ não (`Naota/brain.json`), nên sao lưu git mang nó tới mọi máy dùng chung bộ não, và
bộ não chép sang bản cài khác vẫn giữ tên."""

from __future__ import annotations

import json
import os
from pathlib import Path

MAX_LEN = 60
FILE = Path('Naota') / 'brain.json'


def _label_file(root) -> Path:
    return Path(root, FILE)


def _folder_name(root) -> str:
    return Path(str(root)).name


def _load(path: Path) -> dict:
    """Nội dung brain.json dạng dict; thiếu file, hỏng JSON hay không phải object thì {}."""
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def clean(label) -> str:
    """Một dòng, bỏ ký tự điều khiển, dài tối đa MAX_LEN ký tự."""
    single_line = ' '.join(str(label or '').split())
    printable = ''.join(filter(str.isprintable, single_line))
    return printable[:MAX_LEN].strip()


def read(root) -> str:
    """Nhãn đặt cho bộ não này, hoặc "" khi chưa đặt (lúc đó tên thư mục là tên)."""
    return clean(_load(_label_file(root)).get('name'))


def display(root) -> str:
    """Tên để gọi bộ não: nhãn của nó, không có thì tên thư mục."""
    return read(root) or _folder_name(root)


def _save(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(path.name + '.tmp')
    staging.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    os.replace(staging, path)


def write(root, label) -> str:
    """Đặt nhãn rồi trả về tên đang hiện. Nhãn rỗng hoặc trùng tên thư mục thì xoá nhãn.

    Các khoá khác đã có trong file được giữ, để thiết lập nào lưu sau này ở đó không mất vì đổi tên."""
    path = _label_file(root)
    wanted = clean(label)
    data = _load(path)
    if wanted and wanted != _folder_name(root):
        data['name'] = wanted
    else:
        data.pop('name', None)
    if data:
        _save(path, data)
    elif path.exists():
        path.unlink()
    return display(root)


def _sibling_brains(brains_dir, except_root):
    """Các thư mục bộ não trong `brains_dir`, bỏ thư mục ẩn và bỏ `except_root`."""
    excluded = Path(str(except_root)).resolve() if except_root else None
    for entry in Path(brains_dir).iterdir():
        if entry.is_dir() and not entry.name.startswith('.'):
            if excluded is None or entry.resolve() != excluded:
                yield entry


def taken_by(brains_dir, label, except_root=None) -> str | None:
    """Thư mục của bộ não khác đang hiện dưới tên này (không phân biệt hoa thường), hoặc None.

    Hai bộ não cùng tên trong ô chọn thì chỉ còn cách đoán mới phân biệt được."""
    target = clean(label).casefold()
    if not target:
        return None
    try:
        siblings = _sibling_brains(brains_dir, except_root)
        return next((entry.name for entry in siblings if display(entry).casefold() == target), None)
    except OSError:
        return None
