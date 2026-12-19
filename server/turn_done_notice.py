"""Tell the owner when a slow chat turn is over, since by then they have usually walked away.

Why it exists: a video render or a long edit started from chat could finish in silence. Background
jobs that Naota tracks already report via `_notify_owner`, yet the reply people actually wait for
arrives one turn later, either the turn that sat waiting on a Claude Code background task or the
follow-up turn Naota starts when a tracked job ends (add audio, check the file, send the link).
Those are plain chat turns, so their reply only shows in the chat and a phone in a pocket stays quiet.

Rule: a dashboard turn lasting at least `threshold_s()` seconds (env NAOTA_LONG_TURN_NOTIFY_S,
180 by default, 0 disables the timer), or any background follow-up, also drops its reply into the
bell, and the bell sends the push. dashboard/sw.js (`quiet_if_visible`) skips the push on a device
where Naota is open in front of the owner.

Since 2026-11-17 the owner can ask for more: with `push.turn_done` set to "all" (toggle in the bell)
every dashboard turn pushes, without a bell entry because a short reply is read in the chat anyway.
The push carries `session_id`, so the service worker only keeps quiet when the visible tab shows
that very conversation; a different chat on screen still gets notified.

Only pure helpers live here. Delivery is done by main.py (`_bao_luot_dai_xong`)."""

from __future__ import annotations

import os
import re

DEFAULT_THRESHOLD_S: int = 180
# main.py starts the follow-up turn of a finished background job with this line.
FOLLOWUP_HEAD = '[Việc chạy nền đã xong]'
MAX_BODY: int = 600
PUSH_BODY: int = 180
PUSH_LINE: int = 120

_ELLIPSIS = '...'
_CODE_BLOCK_RE = re.compile(r'```.*?```', re.S)
_IMAGE_RE = re.compile(r'!\[([^\]]*)\]\([^)]*\)')
_WIKI_LINK_RE = re.compile(r'\[\[(?:[^\]|]*\|)?([^\]]+)\]\]')
_MD_LINK_RE = re.compile(r'\[([^\]]+)\]\([^)]*\)')
_LINE_PREFIX_RE = re.compile(r'(^|\s)(#{1,6}|>|[-*+]|\d+\.)\s+', re.M)
_EMPHASIS_RE = re.compile(r'[*_`~]+')
_HEADING_RE = re.compile(r'^\s*#{1,6}\s')
_BLANK_RUN_RE = re.compile(r'\n{3,}')
_WHITESPACE_RE = re.compile(r'\s+')


def _clip(text: str, keep: int) -> str:
    """Cut `text` to `keep` characters, trim the tail and mark the cut."""
    return text[:keep].rstrip() + _ELLIPSIS


def threshold_s() -> float:
    """How long (seconds) a turn has to run before the reply rings. 0 leaves only follow-ups."""
    fallback = float(DEFAULT_THRESHOLD_S)
    configured = os.getenv('NAOTA_LONG_TURN_NOTIFY_S', '').strip()
    if not configured:
        return fallback
    try:
        return max(0.0, float(configured))
    except ValueError:
        return fallback


def is_followup(user_message: str | None) -> bool:
    message = str(user_message or '')
    return message.lstrip().startswith(FOLLOWUP_HEAD)


def should_notify(
    elapsed_s: float | None, user_message: str | None, final_text: str | None
) -> bool:
    if not str(final_text or '').strip():
        return False
    limit = threshold_s()
    ran_long = bool(limit) and float(elapsed_s or 0) >= limit
    return is_followup(user_message) or ran_long


def notice_text(final_text: str | None) -> str:
    """The reply trimmed for the bell; its first line ends up as the notification title."""
    body = _BLANK_RUN_RE.sub('\n\n', str(final_text or '').strip())
    return _clip(body, MAX_BODY) if len(body) > MAX_BODY else body


def duration_text(elapsed_s: float | None) -> str:
    import localefmt

    seconds = max(0, int(elapsed_s or 0))
    if seconds < 60:
        return localefmt.chu(f'{seconds} giây', f'{seconds} s')
    minutes = seconds // 60
    if seconds < 3600:
        return localefmt.chu(f'{minutes} phút', f'{minutes} min')
    hours, rest_min = seconds // 3600, minutes % 60
    return localefmt.chu(f'{hours} giờ {rest_min} phút', f'{hours} h {rest_min} min')


def label(elapsed_s: float | None, user_message: str | None = '') -> str:
    import localefmt

    background_done = is_followup(user_message)
    if background_done:
        return localefmt.chu('Việc chạy nền xong', 'Background job done')
    took = duration_text(elapsed_s)
    return localefmt.chu(f'Trả lời xong sau {took}', f'Answered after {took}')


def every_turn(settings: dict | None) -> bool:
    """True when the bell toggle "notify every answer" is on (push.turn_done == "all")."""
    push_cfg = (settings or {}).get('push') or {}
    return str(push_cfg.get('turn_done') or '') == 'all'


def push_text(final_text: str | None, limit: int = PUSH_BODY) -> str:
    """Flatten the reply into one plain line for a push: markdown and code blocks removed.

    Hidden control blocks are already gone (the caller runs channel_context.strip_control_blocks).
    """
    text = _CODE_BLOCK_RE.sub(' ', str(final_text or ''))
    for pattern in (_IMAGE_RE, _WIKI_LINK_RE, _MD_LINK_RE, _LINE_PREFIX_RE):
        text = pattern.sub(r'\1', text)
    text = _EMPHASIS_RE.sub('', text)
    text = _WHITESPACE_RE.sub(' ', text).strip()
    return _clip(text, limit - 3) if len(text) > limit else text


def push_line(final_text: str | None, limit: int = PUSH_LINE) -> str:
    """Second line of a chat-answer push: the first line of the reply that says something.

    Headings, "let me check..." narration and lead-ins ending in a colon are passed over; the pick is
    flattened and cut at `limit`. If nothing qualifies, fall back to `push_text` on the whole reply.
    """
    import notice_text as narration

    without_code = _CODE_BLOCK_RE.sub('\n', str(final_text or ''))
    candidates = (
        push_text(row, limit=10**6)
        for row in without_code.splitlines()
        if row.strip() and not _HEADING_RE.match(row)
    )
    for flat in candidates:
        if flat and not flat.endswith(':') and not narration.is_narration(flat):
            return _clip(flat, limit - 3) if len(flat) > limit else flat
    return push_text(final_text, limit)
