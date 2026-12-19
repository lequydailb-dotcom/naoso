"""Brain memories and assistant lessons, managed by asking in chat.

The settings screens for this were dropped: nobody used them, and asking is easier than clicking.
The memory list on the Naota Core card and the lesson lists in an assistant's settings column are
gone; instead the owner asks in chat and Naota calls the `naota_memory` tool (system plugin
`naota-memory`), which works on every engine.

The rules themselves stay in `memory_control` and `agent_lessons`: a forgotten memory leaves only a
fingerprint so it is not learnt again, a revoked lesson is not re-learnt by the assistant, and the
learning switch is a file the model's own file tools cannot touch. This module just puts all of it
behind a single tool call.

`main.py` calls `wire(Deps(...))` once; `run(args, vault_root)` returns the text the model reads.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import agent_lessons as AL
import memory_control as MC

OUT_MAX = 7000  # API engines cut tool results at 8000 characters, so stay below that
BODY_PREVIEW = 160
_LESSON_PREVIEW = 220
_ELLIPSIS = '\u2026'


@dataclass(frozen=True)
class Deps:
    # vault root -> <brain>/memory
    memory_dir: Callable[[str], Path]
    # vault root -> [{slug, name}]
    agents: Callable[[str], list[dict]]
    # (root, slug, register) -> agent key or None
    agent_key: Callable[[str, str, bool], str | None]
    # () -> the lesson GoalStore, or None while it is not ready
    lesson_store: Callable[[], Any]
    # (root, slug) -> memory/agents/<slug>/MEMORY.md
    agent_memory_file: Callable[[str, str], Path]


class _Wired:
    deps: Deps | None = None


_wired = _Wired()


def wire(deps: Deps) -> Deps:
    """Install the callbacks from main.py; returns them for convenience."""
    _wired.deps = deps
    return _wired.deps


def _fit(text: str) -> str:
    """Keep a tool reply under OUT_MAX."""
    if len(text) > OUT_MAX:
        return text[:OUT_MAX] + '\n' + _ELLIPSIS + '(cắt bớt)'
    return text


def _flatten(text: str, n: int = BODY_PREVIEW) -> str:
    """`text` on one line, cut to `n` characters with an ellipsis."""
    flat = ' '.join(str(text or '').split())
    if len(flat) > n:
        return flat[: n - 1] + _ELLIPSIS
    return flat


def _agent_label(agent: dict) -> str:
    return agent.get('name') or agent['slug']


def _resolve_agent(deps: Deps, root: str, ref) -> tuple[dict | None, str]:
    """Resolve an assistant by slug or by name (case-insensitive). Returns (agent, error)."""
    wanted = str(ref or '').strip()
    if not wanted:
        return None, 'ERROR: thiếu agent (slug hoặc tên trợ lý).'
    roster = deps.agents(root) or []
    by_slug = next((agent for agent in roster if agent.get('slug') == wanted), None)
    if by_slug is not None:
        return by_slug, ''
    needle = wanted.casefold()
    names = [(agent, str(agent.get('name') or '').casefold()) for agent in roster]
    matches = [agent for agent, name in names if name == needle]
    if not matches:
        matches = [agent for agent, name in names if needle in name]
    if len(matches) > 1:
        listed = ', '.join(f'{agent.get("name")} ({agent.get("slug")})' for agent in matches)
        return None, 'ERROR: nhiều trợ lý khớp: ' + listed
    if matches:
        return matches[0], ''
    return None, f"ERROR: không có trợ lý '{wanted}' trong brain này."


def _where_label(scope: str) -> str:
    if scope == '*':
        return 'mọi nơi'
    if scope.startswith('dm:'):
        return 'chat riêng'
    if scope.startswith('team:'):
        return 'nhóm ' + scope[len('team:') :]
    return scope


def _on_off(flag) -> str:
    return 'BẬT' if flag else 'TẮT'


# Brain memories.


def _list_memories(deps: Deps, root: str) -> str:
    folder = deps.memory_dir(root)
    memories = MC.list_memories(folder)
    learning = _on_off(MC.learning_enabled(folder))
    profile = 'có' if MC.read_profile() else 'chưa có'
    forgotten = len(MC.forgotten(folder))
    summary = f'Ghi nhớ mới: {learning}. Hồ sơ chung: {profile}. Đã quên: {forgotten}.'
    if not memories:
        return summary + '\nBrain này chưa có ghi nhớ nào.'
    out = [summary, f'{len(memories)} ghi nhớ (slug | loại | nguồn | ngày | nội dung):']
    for memo in memories:
        when = memo['updated'] or memo['created'] or '-'
        shown = memo['body'] if memo['title'] == memo['slug'] else memo['title']
        cells = [memo['slug'], memo['type'] or '?', memo['source'] or '-', when, _flatten(shown)]
        out.append('- ' + ' | '.join(cells))
    return _fit('\n'.join(out))


def _memory_call(action, slug: str, bad_input: str):
    """Run a memory_control change; (result, None) or (None, error text)."""
    try:
        return action(), None
    except FileNotFoundError:
        return None, f"ERROR: không có ghi nhớ '{slug}'. Gọi op=list để xem slug đúng."
    except ValueError:
        return None, bad_input


def _edit_memory(deps: Deps, root: str, args: dict) -> str:
    slug = str(args.get('slug') or '').strip()
    text = str(args.get('text') or '').strip()
    if not (slug and text):
        return 'ERROR: edit cần slug (xem op=list) và text (nội dung mới).'
    folder = deps.memory_dir(root)
    _ignored, problem = _memory_call(
        lambda: MC.edit_memory(folder, slug, text),
        slug,
        'ERROR: slug hoặc nội dung không hợp lệ.',
    )
    return problem or "Đã sửa ghi nhớ '" + slug + "' (đánh dấu: chủ sửa)."


def _forget_memory(deps: Deps, root: str, args: dict) -> str:
    slug = str(args.get('slug') or '').strip()
    if slug == '':
        return 'ERROR: forget cần slug (xem op=list).'
    folder = deps.memory_dir(root)
    removed, problem = _memory_call(
        lambda: MC.forget_memory(folder, slug), slug, 'ERROR: slug không hợp lệ.'
    )
    if problem:
        return problem
    return (
        f"Đã quên '{removed['title']}'. Naota không tự học lại điều này từ chat cũ; lịch sử chat "
        'không bị xoá. Brain có git hoặc bản sao lưu thì nội dung cũ vẫn còn trong đó.'
    )


_TRUTHY = (True, 1, '1', 'true', 'on')


def _learning_switch(deps: Deps, root: str, args: dict) -> str:
    folder = deps.memory_dir(root)
    if 'enabled' not in args:
        return f'Ghi nhớ mới đang {_on_off(MC.learning_enabled(folder))}.'
    turn_on = args.get('enabled') in _TRUTHY
    MC.set_learning(folder, turn_on)
    if turn_on:
        return 'Đã BẬT lưu ghi nhớ mới cho brain này.'
    return 'Đã TẮT lưu ghi nhớ mới cho brain này. Những gì đã nhớ vẫn được dùng.'


def _shared_profile(args: dict) -> str:
    if 'text' in args:
        stored = MC.write_profile(str(args.get('text') or ''))
        return 'Đã lưu hồ sơ chung, dùng cho mọi brain.' if stored else 'Đã xoá hồ sơ chung.'
    profile = MC.read_profile()
    if not profile:
        return 'Chưa có hồ sơ chung.'
    return 'Hồ sơ chung (mọi brain):\n' + profile


# Lessons of one assistant.


def _legacy_file_lines(path: Path) -> list[str]:
    """Bullets of the old lessons section in an assistant's MEMORY.md; [] when unreadable."""
    try:
        if not path.is_file():
            return []
        return AL.legacy_lessons(path.read_text(encoding='utf-8'))
    except OSError:
        return []


