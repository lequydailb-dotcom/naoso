"""Naota's inbox: the one place every background result is guaranteed to reach the owner.

Why it exists
=============
Background work used to report through three routes, and each one had a gap:

  - Kanban jobs and loops: `_notify_owner` posts into the very web chat that gave the job. The
    message survives a refresh, but if the owner has another conversation open, or closed the tab
    half an hour ago, nothing says the result has arrived. They had to remember they asked, then
    go and click that exact conversation again.
  - Reminders: Telegram/Zalo only. Without a connected bot `reminders.py` REFUSES to create one
    (see `notify_ready`), because a reminder with no way to speak is just silence.
  - The navbar "Notifications" bell: a one-way BROADCAST (releases plus community news pulled
    from GitHub), not the owner's own mailbox.

The inbox closes all three with one rule: **every result leaves a note**, whatever channel it
was delivered on. Channels (web chat, Telegram, Zalo, browser push) are the doorbell; missing one
is fine. The inbox is the DURABLE TRUTH: it survives a refresh and a closed tab and is visible
from another device, because it lives on the server and not in localStorage.

So read/unread lives on the server too. The old bell kept it in localStorage, which suits a
changelog (each device reads its own) but is wrong for personal mail: phone and laptop would
count differently, and clearing browser data would wipe it.

Each note carries the ADDRESS of the real content (`session_id` + `channel`). Clicking it goes
back to that conversation, on the PAGE that owns it, instead of opening an empty new chat with no
context or pouring an assistant's conversation into the main brain's chat box.
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
import uuid

from config import STATE_DIR
from notice_text import plain_links  # a title keeps a markdown link's words only

STORE = STATE_DIR / 'inbox.json'

# Writers come from everywhere (endpoints, the background scheduler, bot threads), so the whole
# load-change-save cycle runs under one re-entrant lock, the same way mcp_store does it.
_STORE_LOCK = threading.RLock()

# How many notes are kept. The inbox is for glancing at what is new, not an archive: the full
# content stays in its conversation. Unbounded, the file would only grow with nobody reading it.
MAX_ITEMS = 300

# Note kinds. The UI groups them as "Mine" (answer, report) and "News" (system).
#   answer - Naota answering something YOU handed it (a Kanban task, a background question)
#   report - a scheduled run reporting on its own (loop, reminder); nobody asked just then
#   system - Naota speaking for itself (a failed background job, a quota warning...)
KINDS = ('answer', 'report', 'system')

# Titles fit one card line; the body fits the preview.
MAX_TITLE = 120
MAX_BODY = 600
MAX_SUMMARY = 160

# Optional fields copied onto a note when given, with the length each is cut to.
_TAG_LIMITS = (('dedup', 200), ('routing', 40), ('group', 20), ('level', 12), ('sig', 100))
_MARKDOWN_EMPHASIS = re.compile(r'\*\*|__|`')
_LEADING_MARKS = '#*->•'


def _empty_store() -> dict:
    return {'version': 1, 'items': []}


def _read_store() -> dict:
    try:
        text = STORE.read_text(encoding='utf-8')
    except OSError:
        return _empty_store()
    try:
        data = json.loads(text)
    except Exception as problem:
        # A corrupt file must not take the whole bell down with an endpoint error. Log it and
        # treat the inbox as empty: losing old notes beats losing the inbox.
        print(f'[inbox] hỏng {STORE.name}: {type(problem).__name__}: {problem}', file=sys.stderr)
        return _empty_store()
    if not isinstance(data, dict):
        return _empty_store()
    data.setdefault('version', 1)
    if not isinstance(data.get('items'), list):
        data['items'] = []
    return data


def _write_store(data: dict) -> None:
    staging = STORE.with_suffix('.json.tmp')
    try:
        STORE.parent.mkdir(parents=True, exist_ok=True)
        staging.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
        staging.replace(STORE)
    except OSError as problem:
        print(f'[inbox] ghi {STORE.name} lỗi: {type(problem).__name__}: {problem}', file=sys.stderr)


def _title_from_text(text: str) -> str:
    """A title taken from the content itself: its first line with real words, markdown removed.

    The caller (`_notify_owner`) only has one block of text, no title field. Its first line is
    good enough and always in the content's own language, instead of one generic label like
    "Background job done" for everything.

    Emphasis marks go from BOTH ends, not just the start: the title is shown as an OS push
    notification, where nobody renders markdown. Naota answers often open with "**Reminder:**",
    and trimming only the left side left a stray "**" on the phone's lock screen.
    """
    for line in str(text or '').splitlines():
        cleaned = line.strip().lstrip(_LEADING_MARKS).strip()
        # Only emphasis SYMBOLS go (bold, __italics__, inline code), never punctuation: a title
        # missing its colon or brackets reads worse than one with two extra asterisks.
        cleaned = plain_links(_MARKDOWN_EMPHASIS.sub('', cleaned)).strip()
        if cleaned:
            return cleaned[:MAX_TITLE]
    import localefmt

    return localefmt.chu('Naota vừa gửi một tin', 'Naota just sent a message')


def _letters(text) -> str:
    return ''.join(ch for ch in str(text or '').lower() if ch.isalnum())


def _same_line(a: str, b: str) -> bool:
    """Do two lines say the same thing, ignoring punctuation, marks, spaces and case?

    Also true when one is the start of the other (a title cut at MAX_TITLE). The owner asked on
    2026-11-19 that such a summary not be shown under its own title."""
    first, second = _letters(a), _letters(b)
    prefix = first.startswith(second) or second.startswith(first)
    return bool(first and second) and prefix


def _note_title(title, text) -> str:
    if title:
        explicit = plain_links(title).strip()[:MAX_TITLE]
        if explicit:
            return explicit
    return _title_from_text(text)


def _new_note(text, kind, session_id, brain, source, label, title, read, channel) -> dict:
    return dict(
        id=uuid.uuid4().hex[:12],
        kind=kind if kind in KINDS else 'answer',
        title=_note_title(title, text),
        body=str(text or '').strip()[:MAX_BODY],
        ts=time.time(),
        read=bool(read),
        session_id=str(session_id or ''),
        brain=str(brain or ''),
        source=str(source or ''),
        label=str(label or '')[:MAX_TITLE],
        # The CHANNEL of the target conversation ("web", "telegram", "agent:<slug>",
        # "workflow:<slug>"...). It lets the dashboard open the PAGE holding that conversation:
        # an assistant's chat belongs on the Team page, not in the main brain's chat box, where
        # the next typed message would silently land in the assistant's session.
        channel=str(channel or ''),
    )


def _drop_overflow(notes: list) -> list:
    """Keep at most MAX_ITEMS notes, dropping the oldest READ ones first.

    An unread note is something the owner still owes attention to, so deleting it would delete
    exactly what is most worth keeping. Only when everything is unread are the oldest cut."""
    excess = len(notes) - MAX_ITEMS
    if excess <= 0:
        return notes
    read_positions = [index for index, note in enumerate(notes) if note.get('read')]
    dropped = set(read_positions[:excess])
    survivors = [note for index, note in enumerate(notes) if index not in dropped]
    return survivors[-MAX_ITEMS:]


def add(
    text: str,
    *,
    kind: str = 'answer',
    session_id: str = '',
    brain: str = '',
    source: str = '',
    label: str = '',
    title: str = '',
    read: bool = False,
    channel: str = '',
    dedup: str = '',
    routing: str = '',
    group: str = '',
    level: str = '',
    sig: str = '',
    filtered: bool = False,
    why: str = '',
    summary: str = '',
    hidden: bool = False,
) -> dict:
    """File ONE note in the inbox and return it.

    `text` is exactly what was sent to the owner; the inbox keeps only a short preview, and the
    full version stays in the conversation `session_id` points to.

    `read=True` files the note without counting it as unread, so the bell shows no red dot. Use
    it for things worth KEEPING but not worth interrupting the owner for, such as a background job
    that finished cleanly (its result already landed in the chat). The bell should not keep
    ringing mid-chat: only work that is BLOCKED or WAITING FOR APPROVAL deserves it, because that
    needs the owner to act. The note still sits in the bell's list to reopen later.

    `dedup`: a retried report (a reminder resent after a crash, a job reported twice) carries
    the same key; the first note stands and the caller gets it back marked `duplicate`, so no
    channel rings twice. `routing`: why a report could not be delivered to any chat
    ("no_target": no chat and no source brain), kept so the owner sees it instead of Naota
    guessing a recipient. `group`, `level`, `sig`, `filtered`, `why` come from notify_policy:
    the topic, the severity, the kind of notice, and whether Naota Core's rules kept it out of
    the main list (a filtered note always counts as read).
    """
    note = _new_note(text, kind, session_id, brain, source, label, title, read, channel)
    # Since 2026-11-19: one plain line under the title (the run's own NAOTA_NOTIFY line, or the
    # first reporting line of the text), shown instead of the raw start of the text, which often
    # just repeated the title.
    line = ' '.join(str(summary or '').split())[:MAX_SUMMARY]
    if line and not _same_line(line, note['title']):
        note['summary'] = line
    # Owner, 2026-11-19: an answer sitting in a chat that has its own unread dot stays out of the
    # bell. It is still filed (hidden and read) so its dedup key still blocks a repeated report.
    if hidden:
        note['hidden'] = note['read'] = True
    tags = {'dedup': dedup, 'routing': routing, 'group': group, 'level': level, 'sig': sig}
    for field, limit in _TAG_LIMITS:
        if tags[field]:
            note[field] = str(tags[field])[:limit]
    if filtered:
        note['filtered'] = note['read'] = True
        if why:
            note['why'] = str(why)[:12]
    with _STORE_LOCK:
        data = _read_store()
        earlier = _filed_under(data['items'], note['dedup']) if dedup else None
        if earlier is not None:
            return {**earlier, 'duplicate': True}
        data['items'].append(note)
        data['items'] = _drop_overflow(data['items'])
        _write_store(data)
    return note


def _filed_under(notes: list, key: str):
    return next((note for note in notes if note.get('dedup') == key), None)


def danh_sach(limit: int = 50, include_hidden: bool = False) -> list:
    """Newest notes first, at most `limit` so the panel never loads hundreds.

    Hidden notes (answers already flagged by a chat's own red dot, 2026-11-19) are left out
    unless `include_hidden`."""
    with _STORE_LOCK:
        notes = _read_store()['items']
    shown = [note for note in notes if include_hidden or not note.get('hidden')]
    shown.sort(key=lambda note: float(note.get('ts') or 0), reverse=True)
    return shown[: max(1, int(limit or 50))]


def so_chua_doc() -> int:
    with _STORE_LOCK:
        notes = _read_store()['items']
    return len([note for note in notes if not note.get('read')])


def _find(notes: list, item_id):
    wanted = str(item_id)
    return next((note for note in notes if str(note.get('id')) == wanted), None)


def danh_dau_doc(item_id: str) -> bool:
    with _STORE_LOCK:
        data = _read_store()
        note = _find(data['items'], item_id)
        if note is not None and not note.get('read'):
            note['read'] = True
            _write_store(data)
        return note is not None


def _mark_read_where(matches) -> int:
    """Mark read every unread note `matches` accepts; save once if anything changed."""
    with _STORE_LOCK:
        data = _read_store()
        changed = 0
        for note in data['items']:
            if not note.get('read') and matches(note):
                note['read'] = True
                changed += 1
        if changed:
            _write_store(data)
        return changed


def mark_read_many(ids) -> int:
    """Mark these notes read (the bell's "Mark these read" for one kind). Returns how many changed."""
    wanted = set(str(raw) for raw in list(ids or [])[:100] if raw)
    return _mark_read_where(lambda note: str(note.get('id')) in wanted) if wanted else 0


def doc_het() -> int:
    """Mark every note read. Returns how many changed."""
    return _mark_read_where(lambda note: True)


def doc_theo_phien(session_id: str) -> int:
    """Opening a conversation counts its notes as read.

    Otherwise a result would be counted twice: read in the chat, yet the bell still nags, and the
    only way to silence it is one more click inside the inbox."""
    session = str(session_id or '').strip()
    if session:
        return _mark_read_where(lambda note: str(note.get('session_id')) == session)
    return 0  # no conversation named: nothing to clear


def read_by_dedup(key: str) -> int:
    """Mark read the notes filed under `key`; returns how many changed.

    Used since 18/11/2026 for a team approval request the owner already answered, so the bell
    stops asking."""
    wanted = str(key or '').strip()[:200]
    return _mark_read_where(lambda note: note.get('dedup') == wanted) if wanted else 0


def lay(item_id: str) -> dict:
    """One note by id as a copy; {} once it is gone."""
    with _STORE_LOCK:
        note = _find(_read_store()['items'], item_id)
    return dict(note or {})


def phan_hoi(item_id: str, value: str = '', axis: str = '') -> dict:
    """Store the owner's reaction to a note: a Resonance emoji (`value`) and/or "needed" or
    "not_needed" (`axis`). Both empty takes the reaction back. Returns the saved note, or {}
    when it is gone."""
    with _STORE_LOCK:
        data = _read_store()
        note = _find(data['items'], item_id)
        if note is None:
            return {}
        wants_reaction = bool(value or axis)
        if wants_reaction:
            note['reaction'] = dict(value=str(value or ''), axis=str(axis or ''), ts=time.time())
        elif 'reaction' in note:
            del note['reaction']
        _write_store(data)
        return dict(note)


def xoa(item_id: str) -> bool:
    wanted = str(item_id)
    with _STORE_LOCK:
        data = _read_store()
        remaining = [note for note in data['items'] if str(note.get('id')) != wanted]
        removed = len(remaining) != len(data['items'])
        if removed:
            data['items'] = remaining
            _write_store(data)
        return removed


# --- Which shared news items (releases, announcements) the owner has read -----------------
# The "News" tab is computed for everyone (`GET /notifications`), so the items themselves are not
# stored per person; only WHICH of them this account has read is. That used to sit in each
# browser's localStorage, so phone and laptop disagreed. An instance has one account (the
# owner), so one file holds its read set: reading on one device clears the item everywhere, and
# switching brains changes nothing.
NEWS_STORE = STATE_DIR / 'news_read.json'
NEWS_MAX = 500


def _read_news() -> dict:
    try:
        saved = json.loads(NEWS_STORE.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        saved = {}
    if not isinstance(saved, dict):
        saved = {}
    ids = saved.get('read')
    return {
        'read': [str(entry) for entry in ids] if isinstance(ids, list) else [],
        'initialized': bool(saved.get('initialized')),
    }


def news_state() -> dict:
    with _STORE_LOCK:
        return _read_news()


def news_mark(ids, *, initialized: bool = False) -> dict:
    """Add `ids` to the read set, keeping the newest up to NEWS_MAX.

    `initialized` records that the first-run pass has been done."""
    with _STORE_LOCK:
        state = _read_news()
        seen = set(state['read'])
        for raw in ids or []:
            entry = str(raw or '').strip()[:200]
            if entry and entry not in seen:
                seen.add(entry)
                state['read'].append(entry)
        state['read'] = state['read'][-NEWS_MAX:]
        state['initialized'] = bool(state['initialized'] or initialized)
        staging = NEWS_STORE.with_name(NEWS_STORE.name + '.tmp')
        staging.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
        staging.replace(NEWS_STORE)
        return state


def get(item_id: str):
    """One inbox note by id, or None."""
    wanted = str(item_id or '')
    with _STORE_LOCK:
        return next((note for note in _read_store()['items'] if note.get('id') == wanted), None)
