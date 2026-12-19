"""What a chat turn did to the brain's memory, shown right under the answer.

Memory is managed from chat now (it left the settings column), so two guards keep it honest:

- **Receipt.** A turn that saves, changes or forgets a memory gets one short line under its
  answer ("Đã nhớ: ... · Hoàn tác"). The owner sees what was kept the moment it is kept and can
  undo it with a tap. The line travels as a hidden `<!-- NAOTA_NHO: {...} -->` block in a message
  stored through `push_to_chat`, so it is drawn again after a refresh (dashboard/chat-nho.js).
- **No empty claims.** When an answer says "đã nhớ", "đã quên" or "đã thu hồi" but no memory file
  changed and no memory tool recorded a write, a plain factual line is added below it, the same
  way an empty "xong em báo" is handled (`background_status`). Weaker models like to report
  success without ever calling the tool.

The files decide: `memory/` is looked at once before the turn and once after. Writes that live
outside those files (agent lessons in the lesson store) are reported via
`memory_control.note_change`.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import time
from pathlib import Path

import lang as lang_mod
import lang_registry
import lexicon
import localefmt
import memory_control as MC

# Chat transcripts and run logs change on every turn; they are records, not memory.
SKIP_DIRS = ('conversations', 'runs')
MAX_ITEMS = 5

_FACT_PREFIX = 'facts/'
_TRACKED_SUFFIXES = ('.md', '.json')
_KNOWN_ACTS = ('new', 'updated', 'forgot')
_FIELD_LIMIT = 120
# A fact written from chat carries `source: chat <date> (<start of the chat id>)`.
_SOURCE_CHAT_ID = re.compile(r'\(([0-9A-Za-z_-]{6,})\)\s*$')

_ACT_LABELS = {
    'new': ('Đã nhớ: ', 'Remembered: '),
    'forgot': ('Đã quên: ', 'Forgot: '),
    'updated': ('Đã cập nhật: ', 'Updated: '),
}


def _walk(root: Path):
    """Yield (posix path relative to `root`, absolute path) for each memory file, in sorted order."""
    if not root.is_dir():
        return
    # os.walk lets the log folders be cut off before they are entered. rglob went through every
    # daily log in conversations/ and stat'ed each one only to drop it, slow on a synced drive.
    for current, child_dirs, file_names in os.walk(root):
        child_dirs[:] = sorted(d for d in child_dirs if d not in SKIP_DIRS)
        base = Path(current)
        for file_name in sorted(file_names):
            candidate = base / file_name
            if candidate.suffix not in _TRACKED_SUFFIXES or not candidate.is_file():
                continue
            yield candidate.relative_to(root).as_posix(), candidate


def _is_fact(rel: str) -> bool:
    return rel.startswith(_FACT_PREFIX) and rel.endswith('.md')


def _fact_slug(rel: str) -> str:
    return rel.removeprefix(_FACT_PREFIX).removesuffix('.md')


def _mtimes(root: Path, only_facts: bool = False) -> dict[str, int]:
    """Modification time (ns) of each memory file; files that vanish mid-scan are skipped."""
    found: dict[str, int] = {}
    for rel, file_path in _walk(root):
        if only_facts and not _is_fact(rel):
            continue
        with contextlib.suppress(OSError):
            found[rel] = file_path.stat().st_mtime_ns
    return found


def snapshot(mem_dir) -> dict:
    """{files: {relpath: mtime}, titles, t0}. Cheap: a single stat per memory file."""
    root = Path(mem_dir)
    return {'files': _mtimes(root), 'titles': MC._index_titles(root), 't0': time.time()}


def _read_text(file_path: Path) -> str | None:
    try:
        return file_path.read_text(encoding='utf-8')
    except OSError:
        return None


def _title(root: Path, slug: str, titles: dict[str, str]) -> str:
    """Index title of a fact, else its first non-blank body line (80 chars), else the slug."""
    if titles.get(slug):
        return titles[slug]
    text = _read_text(root / 'facts' / f'{slug}.md')
    if text is None:
        return slug
    first = next((line.strip() for line in MC._split(text)[1].splitlines() if line.strip()), '')
    return first[:80] or slug


def _fact_meta(file_path: Path) -> dict:
    try:
        return MC._read(file_path.read_text(encoding='utf-8'))[0] or {}
    except (OSError, ValueError):
        return {}


def _someone_elses(root: Path, rel: str, mtime_ns: int, chat: str) -> bool:
    """True when another chat, or background work, wrote this memory while the turn ran.

    The `source` field names the originating chat by the first 8 characters of its id. Without
    such a source the memory belongs to someone else only if a background writer of the brain
    was active at the moment it changed.
    """
    origin = str(_fact_meta(root / rel).get('source') or '')
    match = _SOURCE_CHAT_ID.search(origin) if origin.startswith('chat ') else None
    if match and chat:
        return not str(chat).startswith(match.group(1))
    try:
        return bool(MC.background_at(str(root), mtime_ns / 1e9))
    except Exception:  # noqa: BLE001 - when it cannot be told, credit the memory to this turn
        return False


def facts_diff(snap: dict | None, mem_dir, chat: str = '') -> list[dict]:
    """Facts that were saved (new), changed (updated) or forgotten in the turn: [{slug, title, act}].

    `chat` is the id of this turn's chat; memories written meanwhile by another chat are left out.
    """
    if not snap:
        return []
    root = Path(mem_dir)
    earlier = {rel: ns for rel, ns in snap.get('files', {}).items() if _is_fact(rel)}
    current = _mtimes(root, only_facts=True)
    index_titles = MC._index_titles(root)
    report = []
    for rel in sorted(current):
        stamp = current[rel]
        if earlier.get(rel) == stamp:
            continue
        if _someone_elses(root, rel, stamp, chat):
            continue
        slug = _fact_slug(rel)
        report.append(
            {
                'slug': slug,
                'title': _title(root, slug, index_titles),
                'act': 'updated' if rel in earlier else 'new',
            }
        )
    titles_before = snap.get('titles') or {}
    for rel in sorted(earlier.keys() - current.keys()):
        slug = _fact_slug(rel)
        report.append({'slug': slug, 'title': titles_before.get(slug) or slug, 'act': 'forgot'})
    return report[:MAX_ITEMS]


def changed(snap: dict | None, mem_dir) -> bool:
    """Did the memory change during the turn, either on disk or through a write a tool noted?"""
    # No snapshot means nothing can be proven either way, so never accuse the answer.
    if not snap:
        return True
    root = Path(mem_dir)
    return _mtimes(root) != snap.get('files', {}) or MC.changed_since(
        root, float(snap.get('t0') or 0)
    )


# Receipt


def _known_act(act) -> str:
    return act if act in _KNOWN_ACTS else 'updated'


def _clip(value) -> str:
    return str(value or '')[:_FIELD_LIMIT]


def receipt_block(items: list[dict], brain_key: str) -> str:
    """Hidden block the dashboard turns into the receipt line with its undo button."""
    entries = [
        {
            'slug': _clip(entry.get('slug')),
            'title': _clip(entry.get('title')),
            'act': _known_act(entry.get('act')),
        }
        for entry in items
    ]
    body = json.dumps({'brain': str(brain_key or ''), 'items': entries}, ensure_ascii=False)
    # A "-->" inside the JSON would close the HTML comment too early.
    return f'<!-- NAOTA_NHO: {body.replace("-->", "- ->")} -->'


def receipt_text(items: list[dict]) -> str:
    """Readable line shown with the hidden block, for channels and screen readers without it."""
    parts = []
    for entry in items:
        vi, en = _ACT_LABELS[_known_act(entry.get('act'))]
        parts.append(localefmt.chu(vi, en) + str(entry.get('title') or ''))
    return ' · '.join(parts)


# Empty claims


def _patterns(text: str):
    """MEMORY_CLAIM patterns of the answer's language, or of every lexicon when it has none."""
    code = lang_registry.chuan_hoa('') or lang_mod.detect(text or '')[0]
    lexicon_module = lexicon.get(code)
    if lexicon_module is not None:
        return lexicon_module.MEMORY_CLAIM
    every = [lexicon.get(c) for c in lexicon.ma_list()]
    return tuple(pair for mod in every if mod is not None for pair in mod.MEMORY_CLAIM)


def detect_claim(text: str) -> str:
    """Name of the "remembered / forgot / revoked" pattern an answer contains, or ""."""
    # Same normalising and code-stripping as the promise check, so both judge the same text.
    import background_status as BS

    answer = str(text or '')
    if not answer.strip():
        return ''
    prose = BS._INLINE_CODE.sub(' ', BS._CODE_FENCE.sub(' ', answer))
    folded = BS._norm(prose)
    return next((name for name, rx in _patterns(answer) if rx.search(folded)), '')


def claim_note() -> str:
    return localefmt.chu(
        '⚠ Câu trả lời trên nói đã nhớ hoặc đã quên, nhưng trí nhớ của brain này không đổi gì. Nhắn lại '
        '"nhớ giúp: ..." hoặc "quên ..." để làm thật.',
        "⚠ I just said I remembered or forgot something, but this brain's memory did not change. "
        'Say "remember: ..." or "forget ..." again and I will really do it.',
    )
