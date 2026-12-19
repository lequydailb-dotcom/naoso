"""Emoji reactions on personal Zalo, both ways: read the ones customers leave, let the bot leave one.

The rule agreed with the owner: nothing here decides whether a bare reaction needs an answer, that
is learned by the judge; the bot also only reacts when the judge or the Agent says so.

From naota-zalo 1.7.0 the live feed carries every reaction as an entry of type "reaction" that
points at its message, and the tool `zalo_add_reaction` exists. This module supplies:
  - `describe`: the single line the inbox, the judge and the Agent all read for a reaction;
  - `pick`: lifts the bot's own `[CAM_XUC:<name>]` marker out of a reply (Agent turns too,
    private chats included);
  - `NAMES`: the shared menu of reactions the judge and the Agent may choose from.

Answering or reacting is never Naota's own initiative: the judge (group chats in "Tự đánh giá")
or the Agent makes that call."""

import re

import localefmt

MARK = '[CAM_XUC:<tên>]'
# Names follow naota-zalo's `REACTIONS` (src/mcp/reactions.js). The bot may only use the first six,
# Zalo's quick row, so it never reaches for an odd one; every other known name still renders when
# a customer uses it.
EMOJI = dict(
    heart='❤️',
    like='👍',
    haha='😆',
    wow='😮',
    cry='😭',
    angry='😡',
    kiss='😘',
    tears_of_joy='😂',
    rose='🌹',
    broken_heart='💔',
    dislike='👎',
    love='😍',
    confused='😕',
    wink='😉',
    ok='👌',
    peace='✌️',
    thanks='🙏',
    pray='🙏',
    handclap='👏',
    sad='😞',
    big_laugh='😄',
    cool='😎',
)
NAMES = tuple(list(EMOJI)[:6])
# Channels whose transport can place a reaction (`channels.zalo_personal.Transport._tha`).
CHANNELS = ('zalo_personal',)
QUOTE_MAX = 80

_MARKER_RE = re.compile(r'\[\s*cam_xuc\s*:\s*([a-z_]*)\s*\]', re.I)
_TRAILING_BLANKS_RE = re.compile(r'[ \t]+\n')
_EXTRA_NEWLINES_RE = re.compile(r'\n{3,}')

PROMPT_HINT = (
    '\n## Thả cảm xúc vào tin khách\n\n'
    'Bạn được thả một cảm xúc lên tin khách vừa nhắn, như người thật bấm giữ tin trên Zalo:'
    ' thêm một dòng\n'
    f'`[CAM_XUC:<tên>]`, tên là một trong {", ".join(NAMES)}.'
    ' Có thể vừa thả vừa trả lời, hoặc chỉ thả mà\n'
    'không nhắn gì (viết đúng dòng đó và không viết gì khác).'
    ' Tự cân nhắc theo hướng dẫn vai: đừng thả cho\n'
    'mọi tin. Tin dạng "[... thả cảm xúc ...]" là khách thả cảm xúc lên một tin,'
    ' không phải lời khách viết.\n'
)


def emoji_of(name: object) -> str:
    key = str(name or '').strip().lower()
    return EMOJI.get(key, '')


def pick(text: object) -> tuple[str, str | None]:
    """Split a reply into (text without markers, chosen reaction name or None).

    All markers are stripped so none reaches the customer; the earliest one naming a reaction the
    bot is allowed to use is the choice."""
    reply = str(text or '')
    found = [hit.group(1).lower() for hit in _MARKER_RE.finditer(reply)]
    if not found:
        return reply, None
    choice = next((name for name in found if name in NAMES), None)
    cleaned = _TRAILING_BLANKS_RE.sub('\n', _MARKER_RE.sub('', reply))
    return _EXTRA_NEWLINES_RE.sub('\n\n', cleaned).strip(), choice


def _short_quote(text: object) -> str:
    flat = ' '.join(str(text or '').split())
    if len(flat) > QUOTE_MAX:
        flat = flat[: QUOTE_MAX - 1].rstrip() + '…'
    return flat


def describe(who: str, reaction: dict) -> str:
    """One line per reaction, like `[Lan thả cảm xúc ❤️ vào tin bên mình gửi: "Dạ giá 500k ạ"]`.

    The same line serves the inbox, the judge and the Agent, so the bot's name never appears (it
    would read as the customer addressing the bot). `reaction` holds emoji, name, removed,
    target_text and target_side; target_side is "ours" (sent from this account, by bot or owner),
    "self" (the reactor's own message) or the name of a group member."""
    info = reaction or {}
    actor = str(who or '').strip() or localefmt.chu('Khách', 'The customer')
    face = str(info.get('emoji') or '') or emoji_of(info.get('name')) or str(info.get('code') or '')
    if info.get('removed'):
        return localefmt.chu(
            f'[{actor} bỏ cảm xúc {face}]', f'[{actor} removed the reaction {face}]'
        )
    quoted = _short_quote(info.get('target_text'))
    if not quoted:
        return localefmt.chu(
            f'[{actor} thả cảm xúc {face} vào một tin nhắn]',
            f'[{actor} reacted {face} to a message]',
        )
    owner_side = str(info.get('target_side') or '')
    if owner_side == 'ours':
        target_vi, target_en = 'tin bên mình gửi', 'our message'
    elif owner_side and owner_side != 'self':
        target_vi, target_en = f'tin của {owner_side}', f"{owner_side}'s message"
    else:
        return localefmt.chu(
            f'[{actor} thả cảm xúc {face} vào tin: "{quoted}"]',
            f'[{actor} reacted {face} to: "{quoted}"]',
        )
    return localefmt.chu(
        f'[{actor} thả cảm xúc {face} vào {target_vi}: "{quoted}"]',
        f'[{actor} reacted {face} to {target_en}: "{quoted}"]',
    )
