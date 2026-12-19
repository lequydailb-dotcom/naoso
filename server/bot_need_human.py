"""Bot tự nói bằng lời của nó rằng cần một người vào.

Trước đây một lượt bot chỉ bị tính là "bí" (tab "Bot bí", chuông "cần người") khi câu trả lời chứa một
trong danh sách cụm từ cố định (`chatbot_runtime._DAU_BI`). Shop nào để Agent nói khác đi ("Mình sẽ
gửi cho quản lý") là mất cả tab lẫn chuông. Giờ chính model của bot quyết định, ngay trong lượt đó,
trên cùng engine và model với câu trả lời, không tốn thêm lời gọi nào và không thêm cài đặt nào.

Cách chạy:
  - prompt của mọi bot mang `PROMPT_HINT`: khi cần một người vào, model vẫn viết câu trả lời cho
    khách rồi thêm một dòng ẩn ở cuối, `<!-- NAOTA_NEED_HUMAN: <lời nhắn cho chủ> -->`;
  - `pick` gỡ mọi dấu như vậy khỏi câu trả lời trên mọi kênh, để không dấu nào tới tay khách, và giữ
    lời nhắn đầu tiên cho chủ;
  - runtime của chatbot đánh dấu lượt đó là bí và rung chuông của chủ với lời nhắn ấy.

Danh sách cụm từ vẫn còn làm đường lùi lặng lẽ cho Agent không bao giờ viết dấu."""

from __future__ import annotations

import re
from typing import Any, Optional, Tuple

TAG = 'NAOTA_NEED_HUMAN'
NOTE_MAX = 500

# Tên dấu, chấp nhận cả cách viết lệch: NAOTA NEED HUMAN, naota-need-human...
_NAME = r'NAOTA[ _-]?NEED[ _-]?HUMAN'
# Phần mở đầu tuỳ chọn: dấu ` và `<!--` (một tới ba gạch).
_OPENER = r'`?(?:<!-{1,3}\s*)?'
# Dấu viết đúng: `<!-- NAOTA_NEED_HUMAN: lời nhắn -->`, hoa thường gì cũng được, dấu hai chấm và phần mở
# tuỳ chọn. Chỉ đóng ở `-->`, nên lời nhắn có "size M -> L" không bị cắt đôi.
_MARK_RE = re.compile(_OPENER + _NAME + r'\s*:?(.*?)-{2,3}>`?', re.I | re.S)
# Thứ còn lại sau các dấu viết đúng: một dấu không bao giờ đóng. Bỏ từ nó tới hết, vì phần sau là lời
# nhắn cho chủ mà model quên đóng, và hướng dẫn đã dặn đặt dấu ở cuối cùng.
_OPEN_RE = re.compile(_OPENER + _NAME + r'.*\Z', re.I | re.S)
_HEAD_RE = re.compile('^' + _OPENER + _NAME + r'\s*:?', re.I)
_ANY_RE = re.compile(_NAME, re.I)
_CLOSER_TAIL = re.compile(r'-{1,3}>`?\s*\Z')
_LONE_OPENER_TAIL = re.compile(r'<!-{1,3}\s*\Z')

PROMPT_HINT = f"""
## When a person must step in

If you cannot fully handle this message yourself and someone from the business has to step in (information you do
not have, a decision only the owner can make such as a special price, a refund, a complaint or a booking, or the
customer asks for a person), still write your reply to the customer the way your instructions say, then add ONE
hidden line at the very end:
<!-- {TAG}: <a short message to the owner: who the customer is, what they need, what you already told them> -->
The customer never sees that line: Naota removes it and passes your message to the owner. Leave it out when you
answered the message fully, and do not add it again for later messages about the same matter.
"""


def _note(raw: str) -> str:
    """Lời nhắn cho chủ: bỏ phần đóng thừa ở cuối, gộp khoảng trắng, cắt ở NOTE_MAX."""
    trimmed = _CLOSER_TAIL.sub('', str(raw or '').strip())
    return ' '.join(trimmed.split())[:NOTE_MAX]


def _tidy(reply: str) -> str:
    # một phần mở `<!--` còn trơ trọi ở cuối
    reply = _LONE_OPENER_TAIL.sub('', reply.rstrip())
    reply = re.sub(r'[ \t]+\n', '\n', reply)
    return re.sub(r'\n{3,}', '\n\n', reply).strip()


def pick(text: Any) -> Tuple[str, Optional[str]]:
    """(câu trả lời đã bỏ mọi dấu cần người, lời nhắn cho chủ hoặc None khi không có dấu nào).

    "" nghĩa là có dấu mà không có lời nhắn. Dấu nào cũng bị gỡ khỏi câu trả lời, đúng dạng hay
    không, nên không dấu nào tới tay khách."""
    original = str(text or '')
    if not _ANY_RE.search(original):
        return original, None
    notes = [_note(found.group(1)) for found in _MARK_RE.finditer(original)]
    reply = _MARK_RE.sub('', original)
    unclosed = _OPEN_RE.search(reply)
    if unclosed:
        notes.append(_note(_HEAD_RE.sub('', unclosed.group(0).strip())))
        reply = reply[: unclosed.start()]
    first_note = next(filter(None, notes), '')
    return _tidy(reply), first_note
