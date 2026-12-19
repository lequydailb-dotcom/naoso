"""Ai đang lo một cuộc trò chuyện với khách (Chatbot v5, chatbot-v5-spec mục 3).

Mỗi cuộc trò chuyện có đúng một trạng thái, và mọi chỗ trên trang Chatbot đọc chung nó: viền màu
của dòng trong hộp thư, thanh phía trên khung chat, công tắc ở tab Kênh, con số trên các tab. Trình
duyệt không tự suy ra, nên hai chỗ trên màn hình không bao giờ nói khác nhau về cùng một chat.

    who     màu      nghĩa
    you     vàng     "Cần bạn": khách đang chờ mà không ai lo, có người gọi A.I. trong chat chủ
                     chưa cho phép, hoặc A.I. viết sẵn bản nháp đang chờ duyệt
    ai      tím      "A.I. đang lo"
    owner   xanh     "Bạn đang lo" (chủ đã nhận chat, khách không phải chờ)
    log     xám      "Chỉ ghi lại": A.I. không trả lời ở đây (chưa cho phép, không có bot, bot
                     tắt) và không ai đang chờ

`who_code` gọi tên đúng trường hợp để màn hình nói được một câu về nó.

Toàn hàm thuần: nơi gọi đưa vào bản ghi bot, bot có đang chạy không, hàng chờ duyệt, và khách có
đang chờ không (theo luật "cần trả lời" sẵn có của hộp thư, `conversations.can_tra_loi`)."""

from __future__ import annotations

from typing import Iterable, Optional

import chatbot_store

WHO = ('you', 'ai', 'owner', 'log')


def raw_account(conv: dict) -> str:
    """Id tài khoản kênh trần của một dòng hội thoại ("zalo_personal:zalo-1" thành "zalo-1")."""
    joined = str((conv or {}).get('channel_account_id') or '')
    _prefix, colon, rest = joined.partition(':')
    return rest if colon else joined


def _ready_draft(metadata) -> Optional[dict]:
    """Bản nháp A.I. đang chờ duyệt, chỉ khi nó thật sự có chữ."""
    if not isinstance(metadata, dict):
        return None
    draft = metadata.get('draft')
    if isinstance(draft, dict) and str(draft.get('text') or '').strip():
        return draft
    return None


def _unallowed_case(bot, waiting: bool, no_bot_wanted: bool):
    if waiting:
        return 'you', 'waiting'
    if bot:
        return 'log', 'not_allowed'
    return 'log', 'no_bot_wanted' if no_bot_wanted else 'no_bot'


def _classify(*, allowed, called, draft, bot, mode, running, waiting, no_bot_wanted):
    """Cặp (who, who_code), xét theo thứ tự ưu tiên từ trên xuống."""
    if called and not allowed:
        return 'you', 'pending'
    if draft:
        # Bản trả lời A.I. viết đang chờ chủ duyệt, ở chế độ nào cũng vậy (chế độ nháp, hoặc chủ
        # bấm "A.I. trả lời").
        return 'you', 'draft_ready'
    if not allowed:
        return _unallowed_case(bot, waiting, no_bot_wanted)
    if mode == 'human':
        return ('you', 'waiting_you') if waiting else ('owner', 'you')
    if mode == 'draft':
        return 'ai', 'draft_mode'
    if running:
        return 'ai', 'ai'
    return ('you', 'bot_off_waiting') if waiting else ('log', 'bot_off')


def state(
    conv: dict,
    bot: Optional[dict],
    running: bool,
    pending: Optional[dict] = None,
    waiting: bool = False,
    no_bot_wanted: bool = False,
) -> dict:
    """Trả `{"who", "who_code", "ai_allowed", "pending", "draft"}` cho một dòng hội thoại.

    `bot`: bản ghi bot trực chat này (None nếu chat không có bot). `running`: bot đó đang chạy.
    `pending`: {id chat: số lần có người gọi bot ở đó} lấy từ hàng chờ duyệt của bot (chỉ tính lần
    gọi thật, nhóm bot chỉ nhìn thấy thì không tính). `waiting`: khách đang chờ trả lời.
    `no_bot_wanted`: chủ đánh dấu tài khoản kênh này "Không cần bot" (tab Kênh)."""
    row = conv or {}
    chat_id = str(row.get('external_chat_id') or '')
    calls = int((pending or {}).get(chat_id) or 0)
    draft = _ready_draft(row.get('metadata'))
    allowed = False
    if bot:
        chat_type = str(row.get('chat_type') or 'private')
        allowed = bool(chatbot_store.chat_allowed(bot, chat_type, chat_id, raw_account(row)))
    who, code = _classify(
        allowed=allowed,
        called=calls,
        draft=draft,
        bot=bot,
        mode=str(row.get('mode') or 'ai'),
        running=running,
        waiting=waiting,
        no_bot_wanted=no_bot_wanted,
    )
    return {'ai_allowed': allowed, 'pending': calls, 'draft': draft, 'who': who, 'who_code': code}


def count(states: Iterable[dict]) -> dict:
    """Số cuộc trò chuyện của từng `who`, cho bộ lọc nhanh và số trên tab."""
    totals = dict.fromkeys(WHO, 0)
    for item in states:
        who = (item or {}).get('who')
        if who in totals:
            totals[who] += 1
    return totals
