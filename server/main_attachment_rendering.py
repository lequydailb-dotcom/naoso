"""Text templates for attached documents, used by main.py and by the protected trial context alike.

Nothing here reads a file or checks permissions: the caller does that, and decides the order of the
rows and whether they are complete. ``loaded`` lines up with the file rows and holds, per row, the
decoded text, a bounded `PreparedAttachmentText` prefix, or None; the same path listed twice keeps
two separate entries. With the protected flag every row is kept and pinned text must be complete,
which is a format requirement only, not a statement that those sources are trusted."""

from __future__ import annotations

import os
from dataclasses import dataclass

_PROJECT_LIST_HEAD = (
    '\n\n# === TÀI LIỆU & LINK CỦA PROJECT (project documents and links) ===\n'
    'This is a LIST, not the content: open a file with a file-reading tool when needed; '
    'do not guess its content from its name. A link opens only if this turn has a web-browsing'
    ' tool; without one, say so plainly instead of guessing the page.\n'
)
_PROJECT_PINNED_HEAD = (
    '\n\n# === NỘI DUNG FILE ĐÃ GHIM (pinned file content, preloaded: no need to open it again) ==='
)
_SESSION_LIST_HEAD = (
    '\n\n# === TÀI LIỆU & LINK NGƯỜI DÙNG GẮN VÀO CUỘC NÀY'
    ' (documents and links the user attached to this chat) ===\n'
    'The user attached these by hand in the "In this conversation" panel, so they matter to'
    ' THIS chat. Still a LIST, not the content: open a file with a file-reading tool when'
    ' needed; do not guess its content from its name.\n'
)
_SESSION_PINNED_HEAD = (
    '\n\n# === NỘI DUNG FILE ĐÃ GHIM TRONG CUỘC NÀY'
    ' (pinned file content of this chat, preloaded: no need to open it again) ==='
)


@dataclass(frozen=True)
class PreparedAttachmentText:
    """A capped prefix kept for an ordinary turn, plus how long the real source text is."""

    prefix: str
    original_char_length: int

    def __post_init__(self):
        length = self.original_char_length
        well_formed = (
            isinstance(self.prefix, str) and type(length) is int and length >= len(self.prefix)
        )
        if not well_formed:
            raise ValueError('invalid_prepared_attachment_text')


def _unpack(content, protected: bool) -> tuple[str, int]:
    """Text to show and the full source length for one loaded entry."""
    if not isinstance(content, PreparedAttachmentText):
        return content, len(content)
    if protected and content.original_char_length != len(content.prefix):
        raise ValueError('protected_attachment_requires_full_text')
    return content.prefix, content.original_char_length


def _pinned_entry(available, protected: bool, room, label: str, tail: str):
    """Render one pinned row: (list row, None) when it cannot load, else (None, (section, size)).

    `room` is the character allowance for this file, None when the protected flag keeps it whole."""
    if available is None:
        return f'- [{label}, pinned but unreadable] {tail}', None
    text, full_length = _unpack(available, protected)
    if room is not None:
        text = text[:room]
        if not text:
            return f'- [{label}, pinned but no room left to load it this turn] {tail}', None
    cut_note = ' (clipped)' if len(text) < full_length else ''
    return None, (f'\n## {tail}{cut_note}\n{text}', len(text))


def _link_row(link) -> str:
    url = link.get('url')
    shown = link.get('label') or url
    pinned_note = ' (pinned)' if link.get('pinned') else ''
    return f'- [link] {shown} - {url}{pinned_note}'


def render_attachment_lists(
    files,
    links,
    loaded,
    *,
    list_max,
    allowed_suffixes,
    file_max,
    total_max,
    preserve_full_protected=False,
):
    """Build (list lines, loaded sections) from inputs the caller has already read."""
    protected = preserve_full_protected
    rows: list[str] = []
    bodies: list[str] = []
    budget = total_max
    shown_files = files if protected else files[:list_max]
    for position, entry in enumerate(shown_files):
        name = entry.get('name') or ''
        path = entry.get('path') or ''
        # Since 2026-11-12 a path ending in "/" means a whole folder; when pinned, the caller's
        # `loaded` text for it is a short listing of its contents. File rows are unchanged.
        folder = path.endswith('/')
        label = 'folder' if folder else 'file'
        tail = f'{name} - {path}'
        suffix = os.path.splitext(path)[1].lower()
        if not entry.get('pinned'):
            rows.append(f'- [{label}] {tail}')
        elif not folder and suffix not in allowed_suffixes:
            rows.append(f'- [file, pinned but binary - open it yourself when needed] {tail}')
        else:
            available = loaded[position] if position < len(loaded) else None
            room = None if protected else min(file_max, max(0, budget))
            row, body = _pinned_entry(available, protected, room, label, tail)
            if body is None:
                rows.append(row)
            else:
                budget -= body[1]
                bodies.append(body[0])
    shown_links = links if protected else links[:list_max]
    rows.extend(_link_row(link) for link in shown_links)
    return rows, bodies


def _assemble(list_head: str, pinned_head: str, lines, sections) -> str:
    list_part = list_head + '\n'.join(lines) if lines else ''
    pinned_part = pinned_head + ''.join(sections) if sections else ''
    return list_part + pinned_part


def render_project_assets(lines, sections):
    """Project document headers around rows already rendered; reads no source content."""
    return _assemble(_PROJECT_LIST_HEAD, _PROJECT_PINNED_HEAD, lines, sections)


def render_session_assets(lines, sections):
    """Chat-session document headers around rows already rendered; reads no source content."""
    return _assemble(_SESSION_LIST_HEAD, _SESSION_PINNED_HEAD, lines, sections)
