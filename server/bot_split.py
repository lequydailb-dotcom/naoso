"""Gửi câu trả lời của bot thành vài tin chat ngắn thay cho một khối dài.

Yêu cầu: bot được quyết định nhắn khách nhiều tin ngắn thay vì một tin dài khó đọc. Agent tự quyết:
nó viết một dòng chỉ có `SPLIT_MARK` giữa các tin, kênh gửi mỗi phần thành một tin riêng. Naota không
bao giờ tự tách (dòng trống trong một tin là chuyện viết bình thường), chỉ làm theo dấu.

Kênh nào gửi các phần riêng nằm trong bảng năng lực `CHANNELS` (trước chỉ có Zalo cá nhân, nên khách
Messenger, Zalo OA và Telegram nhận một khối dài). Ở mọi nơi khác (cả hộp thư, nhật ký bot, bản nháp
cho chủ, chuỗi bình luận công khai) dấu biến thành dòng trống, nên không bao giờ tới tay khách dưới
dạng chữ. Cùng bảng này quyết định gợi ý trong prompt (`chatbot_runtime.build_bot_prompt`) và bước
ghép của một lượt (`chatbot_runtime._make_answer_fn`), nên hai chỗ không bao giờ lệch nhau."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List

SPLIT_MARK = '[TACH_TIN]'
# Hơn số này đọc như tin rác: phần thừa được gộp vào tin cuối.
MAX_PARTS = 4
# Số giây giữa hai phần, để chúng tới đúng thứ tự và trông như người đang gõ.
PART_PAUSE_S = 1.2
_MARKER = re.compile(r'\s*\[\s*tach_tin\s*\]\s*', re.I)
_PARAGRAPH = '\n\n'


@dataclass(frozen=True)
class ChannelCaps:
    """Đường gửi của một kênh làm gì với câu trả lời của bot.

    `split`: gửi mỗi phần thành một tin riêng. `max_len`: độ dài chữ tối đa một tin mang được; phần dài
    hơn bị đường gửi cắt ở đoạn, dòng hay dấu cách (mỗi đường gửi đọc giới hạn ở đây). `markup`: định
    dạng hiện thế nào: "zalo" (đậm, nghiêng, màu), "markdown" (Telegram MarkdownV2), "plain" (bỏ dấu)."""

    split: bool
    max_len: int
    markup: str


CHANNELS: Dict[str, ChannelCaps] = {
    # Chừa chỗ cho "@Tên" khi tag trong nhóm; Zalo từ chối chữ gần 2000 ký tự.
    'zalo_personal': ChannelCaps(split=True, max_len=1500, markup='zalo'),
    # Zalo cho 2000 ký tự mỗi tin.
    'zalo_oa': ChannelCaps(split=True, max_len=1900, markup='plain'),
    # Messenger cho 2000, chừa phần đếm ký tự nhiều byte.
    'messenger': ChannelCaps(split=True, max_len=1900, markup='plain'),
    # 4096 trừ phần dành cho ký tự thoát của MarkdownV2.
    'telegram': ChannelCaps(split=True, max_len=3500, markup='markdown'),
}
# Chuỗi bình luận công khai (Facebook `cmt:`, Instagram `igc:`, xem messenger_bot): một câu trả lời là
# một lời đáp dưới một bình luận, không bao giờ là một loạt lời đáp.
COMMENT_PREFIXES = ('cmt:', 'igc:')
# Giữ cho nơi gọi có từ trước khi có bảng: các kênh có tách.
SPLIT_CHANNELS = tuple(name for name, caps in CHANNELS.items() if caps.split)


def splits(channel: Any, chat_id: Any = '') -> bool:
    """Câu trả lời trên kênh này, trong chat này, có được gửi thành nhiều tin không."""
    caps = CHANNELS.get(str(channel or ''))
    if caps is None or not caps.split:
        return False
    return not str(chat_id or '').startswith(COMMENT_PREFIXES)


PROMPT_HINT = f"""
## Nhắn nhiều tin ngắn

Khách đọc trên điện thoại. Khi câu trả lời có từ hai ý trở lên (ví dụ báo giá rồi gợi ý thêm), bạn được
tách thành nhiều tin ngắn như người thật nhắn: đặt một dòng chỉ có `{SPLIT_MARK}` giữa các tin, tối đa
{MAX_PARTS} tin. Mỗi tin một ý, vài câu. Câu trả lời chỉ có một ý thì gửi một tin, không cần tách.
"""


def has_mark(text: Any) -> bool:
    return _MARKER.search(str(text or '')) is not None


def parts(text: Any, max_parts: int = MAX_PARTS) -> List[str]:
    """Các tin của một câu trả lời, bỏ phần rỗng, tối đa `max_parts` (phần thừa gộp vào tin cuối)."""
    pieces = [piece.strip() for piece in _MARKER.split(str(text or ''))]
    kept = list(filter(None, pieces))
    if len(kept) <= max_parts:
        return kept
    head, overflow = kept[: max_parts - 1], kept[max_parts - 1 :]
    return [*head, _PARAGRAPH.join(overflow)]


def joined(text: Any) -> str:
    """Câu trả lời thành MỘT tin: mỗi dấu thành một dòng trống. Cho kênh và bản ghi không tách."""
    if has_mark(text):
        return _PARAGRAPH.join(parts(text, max_parts=10**6))
    return str(text or '')


def outgoing(text: Any, split: bool = True) -> List[str]:
    """Các tin đường gửi của bot phát đi cho một câu trả lời.

    `split` thì mỗi phần một tin, không thì MỘT tin với mỗi dấu thành dòng trống (chuỗi bình luận
    công khai). Đằng nào cũng không có dấu nào tới tay khách dưới dạng chữ."""
    body = str(text or '')
    if not has_mark(body):
        return [body]
    if not split:
        return [joined(body)]
    return parts(body) or ['']