def _list_lessons(deps: Deps, root: str, args: dict) -> str:
    agent, problem = _resolve_agent(deps, root, args.get('agent'))
    if problem:
        return problem
    slug = agent['slug']
    out = [f'Bài học của {_agent_label(agent)} ({slug}):']
    key = deps.agent_key(root, slug, False)
    store = deps.lesson_store()
    active = AL.lessons(store, key, status='active') if key and store is not None else []
    for lesson in active:
        scope = _where_label(lesson['scope'])
        text = _flatten(lesson['text'], _LESSON_PREVIEW)
        out.append(f'- L{lesson["id"]} | {scope} | {lesson["source"]} | {text}')
    old = _legacy_file_lines(deps.agent_memory_file(root, slug))
    out.extend(
        f'- C{number} | bài học cũ (MEMORY.md) | {_flatten(line, _LESSON_PREVIEW)}'
        for number, line in enumerate(old, 1)
    )
    if len(out) > 1:
        out.append(
            'Mã L... thu hồi bằng op=lesson_revoke; mã C... là dòng cũ trong file, gỡ bằng '
            'op=lesson_revoke với đúng mã đó.'
        )
    else:
        out.append('Chưa có bài học nào.')
    return _fit('\n'.join(out))


def _add_lesson(deps: Deps, root: str, args: dict) -> str:
    agent, problem = _resolve_agent(deps, root, args.get('agent'))
    if problem:
        return problem
    text = str(args.get('text') or '').strip()
    if not text:
        return 'ERROR: lesson_add cần text (một câu ngắn trợ lý cần nhớ).'
    store = deps.lesson_store()
    key = deps.agent_key(root, agent['slug'], True)
    if store is None or not key:
        return 'ERROR: kho bài học chưa sẵn sàng, thử lại sau vài giây.'
    new_id = AL.add(
        store, agent_key=key, scope='*', kind='method', text=text, source='owner', by='owner'
    )
    return f'Đã thêm bài học L{new_id} cho {_agent_label(agent)}, dùng ở mọi nơi.'


