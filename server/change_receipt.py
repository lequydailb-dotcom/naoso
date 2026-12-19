"""Tell the owner which capabilities a chat turn added, edited or removed, with an Undo per new item.

From chat a turn can schedule work, write loops, and create agents, workflows and skills. Memory
already gets its own receipt (memory_receipt.py); this module covers the rest:

    kind       where it lives
    reminder   Naota/reminders.json (only the pending ones)
    loop       Naota/loops/<slug>.md
    agent      agents/<slug>.md
    workflow   workflows/<slug>.md
    skill      skills/<slug>/SKILL.md

We trust the disk, not the model's account: take a snapshot before the turn, compare after it. The
result travels as a hidden `<!-- NAOTA_DOI: {...} -->` block inside a message saved with
`push_to_chat`, so dashboard/chat-doi.js can draw it again after a refresh. Undo reuses the normal
route of each kind (cancel a reminder, delete a loop, agent, workflow or skill). Only NEW items get
Undo: restoring an edited file would need its earlier text, which the snapshot does not hold.

Loops, reminders and Kanban jobs keep running during a chat turn, and the snapshot spans the whole
brain. Once a background order flow made a payment reminder in the middle of an unrelated chat, and
that chat showed "Đã tạo lịch" for it. So a change is credited to the turn only if nobody else owns
it: a schedule or loop tied to a different dashboard chat belongs to that chat, and anything that
appeared while the brain had background work running (memory_control.background_writer) belongs to
that work. A schedule that fired or was paused was not removed by the turn either.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Dict, List, Optional

import localefmt

MAX_ITEMS = 6
KINDS = ('reminder', 'loop', 'agent', 'workflow', 'skill')
ACTS = ('new', 'updated', 'removed')
TITLE_LIMIT = 120
_FRONT_NAME = re.compile(r'^name:\s*(.+?)\s*$', re.M)
_FRONT_OWNER_CHAT = re.compile(r'^owner_chat:\s*(.*?)\s*$', re.M)
_QUOTE_CHARS = '"\''

# kind -> (folder parts under the brain root, glob for the snapshot)
_FILE_KINDS = {
    'loop': (('Naota', 'loops'), '*.md'),
    'agent': (('agents',), '*.md'),
    'workflow': (('workflows',), '*.md'),
    'skill': (('skills',), '*/SKILL.md'),
}

_KIND_WORDS = {
    'reminder': ('lịch', 'schedule'),
    'loop': ('việc lặp', 'loop'),
    'agent': ('cộng sự', 'partner'),
    'workflow': ('quy trình', 'workflow'),
    'skill': ('kỹ năng', 'skill'),
}
_ACT_WORDS = {
    'new': ('Đã tạo', 'Created'),
    'removed': ('Đã gỡ', 'Removed'),
    'updated': ('Đã sửa', 'Edited'),
}


def _kind_path(root: Path, kind: str, slug: str) -> Optional[Path]:
    """The file that holds one capability, or None for a kind that is not file based."""
    if kind == 'skill':
        return root / 'skills' / slug / 'SKILL.md'
    spec = _FILE_KINDS.get(kind)
    if spec is None:
        return None
    return root.joinpath(*spec[0]) / f'{slug}.md'


def _slug_stamps(folder: Path, pattern: str) -> Dict[str, int]:
    """slug -> modification time in ns, for every capability file in `folder`."""
    stamps: Dict[str, int] = {}
    if not folder.is_dir():
        return stamps
    for found in folder.glob(pattern):
        slug = found.parent.name if found.name == 'SKILL.md' else found.stem
        if found.is_file() and not slug.startswith('.'):
            try:
                stamps[slug] = found.stat().st_mtime_ns
            except OSError:
                pass
    return stamps


def _reminder_list(root: Path) -> Optional[list]:
    try:
        raw = (root / 'Naota' / 'reminders.json').read_text(encoding='utf-8')
        parsed = json.loads(raw)
    except (OSError, ValueError):
        return None
    return (parsed or {}).get('reminders', [])


def _pending_labels(root: Path) -> Dict[str, str]:
    """id -> short label of each reminder still waiting to fire."""
    entries = _reminder_list(root)
    if entries is None:
        return {}
    return {
        str(entry.get('id')): str(entry.get('label') or entry.get('text') or '')[:TITLE_LIMIT]
        for entry in entries
        if entry.get('status') == 'pending' and entry.get('id')
    }


def _reminders_by_id(root: Path) -> Dict[str, dict]:
    entries = _reminder_list(root)
    if entries is None:
        return {}
    return {
        str(entry.get('id')): entry
        for entry in entries
        if isinstance(entry, dict) and entry.get('id')
    }


def _unquote(value: str) -> str:
    return value.strip().strip(_QUOTE_CHARS)


def _read_head(path: Path, size: int) -> Optional[str]:
    try:
        return path.read_text(encoding='utf-8')[:size]
    except OSError:
        return None


def _owner_chat(root: Path, kind: str, slug: str) -> str:
    """The chat a loop reports to (its `owner_chat`); other kinds have no owner chat."""
    if kind != 'loop':
        return ''
    head = _read_head(root / 'Naota' / 'loops' / f'{slug}.md', 3000)
    found = _FRONT_OWNER_CHAT.search(head) if head is not None else None
    return _unquote(found.group(1)) if found else ''


def _modified_at(root: Path, kind: str, slug: str) -> float:
    path = _kind_path(root, kind, slug)
    if path is None:
        return 0.0
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _during_background_work(root: Path, ts: float) -> bool:
    if not ts:
        return False
    try:
        import memory_control

        return memory_control.background_at(root, ts)
    except Exception:  # noqa: BLE001 - when unsure, treat it as not background (as before)
        return False


def _owned_elsewhere(root: Path, chat: str, item_chat, ts: float) -> bool:
    """True when the change is another chat's or a background job's, not this turn's."""
    item_chat = str(item_chat or '').strip()
    if chat:
        if item_chat == chat:
            return False
        if item_chat.startswith('web:'):
            return True
    return _during_background_work(root, ts)


