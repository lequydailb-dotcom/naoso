"""The "Tự đánh giá" (self-judging) mode of a dedicated bot inside a GROUP chat.

Normally a bot only speaks in a group when someone calls it (a tag, or a reply to one of its
messages). The owner wanted one more mode: nobody needs to tag it, the bot itself spots a message
worth answering, meaning a QUESTION its documents can answer, and only then speaks up. Members
chatting among themselves get silence.

The checks run cheapest first, and any check that rejects stops there without spending a model turn:

  1. `nhin_nhu_cau_hoi` (here, plain code): does the message look like a question or a request for
     help? Deliberately lenient, because the heavy lifting comes later; it only drops the obvious.
  2. Document lookup (`chatbot_grounding.thu_thap`, run in `chatbot_runtime._answer`): does any part
     of the bot's brain match the question? That is what "a topic the Agent can answer" means:
     backed by the owner's documents, not by the model's general knowledge. Answering a whole
     group from general memory is the quickest way for a bot to invent something about a course.
  3. One model turn, told that "nobody called you": the Agent may still answer `[IM_LANG]` if, on
     reading, it should stay out of it.

The old caps on self-replies (per group, per person, a pause between two) are gone: the judge and
the model decide when to speak. Stepping aside while someone types by hand on this account remains,
in the transport layer, since only it knows who is talking in the chat.

A tag or a reply skips all this: being called by name is a clear request, answered as in a private chat."""

import re

import chatbot_grounding

_MIN_CHARS = 8
_MIN_WORDS = 3

_LINK_RE = re.compile(r'(?:https?://|www\.)\S+', re.I)
# Words that signal a question or a plea for help, WITHOUT diacritics (many customers type without
# them). This is only the rough first gate.
_ASKING_RE = re.compile(
    r'\b(?:sao|nao|dau|gi|bao nhieu|bao gio|khi nao|luc nao|the nao|tai sao|vi sao|'
    r'cach|huong dan|giup|hoi|loi|khong duoc|khong chay|khong vao|khong thay|khong mo|'
    r'ai biet|ai co|chi giup|nho)\b'
    r'|\bco\b.*\bkhong\b\s*$'
)
_QUESTION_MARKS = ('?', '？')

# reason code -> (Vietnamese, English). The three quota codes (het_han_muc, het_han_nguoi,
# vua_tra_loi) are no longer emitted; their wording stays so older bot logs still read as text.
_READABLE_REASONS = {
    'khong_co_tai_lieu': (
        'Có vẻ là câu hỏi nhưng tài liệu của bot không có phần nào khớp, nên bot im.',
        "Looks like a question, but nothing in the bot's documents matches, so the bot stayed quiet.",
    ),
    'het_han_muc': (
        'Bot đã tự trả lời đủ số lần cho nhóm này trong giờ vừa qua.',
        'The bot has already auto-replied the maximum number of times in this group this past hour.',
    ),
    'het_han_nguoi': (
        'Người này đã được bot tự trả lời đủ số lần trong giờ vừa qua.',
        'The bot has already auto-replied to this person the maximum number of times this past hour.',
    ),
    'vua_tra_loi': (
        'Bot vừa tự trả lời trong nhóm này, chờ một chút mới trả lời tiếp.',
        'The bot just auto-replied in this group; it waits a moment before replying again.',
    ),
}


def ly_do_de_doc(ma: str) -> str:
    """Human wording for a skip reason code; unknown codes come back unchanged."""
    wording = _READABLE_REASONS.get(ma)
    if wording is None:
        return ma
    import localefmt

    return localefmt.chu(*wording)


def _is_private(meta: dict) -> bool:
    return str(meta.get('chat_type') or 'private') == 'private'


def can_danh_gia(cfg: dict, meta: dict) -> bool:
    """Is this a group message nobody addressed to the bot, while the bot runs in self-judging mode?

    Only the exact value "auto" turns it on; anything odd (old records, a bad hand edit) falls back
    to "only when called", because wrongly enabling it lets the bot butt into every group message
    under a real person's name."""
    info = meta or {}
    if _is_private(info) or (cfg or {}).get('reply_when') != 'auto':
        return False
    addressed = info.get('mentioned') or info.get('reply_to_bot')
    # A member joining is an event for the Agent's own rules, not a question to judge.
    return not addressed and not info.get('member_join')


def nhin_nhu_cau_hoi(text: str) -> tuple[bool, str]:
    """Check 1: does the message read like a question or a request for help?

    Returns (passes, reason code when it does not)."""
    message = str(text or '').strip()
    if not message:
        return False, 'trong'
    if message.startswith('@'):
        # It opens by tagging someone other than the bot (a bot tag is handled as being called):
        # one member is talking to another.
        return False, 'goi_nguoi_khac'
    without_links = _LINK_RE.sub(' ', message).strip()
    too_short = len(without_links) < _MIN_CHARS
    if too_short and _LINK_RE.search(message):
        return False, 'chi_co_link'
    if too_short or len(without_links.split()) < _MIN_WORDS:
        return False, 'qua_ngan'
    has_mark = any(mark in without_links for mark in _QUESTION_MARKS)
    plain = chatbot_grounding._bo_dau(without_links).lower()
    if has_mark or _ASKING_RE.search(plain):
        return True, ''
    return False, 'khong_phai_cau_hoi'


def private_escalation(cfg: dict, meta: dict) -> bool:
    """In a PRIVATE 1-1 turn, may the bot keep quiet and alert the owner about a hard question?

    Background: self-judging once covered group messages only, while a private chat was always
    answered, guess or not. In this mode a private chat gains a third outcome beside replying and
    [IM_LANG]: the Agent writes [BAO_CHU], nothing is sent, and the owner hears about it in the
    Naota bell. Like `can_danh_gia` it needs exactly "auto"; an odd value keeps the old behaviour.

    Bug fixed: a bot on a channel without groups (Messenger, Zalo OA) could never select
    "Tự đánh giá", so it could never hold back on a hard private question. Every bot form now has
    its own `escalate_private` tick that decides; a bot never ticked either way (None) keeps the
    rule above."""
    if not _is_private(meta or {}):
        return False
    settings = cfg or {}
    choice = settings.get('escalate_private')
    if choice is None:
        return settings.get('reply_when') == 'auto'
    return choice is True