def _is_bullet(stripped: str) -> bool:
    return stripped.startswith(('- ', '* ')) and bool(stripped[2:].strip())


def _remove_legacy_line(path: Path, idx: int) -> str | None:
    """Delete bullet number `idx` (from 1) of the old lessons section; return its text or None."""
    try:
        original = path.read_text(encoding='utf-8')
    except OSError:
        return None
    kept = []
    in_section = False
    seen = 0
    removed = None
    for raw in original.splitlines(keepends=True):
        stripped = raw.strip()
        if stripped.startswith('## '):
            in_section = stripped == AL.LEGACY_HEADER
        elif in_section and _is_bullet(stripped):
            seen += 1
            if removed is None and seen == idx:
                removed = stripped[2:].strip()
                continue
        kept.append(raw)
    if removed is not None:
        path.write_text(''.join(kept), encoding='utf-8')
    return removed


def _revoke_lesson(deps: Deps, root: str, args: dict) -> str:
    agent, problem = _resolve_agent(deps, root, args.get('agent'))
    if problem:
        return problem
    code = str(args.get('id') or '').strip().upper()
    prefix, digits = code[:1], code[1:]
    if prefix == 'C' and digits.isdigit():
        removed = _remove_legacy_line(deps.agent_memory_file(root, agent['slug']), int(digits))
        if not removed:
            return f'ERROR: không có bài học cũ {code}.'
        return f'Đã gỡ bài học cũ: {_flatten(removed, _LESSON_PREVIEW)}'
    number = digits if prefix == 'L' else code
    if not number.isdigit():
        return 'ERROR: id là mã trong op=lessons, ví dụ L12 hoặc C3.'
    key = deps.agent_key(root, agent['slug'], False)
    store = deps.lesson_store()
    if store is None or not key:
        return f'ERROR: {_agent_label(agent)} chưa có bài học nào.'
    revoked = AL.revoke(store, int(number), by='owner', reason='owner_chat', agent_key=key)
    if not revoked:
        return f'ERROR: không có bài học L{number} đang dùng của trợ lý này.'
    return f'Đã thu hồi bài học L{number}. Trợ lý không tự học lại đúng câu này.'


# The tool's entry point.

OPS = ('list', 'edit', 'forget', 'learning', 'profile', 'lessons', 'lesson_add', 'lesson_revoke')

_READ_ONLY_OPS = ('list', 'lessons')


def _changes_something(op: str, args: dict) -> bool:
    if op in _READ_ONLY_OPS:
        return False
    # op=learning without `enabled` only reports the switch.
    return not (op == 'learning' and 'enabled' not in args)


def run(args: dict, vault_root: str) -> str:
    deps = _wired.deps
    if deps is None:
        return 'ERROR: máy chủ đang khởi động, thử lại sau vài giây.'
    params = args if isinstance(args, dict) else {}
    op = str(params.get('op') or '').strip()
    root = str(vault_root or '').strip()

    if op == 'profile':
        reply = _shared_profile(params)
        # The shared profile is what backs "I will remember how to address you", so mark the change.
        if root and 'text' in params:
            MC.note_change(deps.memory_dir(root))
        return reply
    if not root:
        return 'ERROR: chưa biết đang ở brain nào nên không đụng được trí nhớ.'

    handlers = {
        'list': lambda: _list_memories(deps, root),
        'edit': lambda: _edit_memory(deps, root, params),
        'forget': lambda: _forget_memory(deps, root, params),
        'learning': lambda: _learning_switch(deps, root, params),
        'lessons': lambda: _list_lessons(deps, root, params),
        'lesson_add': lambda: _add_lesson(deps, root, params),
        'lesson_revoke': lambda: _revoke_lesson(deps, root, params),
    }
    handler = handlers.get(op)
    if handler is None:
        return 'ERROR: op phải là một trong ' + ', '.join(OPS) + '.'
    reply = handler()
    # Record real writes so the turn's empty-claim check does not flag them.
    if _changes_something(op, params) and not reply.startswith('ERROR'):
        MC.note_change(deps.memory_dir(root))
    return reply
