"""Let a Page's bot send one private message to a Facebook or Instagram commenter.

The owner could already do this by hand with "Message privately" in the inbox (Meta Private
Replies, see `routes/conversations.py`). A Page can now let its bot do the same, so a commenter
asking for details gets them in their inbox and a bot saying "check your messages" has really
sent something. It stays off until the Page enables it on its Connections card.

Flow:
  - `messenger_bot.comment_note` tells the model it may add one line
    `[PRIVATE_REPLY: <message>]`;
  - `pick` removes every such marker from the answer (nothing private is ever posted in
    public) and keeps the first message;
  - the chatbot runtime forwards that message as `private_reply`, only on comment turns of a
    Page that allows it;
  - the Messenger transport delivers it BEFORE the public answer and logs it in the inbox
    (`messenger_bot`). Since 2026-12-06 the order guarantees a public "check your messages"
    appears only after delivery; on failure the owner is alerted and can still write from
    the inbox.

Meta permits a single private reply per comment, within 7 days. A repeat fails with error
10900 (Instagram may also give -1 with an "already replied" text); the transport treats that
as done and moves on quietly."""

import re
from typing import Any

MARK = '[PRIVATE_REPLY: <message>]'
MAX_LEN = 2000  # longest text Messenger accepts in one message

_PREFIX = r'\[\s*private[ _-]?reply\s*:'
# A well-formed marker: its closing bracket is the last thing on the line.
_WELL_FORMED = re.compile(_PREFIX + r'\s*(.*?)\]\s*(?=\n|$)', re.IGNORECASE | re.DOTALL)
# Anything that merely starts like a marker, closed or not.
_ANY_MARKER = re.compile(_PREFIX + r'[^\]]*\]?', re.IGNORECASE)
_SPACE_BEFORE_NEWLINE = re.compile(r'[ \t]+\n')
_EXTRA_BLANK_LINES = re.compile(r'\n{3,}')


def _first_message(text: str) -> str | None:
    bodies = (found.group(1).strip() for found in _WELL_FORMED.finditer(text))
    first = next((body for body in bodies if body), None)
    return first[:MAX_LEN] if first else None


def _strip_markers(text: str) -> str:
    # Well-formed markers first, then any broken leftover, so none can leak into public.
    public = _ANY_MARKER.sub('', _WELL_FORMED.sub('', text))
    public = _SPACE_BEFORE_NEWLINE.sub('\n', public)
    return _EXTRA_BLANK_LINES.sub('\n\n', public).strip()


def pick(text: Any) -> tuple[str, str | None]:
    """Split a bot answer into (public text without markers, private message or None).

    Every marker is removed whether or not it is used, so nothing meant to be private shows
    under a public comment. A marker closes at the `]` ending its line, which lets the message
    itself contain brackets such as a link label."""
    answer = str(text or '')
    if _ANY_MARKER.search(answer) is None:
        return answer, None
    return _strip_markers(answer), _first_message(answer)


_NOTE_TEMPLATE = (
    'You MAY send this person ONE private message in {where}: add a separate line '
    '`[PRIVATE_REPLY: <the full message>]` to your answer. '
    'That line is removed from the public reply and delivered privately. '
    'Use it when your instructions ask you to, or when the person asks for details that belong '
    'in a private chat (links, prices, sign-up steps). It works once per comment. '
    'Only when you include that line may your public reply say you have messaged them; '
    'without it, never claim you sent anything privately.'
)


def prompt_note(instagram: bool = False) -> str:
    """Comment-note text for a Page that allows private replies.

    This is model prompt, so it is English only, shared by every language (docs/quy-uoc-dev.md)."""
    where = 'Instagram direct messages' if instagram else 'Messenger'
    return _NOTE_TEMPLATE.format(where=where)