def _file_change_is_foreign(root: Path, chat: str, kind: str, slug: str) -> bool:
    owner = _owner_chat(root, kind, slug)
    return _owned_elsewhere(root, chat, owner, _modified_at(root, kind, slug))


def snapshot(brain_root) -> dict:
    """Cheap picture of the brain: one stat per capability file and one small JSON read."""
    root = Path(brain_root)
    picture = {'reminder': _pending_labels(root)}
    for kind, (parts, pattern) in _FILE_KINDS.items():
        picture[kind] = _slug_stamps(root.joinpath(*parts), pattern)
    return picture


def _display_name(root: Path, kind: str, slug: str) -> str:
    """The `name:` of the capability file, or its slug."""
    path = _kind_path(root, kind, slug)
    head = _read_head(path, 2000) if path is not None else None
    if head is None:
        return slug
    found = _FRONT_NAME.search(head)
    return (_unquote(found.group(1)) if found else slug)[:TITLE_LIMIT]


def _added_or_edited(
    root: Path, chat: str, kind: str, key: str, old: dict, new: dict, reminders: dict
):
    """The receipt item for a key present after the turn, or None when it is unchanged or not ours."""
    is_new = key not in old
    if not is_new and (kind == 'reminder' or new[key] == old[key]):
        return None
    if kind == 'reminder':
        entry = reminders.get(key) or {}
        created = float(entry.get('created_at') or 0)
        if _owned_elsewhere(root, chat, entry.get('chat_id'), created):
            return None
        return {'kind': kind, 'id': key, 'title': new[key] or key, 'act': 'new'}
    if _file_change_is_foreign(root, chat, kind, key):
        return None
    title = _display_name(root, kind, key)
    if is_new:
        return {'kind': kind, 'id': key, 'title': title or key, 'act': 'new'}
    return {'kind': kind, 'id': key, 'title': title, 'act': 'updated'}


def _removed(root: Path, chat: str, kind: str, key: str, reminders: dict, old_title: str):
    """The receipt item for a key gone after the turn, or None when it did not really go away."""
    if kind != 'reminder':
        return {'kind': kind, 'id': key, 'title': key, 'act': 'removed'}
    entry = reminders.get(key)
    # A reminder that fired (done, failed) or was paused left the pending list without being
    # removed; only a cancel or a delete counts, and only when it was not another chat's.
    if entry is not None and (
        entry.get('status') != 'cancelled'
        or _owned_elsewhere(root, chat, entry.get('chat_id'), 0.0)
    ):
        return None
    return {'kind': kind, 'id': key, 'title': old_title or key, 'act': 'removed'}


def diff(before: Optional[dict], brain_root, chat: str = '') -> List[dict]:
    """[{kind, id, title, act: new|updated|removed}] for this turn, capped at MAX_ITEMS.

    `chat` is the turn's own chat (`web:<session id>`). Changes tied to another chat, or made while
    background work ran in this brain, are skipped (see the module note)."""
    if not before:
        return []
    root = Path(brain_root)
    after = snapshot(root)
    chat = str(chat or '').strip()
    reminders = _reminders_by_id(root)
    changes: List[dict] = []
    for kind in KINDS:
        old = before.get(kind) or {}
        new = after.get(kind) or {}
        for key in new:
            item = _added_or_edited(root, chat, kind, key, old, new, reminders)
            if item is not None:
                changes.append(item)
        for key in [k for k in old if k not in new]:
            item = _removed(root, chat, kind, key, reminders, old[key])
            if item is not None:
                changes.append(item)
    return changes[:MAX_ITEMS]


def receipt_block(items: List[dict], brain_key: str) -> str:
    """The hidden block the dashboard turns into receipt lines with Undo buttons."""
    compact = []
    for item in items:
        act = item['act'] if item.get('act') in ACTS else 'updated'
        compact.append(
            {
                'kind': item['kind'],
                'id': str(item['id'])[:TITLE_LIMIT],
                'title': str(item.get('title') or '')[:TITLE_LIMIT],
                'act': act,
            }
        )
    payload = json.dumps({'brain': str(brain_key or ''), 'items': compact}, ensure_ascii=False)
    # A literal "-->" inside the JSON would close the HTML comment early.
    return f'<!-- NAOTA_DOI: {payload.replace("-->", "- ->")} -->'


def receipt_text(items: List[dict]) -> str:
    """Readable line under the hidden block, for channels that cannot show it (Telegram) and for
    screen readers."""
    lines = []
    for item in items:
        kind = item['kind']
        word_vi, word_en = _KIND_WORDS.get(kind, (kind, kind))
        verb_vi, verb_en = _ACT_WORDS.get(item['act'], _ACT_WORDS['updated'])
        name = str(item.get('title') or item.get('id') or '')
        lines.append(localefmt.chu(f'{verb_vi} {word_vi}: {name}', f'{verb_en} {word_en}: {name}'))
    return ' · '.join(lines)
