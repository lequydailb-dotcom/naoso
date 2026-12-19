"""An assistant's Learned tab on the Cộng sự page (2026-11-16).

On 16/11/2026 the owner asked for the project's self-learning on the Cộng sự page: the documents
button renamed "Tài liệu & Đã học", with a new tab behind it. Assistants already learn by
themselves (`NAOTA_LESSON` lines land in `agent_lessons`), yet for a while nothing on screen showed
what they had picked up. This tab is that list, as bare as the project's Learned tab: a row per
lesson in use, with edit and remove, plus a box for adding one. There is no scope picker and no
promote button; the owner took exactly those away because nobody could tell where a lesson
applied.

It reads and writes the same store the prompt is built from, never a copy, so the tab always shows
what the assistant really uses:

- `L<id>` rows are `agent_lessons` entries with status `active`. A lesson added here gets scope `*`
  (every chat, team and workflow step), like `naota_memory op=lesson_add`. An edit keeps the scope
  and makes the lesson the owner's. Removing revokes it, so the same words are not learnt again.
- `C<n>` rows are older lessons still listed under "## Bài học (tự học)" in the assistant's
  MEMORY.md. Removing one deletes the line; editing one moves it into the store as the owner's.

Each write goes through the same check as project notes (`refuse`: secrets and sentences shaped
like orders are not stored). `main.py` calls `register_routes(app, Deps(...))` once; the functions
before it are plain enough to test against a real store and a temporary brain."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import agent_lessons as AL
import memory_chat

LIST_MAX = 200


@dataclass
class Deps:
    # dashboard brain name -> resolved root
    brain_key: Callable[[str], str]
    # (root, slug) -> whether the assistant's file exists
    agent_exists: Callable[[str, str], bool]
    # (root, slug, register) -> agent key, or None
    agent_key: Callable[[str, str, bool], str | None]
    # (create) -> the GoalStore, or None
    store: Callable[[bool], Any]
    # (root, slug) -> memory/agents/<slug>/MEMORY.md
    legacy_file: Callable[[str, str], Path]
    # text -> the reason it may not be stored, '' when it may
    refuse: Callable[[str], str]
    # (root, slug) -> how the assistant's memory reaches its prompt (agent_recall.py): {mode:
    # whole | recall | docs, chars, passages, enriched, used, overflow, core_max}. Left as None,
    # the listing carries no `memory` key.
    memory_status: Callable[[str, str], dict] | None = None


def _where(scope) -> str:
    """Where a lesson applies, as the tab names it."""
    text = str(scope or '')
    if text == AL.CUSTOMER_SCOPE:
        # Taught from the inbox: used only while the agent answers customers.
        return 'customers'
    if text == '*':
        return 'all'
    return 'team' if text.startswith('team:') else 'dm'


def _store_and_key(d: Deps, root: str, slug: str, create: bool):
    """(store, agent key) for this assistant, or None when either one is missing. Creating asks
    for the store before registering the agent; a plain lookup reads the key first."""
    if create:
        store = d.store(True)
        key = d.agent_key(root, slug, True)
    else:
        key = d.agent_key(root, slug, False)
        store = d.store(False)
    return (store, key) if key and store is not None else None


def _lesson_row(row: dict) -> dict:
    return dict(
        id=f'L{row["id"]}',
        text=row['text'],
        source='owner' if row['source'] == 'owner' else 'learnt',
        where=_where(row['scope']),
        created_at=row.get('created_at') or 0,
    )


def listing(d: Deps, root: str, slug: str) -> dict:
    """The lessons in use (the owner's first, newest next) followed by the old MEMORY.md lines."""
    found = _store_and_key(d, root, slug, False)
    active = AL.lessons(found[0], found[1], status='active', limit=LIST_MAX) if found else []
    active.sort(key=lambda row: (row['source'] != 'owner', -float(row.get('created_at') or 0)))
    rows = [_lesson_row(row) for row in active]
    old_lines = memory_chat._legacy_file_lines(d.legacy_file(root, slug))
    rows += [
        dict(id=f'C{number}', text=line, source='legacy', where='all', created_at=0)
        for number, line in enumerate(old_lines, 1)
    ]
    result: dict = {'lessons': rows}
    status_of = d.memory_status
    # The status line is extra; the lessons are what the page is for.
    with suppress(Exception):
        if status_of is not None:
            result['memory'] = status_of(root, slug)
    return result


def add(d: Deps, root: str, slug: str, text: str) -> dict:
    """Store a lesson the owner wrote, used everywhere (scope `*`)."""
    words = AL.clean_text(text)
    if not AL.normalize(words):
        return {'error': 'empty'}
    found = _store_and_key(d, root, slug, True)
    if found is None:
        return {'error': 'store'}
    store, key = found
    new_id = AL.add(
        store, agent_key=key, scope='*', kind='method', text=words, source='owner', by='owner'
    )
    return {'id': f'L{new_id}'}


def _ref(lesson_id: str) -> tuple:
    """('L' | 'C', number) from a row id, or (None, 0) for anything else."""
    ref = str(lesson_id or '').strip().upper()
    head, digits = ref[:1], ref[1:]
    valid = bool(head) and head in 'LC' and digits.isdigit()
    return (head, int(digits)) if valid else (None, 0)


_GONE = {'error': 'gone'}


def edit(d: Deps, root: str, slug: str, lesson_id: str, text: str) -> dict:
    """Rewrite a lesson; an old MEMORY.md line moves into the store as the owner's."""
    kind, number = _ref(lesson_id)
    blank = not AL.normalize(AL.clean_text(text))
    if blank:
        return {'error': 'empty'}
    if kind == 'C':
        memory_file = d.legacy_file(root, slug)
        if not 1 <= number <= len(memory_chat._legacy_file_lines(memory_file)):
            return dict(_GONE)
        moved = add(d, root, slug, text)
        if 'id' in moved:
            memory_chat._remove_legacy_line(memory_file, number)
        return moved
    found = _store_and_key(d, root, slug, False) if kind == 'L' else None
    updated = AL.edit(found[0], number, text, agent_key=found[1], by='owner') if found else None
    return {'id': f'L{updated["id"]}'} if updated else dict(_GONE)


def remove(d: Deps, root: str, slug: str, lesson_id: str) -> dict:
    """Stop using a lesson: revoke a stored one, delete an old MEMORY.md line."""
    kind, number = _ref(lesson_id)
    if kind == 'C':
        done = memory_chat._remove_legacy_line(d.legacy_file(root, slug), number)
    elif kind == 'L':
        found = _store_and_key(d, root, slug, False)
        done = found and AL.revoke(
            found[0], number, by='owner', reason='owner_panel', agent_key=found[1]
        )
    else:
        done = None
    return {'ok': True} if done else dict(_GONE)


# Error code -> (HTTP status, Vietnamese, English).
_ERRORS = {
    'missing': (404, 'Không tìm thấy trợ lý', 'Assistant not found'),
    'empty': (400, 'Bài học đang trống', 'The lesson is empty'),
    'store': (
        409,
        'Kho bài học chưa sẵn sàng, thử lại sau vài giây',
        'The lesson store is not ready yet, try again in a few seconds',
    ),
    'gone': (
        409,
        'Bài học này không còn nữa, tải lại danh sách',
        'This lesson is gone, reload the list',
    ),
}


def register_routes(app, d: Deps) -> None:
    """Owner routes (main's auth and CSRF middleware come first), taking forms like the project notes:
    GET /agents/{slug}/learned?brain= lists them: {ok, lessons: [{id, text, source, where,
    created_at}]}. POST /agents/{slug}/learned (brain, text) adds the owner's lesson for every
    chat; POST .../learned/{lesson_id}/update (brain, text) rewrites one, and
    POST .../learned/{lesson_id}/delete (brain) stops using it."""
    from fastapi import Form, Query
    from fastapi.responses import JSONResponse
    import localefmt

    def error_reply(message: str, status: int):
        return JSONResponse({'ok': False, 'error': message}, status_code=status)

    def blocked(text: str):
        """The 400 reply for a text that may not be stored, else None."""
        reason = d.refuse(text) if (text or '').strip() else ''
        message = reason and localefmt.chu(
            'Không lưu, vì nội dung ' + reason,
            'Not saved: the text looks like a secret or an injected command',
        )
        return error_reply(message, 400) if reason else None

    async def for_agent(brain: str, slug: str, work):
        def in_thread():
            base = d.brain_key(brain)
            return work(base) if d.agent_exists(base, slug) else {'error': 'missing'}

        outcome = await asyncio.to_thread(in_thread)
        if 'error' not in outcome:
            return {'ok': True, **outcome}
        status, vi, en = _ERRORS[outcome['error']]
        return error_reply(localefmt.chu(vi, en), status)

    @app.get('/agents/{slug}/learned')
    async def agent_learned_list(slug: str, brain: str = Query('brain')):
        return await for_agent(brain, slug, lambda root: listing(d, root, slug))

    @app.post('/agents/{slug}/learned')
    async def agent_learned_add(slug: str, text: str = Form(''), brain: str = Form('brain')):
        return blocked(text) or await for_agent(brain, slug, lambda root: add(d, root, slug, text))

    @app.post('/agents/{slug}/learned/{lesson_id}/update')
    async def agent_learned_update(
        slug: str, lesson_id: str, text: str = Form(''), brain: str = Form('brain')
    ):
        return blocked(text) or await for_agent(
            brain, slug, lambda root: edit(d, root, slug, lesson_id, text)
        )

    @app.post('/agents/{slug}/learned/{lesson_id}/delete')
    async def agent_learned_delete(slug: str, lesson_id: str, brain: str = Form('brain')):
        return await for_agent(brain, slug, lambda root: remove(d, root, slug, lesson_id))


__all__: list[str] = ['Deps', 'listing', 'add', 'edit', 'remove', 'register_routes']
