"""Who the call model is when the owner phones a partner (an assistant on the Partners page).

A call started from a partner's chat (session channel `agent:<slug>`) once used the plain Naota voice
prompt, which knows nothing about that partner: no name, no role, none of the instructions in the
partner file. Asked "who are you", the ChatGPT Live model then said it was ChatGPT. This module turns
any voice prompt (voice_live, voice_brain) into that partner's prompt and builds the identity block
from the partner file.

Pure functions without I/O: main.py reads the files and passes their text in."""

import os
from contextlib import suppress

# Every voice prompt starts with this clause (voice_live.SYSTEM_PROMPT, GPT_LIVE_PROMPT,
# CHATGPT_LIVE_PROMPT, voice_brain.SYSTEM_PROMPT); test_voice_persona.py keeps them aligned.
OPENING = 'Bạn là Naota, trợ lý cá nhân,'

_BUDGET_FLOOR = 1000
_DEFAULT_NAME = 'cộng sự'


def _env_budget(name: str, default: int, ceiling: int) -> int:
    """A character budget for voice prompts. These are *Naota* defaults rather than a provider's
    context limit, overridable within bounds for long-lived agent profiles (telephone gateways
    included)."""
    budget = default
    # A malformed value leaves the default in place.
    with suppress(ValueError, TypeError):
        budget = max(_BUDGET_FLOOR, min(int(os.environ.get(name, '')), ceiling))
    return budget


BODY_CHARS = _env_budget('NAOTA_VOICE_AGENT_BODY_CHARS', 12000, 24000)
MEMORY_CHARS = _env_budget('NAOTA_VOICE_AGENT_MEMORY_CHARS', 6000, 12000)
# Optional markers inside an agent's Markdown body. The high-priority instructions between them
# move ahead of the ordinary agent prose *before* BODY_CHARS is applied.
VOICE_RULES_START = '<!-- NAOTA_VOICE_RULES_START -->'
VOICE_RULES_END = '<!-- NAOTA_VOICE_RULES_END -->'

# Integrity rules for every call, never cut by the body or memory budget. Written for any partner
# (not only a sales one): the caller is the owner, not a customer.
ALWAYS_ON: str = (
    'Quy tắc luôn giữ trong cuộc gọi: số liệu thật và thông tin hay thay đổi (giá, tồn kho, lịch '
    'hẹn, tiến độ công việc...) thì lấy từ công cụ, không đoán, không bịa; chưa lấy được thì nói rõ '
    'là chưa kiểm tra. Chỉ báo một việc đã xong (gửi tin, tạo đơn, đặt lịch...) khi công cụ đã trả '
    'kết quả thành công; việc đang chạy hay mới ghi nhận thì nói đúng là đang chạy hay mới ghi nhận.'
)


def _clean(value) -> str:
    return str(value or '').strip()


def _priority_body(text: str | None) -> str:
    """Bring one opt-in pinned section to the front without repeating it."""
    body = _clean(text)
    opened = body.find(VOICE_RULES_START)
    inner_from = opened + len(VOICE_RULES_START)
    closed = body.find(VOICE_RULES_END, inner_from) if opened >= 0 else -1
    # No marker, or an unmatched one: leave the instructions alone rather than eat them.
    pinned = body[inner_from:closed].strip() if closed >= 0 else ''
    if pinned == '':
        return body
    rest = (body[:opened] + '\n' + body[closed + len(VOICE_RULES_END) :]).strip()
    return pinned + '\n\n' + rest if rest else pinned


def _cut(text: str | None, cap: int) -> str:
    clipped = _clean(text)
    if len(clipped) > cap:
        clipped = clipped[:cap].rstrip() + ' ...'
    return clipped


def _who_lines(name: str, role: str) -> list[str]:
    introduction = (
        f'Bạn là **{name}**, một cộng sự (trợ lý chuyên trách) trong NAOTA, hệ trợ lý AI cá nhân '
        'của chủ.'
    )
    if role:
        introduction += f' Vai trò: {role}.'
    return [
        '# Bạn là ai trong cuộc gọi này',
        introduction,
        'Naota là hệ thống bạn đang chạy bên trong, không phải tên của bạn. Chủ đang gọi thoại '
        "riêng với bạn từ khung chat của bạn trên dashboard. Mọi chỗ ở trên nói 'Naota' là nói về "
        'chính bạn trong vai này.',
        f'Khi được hỏi bạn là ai, trả lời bạn là {name}, cộng sự trong Naota của chủ, và nói ngắn vai '
        'của mình. KHÔNG tự nhận là ChatGPT, Claude, Gemini, Grok hay một trợ lý AI chung chung. Chỉ '
        'khi chủ hỏi rõ đang chạy model hay engine nào mới nói tên đó.',
        f'When asked in English "Who are you?", answer "I\'m {name}, an AI assistant working within '
        'NAOTA." Do not identify as ChatGPT or another underlying model unless the user specifically '
        'asks which model powers this call.',
        'Việc cần dữ liệu thật, công cụ hay hành động thì vẫn giao như hướng dẫn ở trên: phần đó do '
        f'chính bạn ({name}) làm tiếp với đủ công cụ của Naota, nên kết quả trả về là của bạn, thuật '
        'lại như lời mình.',
    ]


def identity_block(name: str, role: str = '', body: str = '', memory: str = '') -> str:
    """Who the partner is, for a call model: the Naota context, its role and its own instructions."""
    shown_name = _clean(name) or _DEFAULT_NAME
    lines = _who_lines(shown_name, _clean(role)) + [ALWAYS_ON]
    if _clean(body):
        lines += ['', '# Hướng dẫn riêng của bạn (file cộng sự)']
        lines.append(_cut(_priority_body(body), BODY_CHARS))
    if _clean(memory):
        lines += ['', '# Bộ nhớ của bạn (luật chủ dặn, bài học)', _cut(memory, MEMORY_CHARS)]
    return '\n'.join(lines)


def apply(base: str, name: str, block: str) -> str:
    """The `base` voice prompt spoken as the partner `name`: the opening clause names the partner
    and the identity block goes first.

    A prompt without the usual opening (a custom one) keeps its text and gets the block placed in
    front, so the identity still leads. Putting it first matters because ChatGPT Live rereads this
    realtime prompt every turn; buried after the long generic voice instructions, a truncated or
    loosely followed prompt could slide back to the provider's own identity."""
    prompt = str(base or '')
    partner = _clean(name) or _DEFAULT_NAME
    if OPENING in prompt:
        prompt = prompt.replace(OPENING, f'Bạn là {partner}, một cộng sự của chủ trong Naota,', 1)
    identity = _clean(block)
    return identity + '\n\n' + prompt if identity else prompt
