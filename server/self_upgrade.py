"""Self-improvement when the owner asks for it: an assistant may change itself, the brain, and the
code of NAOSO itself (2026-11-15).

The owner said on 14/11/2026: "khi anh yêu cầu nó cải tiến thì nó cũng có thể thay đổi được chính
nó và cải tiến toàn bộ hệ thống được", and chose the broadest reach: the whole brain AND NAOSO's
source.

With Full access an assistant could already edit its own definition, a skill or a workflow by hand.
What the `naota_improve` tool (system/plugins/naota-improve) contributes is the three missing parts:

1. Limits. Only a turn the owner started (`la_chu`, or a Kanban job or reminder they created) may
   change anything; Auto's own wake-ups and customer bots may only propose. What can be written is
   the brain's own definitions (agents, skills, workflows, loops, memory, the brain's CLAUDE.md),
   never plugins, settings, or anything outside the brain.
2. A safety copy and undo. Every save keeps the earlier bytes under a numbered change and `undo`
   restores them; the undo is itself a change, so it can be reversed too. Edits made in chat could
   not be undone before (the receipt under an answer only removes NEW items).
3. A way into NAOSO's own code. `attach_source` adds the official repository to the chat with the
   in-chat GitHub feature (github_repos.attach). The server then checks, pushes, opens the PR,
   watches CI and merges when green, exactly as for any repository, and the Release workflow gives
   the version number. That needs a GitHub account allowed to push there (the maintainers); every
   other install gets a prefilled issue link instead (`report_url`, 2026-11-20).
   `schedule_update` triggers the same update as the Update button once the release exists, and
   only after the current turn is over, so the answer is stored before the restart. If the new
   version does not come up healthy the updater rolls back by itself.

Everything here is a plain function with explicit inputs; main.py plugs in the update hooks
(`wire`). No model is called from this module."""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable

from config import STATE_DIR
import release_repo  # kho phát hành của NAOSO

SOURCE_REPO = release_repo.REPO  # where every install pulls its updates from (updater.release_source)
STORE_DIR = STATE_DIR / 'self_upgrade'
# Background work that the owner created speaks for the owner.
OWNER_SCHEDULED = ('kanban', 'reminder')
MAX_CHARS = 200_000
DIFF_LINES = 60
HISTORY_KEEP = 300
SKILL_DESC_MAX = 1024  # matches skill_router.SKILL_DESC_MAX (the Agent Skills standard)
UPDATE_WAIT_S = 180.0  # how long the update may wait for the running turn to end

# Brain folders an improvement may write to, by their leading path parts, and the file kind of each.
_AREA_KINDS = {
    ('agents',): 'agent',
    ('skills',): 'skill',
    ('workflows',): 'workflow',
    ('Naota', 'loops'): 'loop',
    ('memory',): 'memory',
}
# Never writable, even when asked: settings and lists the owner manages on pages (and any dotted path).
_DENY_NAMES = {'learning.json', 'forgotten.json'}
_DEFINITION_KINDS = ('agent', 'workflow', 'loop')

_LEDGER_LOCK = threading.RLock()
_UPDATE: dict = {'start': None, 'versions': None, 'turn_busy': None, 'task': None}


class ImproveError(ValueError):
    """A request this module refuses; the message is ready to show to the person."""


def _say(vi: str, en: str) -> str:
    """Pick the text for the reader's language; plain Vietnamese when localefmt cannot be used."""
    try:
        import localefmt

        chosen = localefmt.chu(vi, en)
    except Exception:  # noqa: BLE001 - tools and tests run without the locale module
        chosen = vi
    return chosen


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _stamp(now) -> float:
    return float(time.time() if now is None else now)


def _ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


# Whose turn may change things ---------------------------------------------------------------


def owner_turn(turn: dict | None) -> bool:
    """True for a turn the owner started, from their own screen or from background work they
    created. A missing turn (loops, Auto's wake-ups, engines that cannot pass the key) is nobody,
    and never the owner."""
    return bool(turn) and (
        bool(turn.get('la_chu')) or str(turn.get('kenh') or '') in OWNER_SCHEDULED
    )


# Which files may be changed ------------------------------------------------------------------


def _area_kind(parts: tuple) -> str:
    """The file kind when `parts` points inside a writable area (not the folder itself), else ""."""
    for prefix, kind in _AREA_KINDS.items():
        if len(parts) > len(prefix) and parts[: len(prefix)] == prefix:
            return kind
    return ''


def resolve(brain_root: str, path: str) -> tuple:
    """(absolute Path, posix path relative to the brain, kind) of a file an improvement is allowed
    to write. Anything else raises ImproveError."""
    root_text = str(brain_root or '')
    root = Path(root_text).resolve()
    if not (root_text.strip() and root.is_dir()):
        raise ImproveError(_say('Không rõ brain đang làm việc.', 'Unknown working brain.'))
    requested = str(path or '').strip().replace('\\', '/')
    if not requested:
        raise ImproveError(_say('Thiếu path.', 'Missing path.'))
    candidate = Path(requested)
    absolute = (candidate if candidate.is_absolute() else root / candidate).resolve()
    if not absolute.is_relative_to(root):
        raise ImproveError(
            _say(
                'Chỉ sửa được file trong brain. Mã nguồn NAOSO sửa qua op=source.',
                "Only files inside the brain. NAOSO's own code goes through op=source.",
            )
        )
    rel_path = absolute.relative_to(root).as_posix()
    segments = tuple(rel_path.split('/'))
    if segments[-1] in _DENY_NAMES or any(seg.startswith('.') for seg in segments):
        raise ImproveError(
            _say(f'Không được sửa {rel_path}.', f'{rel_path} cannot be changed here.')
        )
    kind = 'brain_rules' if rel_path == 'CLAUDE.md' else _area_kind(segments)
    if not kind:
        raise ImproveError(
            _say(
                f'{rel_path} không thuộc vùng tự cải tiến (agents/, skills/, workflows/, '
                'Naota/loops/, memory/, CLAUDE.md của brain). Plugin dùng naota_plugin, cài đặt '
                'dùng công cụ riêng của nó.',
                f'{rel_path} is outside what an improvement may change (agents/, skills/, '
                "workflows/, Naota/loops/, memory/, the brain's CLAUDE.md). Plugins go through "
                'naota_plugin, settings through their own tools.',
            )
        )
    return absolute, rel_path, kind


def _frontmatter(text: str) -> dict | None:
    """The leading --- block as a dict; None when absent, never closed, unparsable or not a map."""
    end = text.find('\n---', 3) if text.startswith('---') else -1
    if end < 0:
        return None
    meta = None
    with contextlib.suppress(Exception):
        import fastyaml

        meta = fastyaml.safe_load(text[3:end])
    return meta if isinstance(meta, dict) else None


def _is_definition(kind: str, rel: str) -> bool:
    is_skill_file = kind == 'skill' and rel.endswith('/SKILL.md')
    return rel.endswith('.md') and (kind in _DEFINITION_KINDS or is_skill_file)


def validate(kind: str, rel: str, text: str) -> str:
    """ "" when the new text still loads, or the reason it would not. Only checks what would stop
    the file from loading."""
    blank = not text.strip()
    if blank:
        return _say(
            'Nội dung rỗng. Muốn bỏ một thay đổi thì dùng op=undo.',
            'Empty content. Use op=undo to drop a change.',
        )
    oversized = len(text) > MAX_CHARS
    if oversized:
        return _say(
            f'File quá dài (hơn {MAX_CHARS} ký tự).',
            f'File too long (over {MAX_CHARS} characters).',
        )
    if not _is_definition(kind, rel):
        return ''
    meta = _frontmatter(text)
    if meta is None:
        return _say(
            'File định nghĩa phải mở đầu bằng khối frontmatter --- hợp lệ.',
            'A definition file must start with a valid --- frontmatter block.',
        )
    return _skill_description_problem(meta) if kind == 'skill' else ''


def _skill_description_problem(meta: dict) -> str:
    """Why a skill's description would keep it from being found, or ""."""
    description = str(meta.get('description') or '')
    if not description.strip():
        return _say('Skill cần description.', 'A skill needs a description.')
    length = len(description)
    if length <= SKILL_DESC_MAX:
        return ''
    return _say(
        f'description của skill dài {length} ký tự, tối đa {SKILL_DESC_MAX} (NAOSO chỉ đọc '
        f'{SKILL_DESC_MAX} ký tự đầu để tìm skill).',
        f'The skill description is {length} characters, at most {SKILL_DESC_MAX} (NAOSO reads '
        'only that much to find a skill).',
    )


# The numbered list of changes, and the stored copies ----------------------------------------


def _store_for(brain_root: str) -> Path:
    canonical = str(Path(str(brain_root)).resolve())
    return STORE_DIR / hashlib.sha1(canonical.encode('utf-8')).hexdigest()[:12]


def _changes_file(brain_root: str) -> Path:
    return _store_for(brain_root) / 'changes.json'


def _copy_file(brain_root: str, digest: str) -> Path:
    return _store_for(brain_root) / 'blobs' / f'{digest}.txt'


def _read_ledger(brain_root: str) -> dict:
    """One brain's change list. If it is missing or damaged a fresh one starts; the brain's files
    are left alone either way."""
    stored = None
    with contextlib.suppress(Exception):
        stored = json.loads(_changes_file(brain_root).read_text(encoding='utf-8'))
    usable = isinstance(stored, dict) and isinstance(stored.get('changes'), list)
    return stored if usable else {'next': 1, 'changes': []}


def _write_ledger(brain_root: str, ledger: dict) -> None:
    destination = _changes_file(brain_root)
    _ensure_parent(destination)
    ledger['changes'] = ledger['changes'][-HISTORY_KEEP:]
    scratch = destination.with_suffix('.tmp')
    scratch.write_text(json.dumps(ledger, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(scratch, destination)


def _stash(brain_root: str, text: str) -> str:
    """Keep one copy of `text`, named by its sha256, and return that digest."""
    digest = _sha256(text)
    copy_path = _copy_file(brain_root, digest)
    if not copy_path.exists():
        _ensure_parent(copy_path)
        copy_path.write_text(text, encoding='utf-8', newline='')
    return digest


def _unstash(brain_root: str, digest: str) -> str | None:
    with contextlib.suppress(Exception):
        return _copy_file(brain_root, digest).read_text(encoding='utf-8')
    return None


def _replace_file(destination: Path, text: str) -> None:
    """Write `text` to a temporary sibling first, then swap it in, so readers never see half."""
    _ensure_parent(destination)
    scratch = destination.with_name(destination.name + '.naota-tmp')
    scratch.write_text(text, encoding='utf-8', newline='')
    os.replace(scratch, destination)


def _summarize_diff(rel: str, before: str, after: str) -> tuple:
    """(added lines, removed lines, unified diff shortened to DIFF_LINES lines)."""
    diff_lines = list(
        difflib.unified_diff(
            before.splitlines(), after.splitlines(), f'a/{rel}', f'b/{rel}', lineterm='', n=1
        )
    )
    added = removed = 0
    for row in diff_lines:
        if row.startswith('+') and not row.startswith('+++'):
            added += 1
        elif row.startswith('-') and not row.startswith('---'):
            removed += 1
    shown = diff_lines[:DIFF_LINES]
    overflow = len(diff_lines) - DIFF_LINES
    if overflow > 0:
        shown.append(f'... ({overflow} dòng diff nữa)')
    return added, removed, '\n'.join(shown)


def apply_edits(text: str, edits: Iterable[Any]) -> str:
    """Apply each {old, new} pair in turn; each `old` has to appear exactly once at that moment."""
    working = text
    for position, edit in enumerate(list(edits or []), 1):
        if not isinstance(edit, dict):
            raise ImproveError(
                _say(f'Sửa thứ {position} sai dạng.', f'Edit {position} is malformed.')
            )
        needle = str(edit.get('old') or '')
        replacement = '' if edit.get('new') is None else str(edit.get('new'))
        if not needle:
            raise ImproveError(
                _say(f'Sửa thứ {position} thiếu old.', f'Edit {position} has no old text.')
            )
        occurrences = working.count(needle)
        if occurrences != 1:
            raise ImproveError(
                _say(
                    f'Sửa thứ {position}: đoạn old xuất hiện {occurrences} lần, phải đúng 1 lần.',
                    f'Edit {position}: the old text occurs {occurrences} times, it must occur '
                    'exactly once.',
                )
            )
        working = working.replace(needle, replacement, 1)
    return working


def _number(ledger: dict, entry: dict) -> None:
    """Assign the ledger's next id to `entry` and add it to the list."""
    entry['id'] = int(ledger.get('next') or 1)
    ledger['next'] = entry['id'] + 1
    ledger['changes'].append(entry)


def _append_change(brain_root: str, entry: dict) -> None:
    with _LEDGER_LOCK:
        ledger = _read_ledger(brain_root)
        _number(ledger, entry)
        _write_ledger(brain_root, ledger)


def _system_skill_note(rel: str) -> str:
    """A warning when the saved skill is one the app ships; "" otherwise, or when unknown."""
    slug = rel.split('/')[1]
    shipped = False
    with contextlib.suppress(Exception):
        import system_sync

        shipped = bool(system_sync.is_system_skill(slug))
    if not shipped:
        return ''
    return _say(
        f'{slug} là skill hệ thống: bản trong brain này đã khác bản gốc nên sẽ không tự cập nhật '
        'theo app nữa (hoàn tác để nhận lại cập nhật).',
        f"{slug} is a system skill: this brain's copy now differs from the shipped one, so app "
        'updates no longer replace it (undo to get updates again).',
    )


def _change_entry(now, rel: str, kind: str, before: str, after_text: str, actor, counts) -> dict:
    """The fields every change record shares; callers fill in the reason and the extras. A change
    with no stored copy of the earlier text is one that created the file."""
    return {
        'at': _stamp(now),
        'path': rel,
        'kind': kind,
        'created': not before,
        'before': before,
        'after': _sha256(after_text),
        'reason': '',
        'actor': str(actor or '')[:120],
        'added': counts[0],
        'removed': counts[1],
        'undo_of': None,
        'undone_by': None,
    }


def save(
    brain_root: str,
    path: str,
    *,
    content: str | None = None,
    edits: list | None = None,
    reason: str = '',
    actor: str = '',
    now: float | None = None,
) -> dict:
    """Write one file of the brain, keeping a copy of what it held. Give either `content` (the
    complete new file) or `edits` ([{old, new}]), never both and never neither."""
    file_path, rel_path, kind = resolve(brain_root, path)
    if (content is not None) == bool(edits):
        raise ImproveError(
            _say(
                'Truyền content (cả file mới) HOẶC edits ([{old, new}]), không cả hai.',
                'Pass content (the whole new file) OR edits ([{old, new}]), not both.',
            )
        )
    with _LEDGER_LOCK:
        had_file = file_path.is_file()
        old_text = file_path.read_text(encoding='utf-8') if had_file else ''
        if edits and not had_file:
            raise ImproveError(
                _say(
                    f'{rel_path} chưa có, tạo mới thì truyền content.',
                    f'{rel_path} does not exist; pass content to create it.',
                )
            )
        new_text = apply_edits(old_text, edits) if edits else str(content)
        problem = validate(kind, rel_path, new_text)
        if problem:
            raise ImproveError(problem)
        if had_file and new_text == old_text:
            return {'unchanged': True, 'path': rel_path}
        saved_copy = _stash(brain_root, old_text) if had_file else ''
        _replace_file(file_path, new_text)
        added, removed, diff = _summarize_diff(rel_path, old_text, new_text)
        entry = _change_entry(now, rel_path, kind, saved_copy, new_text, actor, (added, removed))
        entry['reason'] = ' '.join(str(reason or '').split())[:300]
        _append_change(brain_root, entry)
    outcome = dict(entry, diff=diff)
    warning = _system_skill_note(rel_path) if kind == 'skill' else ''
    if warning:
        outcome['note'] = warning
    return outcome


def undo(brain_root: str, change_id: Any, *, actor: str = '', now: float | None = None) -> dict:
    """Put back the bytes from before change `change_id`; a file that change created is removed.
    The undo itself goes into the list as a new change."""
    try:
        number = int(str(change_id).lstrip('#'))
    except (TypeError, ValueError):
        raise ImproveError(
            _say('id phải là số (xem op=history).', 'id must be a number (see op=history).')
        )
    with _LEDGER_LOCK:
        ledger = _read_ledger(brain_root)
        change = next((item for item in ledger['changes'] if item.get('id') == number), None)
        if change is None:
            raise ImproveError(_say(f'Không có thay đổi #{number}.', f'No change #{number}.'))
        reverted_by = change.get('undone_by')
        if reverted_by:
            raise ImproveError(
                _say(
                    f'Thay đổi #{number} đã được hoàn tác bởi #{reverted_by}.',
                    f'Change #{number} was already undone by #{reverted_by}.',
                )
            )
        file_path, rel_path, kind = resolve(brain_root, change['path'])
        present = file_path.read_text(encoding='utf-8') if file_path.is_file() else ''
        safety_copy = _stash(brain_root, present) if file_path.is_file() else ''
        edited_since = bool(present) and _sha256(present) != change.get('after')
        was_created = bool(change.get('created'))
        restored = '' if was_created else _unstash(brain_root, change.get('before') or '')
        if restored is None:
            raise ImproveError(
                _say(
                    f'Mất bản sao lưu của thay đổi #{number}.',
                    f'The backup of change #{number} is gone.',
                )
            )
        if not was_created:
            _replace_file(file_path, restored)
        elif file_path.is_file():
            file_path.unlink()
        added, removed, diff = _summarize_diff(rel_path, present, restored)
        entry = _change_entry(now, rel_path, kind, safety_copy, restored, actor, (added, removed))
        entry.update(reason=f'undo #{number}', undo_of=number, removed_file=was_created)
        _number(ledger, entry)
        change['undone_by'] = entry['id']
        _write_ledger(brain_root, ledger)
    outcome = dict(entry, diff=diff)
    if edited_since:
        outcome['note'] = _say(
            'File đã bị sửa thêm sau thay đổi đó; bản hiện tại được giữ trong lần hoàn tác này '
            f'(hoàn tác #{entry["id"]} để lấy lại).',
            'The file changed again after that change; the current text is kept in this undo '
            f'(undo #{entry["id"]} to get it back).',
        )
    return outcome


def history(brain_root: str, limit: int = 10) -> list:
    with _LEDGER_LOCK:
        newest_first = _read_ledger(brain_root)['changes'][::-1]
    return newest_first[: max(1, int(limit))]


# Changing NAOSO's own source ----------------------------------------------------------------


def _is_source(full_name) -> bool:
    return str(full_name or '').lower() == SOURCE_REPO.lower()


def source_status(sid: str, brain_root: str) -> dict:
    """Is GitHub connected, and is the official repository attached to this chat (with its
    worktree)?"""
    import github_repos

    github = github_repos.status()
    linked = github_repos.session_repos(sid, brain_root) if sid else []
    ours = [row for row in linked if _is_source(row.get('full_name'))]
    attached = ours[-1] if ours else None
    return {
        'repo': SOURCE_REPO,
        'connected': bool(github.get('connected')),
        'has_git': bool(github.get('has_git')),
        'attached': attached,
        'can_write': bool(attached) or can_write_source(),
    }


def can_write_source() -> bool:
    """True only when GitHub confirms the connected account can push to the official repository,
    which in practice means a maintainer's install.

    `op=source` exists on every install, so until 2026-11-20 a user's NAOSO would clone the public
    repository, spend a whole turn editing, and then fail to push with "account X cannot write to
    vuongtex/naota". The owner asked on 20/11/2026 to keep the benefit (users contributing fixes)
    and lose the dead end, as simply as possible: without push rights nothing is cloned or edited,
    and the model writes a bug report (`report_url`) instead. Not connected, or GitHub not telling
    who may push (no `permissions`, or 401/403/404), means no. Any other failure (network) raises,
    so a maintainer hit by a GitHub hiccup is told to retry instead of getting a report link."""
    import github_repos
    from github_api import GitHubError

    repo_info: dict = {}
    if github_repos.status().get('connected'):
        try:
            repo_info = github_repos.client().repo(SOURCE_REPO)
        except GitHubError as error:
            if error.status not in (401, 403, 404):
                raise ImproveError(
                    _say(
                        f'Không hỏi được GitHub về {SOURCE_REPO}: {error}. Thử lại sau ít phút.',
                        f'Could not ask GitHub about {SOURCE_REPO}: {error}. Try again in a few '
                        'minutes.',
                    )
                )
            repo_info = {}
        except github_repos.RepoError:
            repo_info = {}
        except Exception as error:  # noqa: BLE001 - network trouble and similar
            name = type(error).__name__
            raise ImproveError(
                _say(
                    f'Không hỏi được GitHub về {SOURCE_REPO} ({name}). Thử lại sau ít phút.',
                    f'Could not ask GitHub about {SOURCE_REPO} ({name}). Try again in a few '
                    'minutes.',
                )
            )
    return (repo_info.get('permissions') or {}).get('push') is True


REPORT_URL_MAX = 7500  # GitHub returns 414 a little above 8 KB of URL; keep some browser headroom
_REPORT_CUT = '\n\n_(... cut to fit the link, details on request)_'


def _longest_fitting_prefix(body: str, room: int, encode) -> int:
    """The largest n such that body[:n] plus the cut note, once encoded, still fits in `room`."""
    lowest, highest = 0, len(body)
    while lowest < highest:
        probe = (lowest + highest + 1) // 2
        fits = len(encode(body[:probe] + _REPORT_CUT)) <= room
        lowest, highest = (probe, highest) if fits else (lowest, probe - 1)
    return lowest


def report_url(title: str, body: str, version: str = '') -> str:
    """Link to a new issue on the official repository with the title and body already filled in.
    Nothing is sent from here: the person reads it and clicks Submit (the owner's choice on
    20/11/2026 for how an install without push rights suggests a fix)."""
    from urllib.parse import quote

    def encode(text: str) -> str:
        return quote(text, safe='')

    headline = ' '.join(str(title or '').split())[:200]
    if not headline:
        raise ImproveError(
            _say(
                'Thiếu title: một dòng nói lỗi hay đề xuất là gì.',
                'Missing title: one line saying what the bug or proposal is.',
            )
        )
    footer = f'\n\n---\nNaota v{version}' if version else ''
    text = str(body or '').strip() + footer
    prefix = f'https://github.com/{SOURCE_REPO}/issues/new?title={encode(headline)}&body='
    space = REPORT_URL_MAX - len(prefix)
    encoded = encode(text)
    if len(encoded) <= space:
        return prefix + encoded
    cut_at = _longest_fitting_prefix(text, space, encode)
    return prefix + encode(text[:cut_at].rstrip() + _REPORT_CUT)


def attach_source(sid: str, brain_root: str) -> dict:
    """Add the official repository to this chat next to the ones it already has, and return its
    row (worktree, branch).

    That happens only on an install allowed to push there (`can_write_source`). Everywhere else
    nothing is cloned and the reply is `{"report": True}`, so the model drafts a bug report with
    `report_url` instead of editing code it could never deliver."""
    import github_repos

    if not sid:
        raise ImproveError(
            _say(
                'Chỉ gắn được trong một khung chat web (chưa rõ mã phiên).',
                'Only inside a web chat (no session id).',
            )
        )
    if not can_write_source():
        return {'repo': SOURCE_REPO, 'report': True, 'attached': None}
    linked = [
        row['full_name']
        for row in github_repos.session_repos(sid, brain_root)
        if row.get('full_name')
    ]
    if not any(map(_is_source, linked)):
        try:
            github_repos.attach(sid, brain_root, brain_root, [*linked, SOURCE_REPO])
        except github_repos.RepoError as error:
            raise ImproveError(str(error))
    state = source_status(sid, brain_root)
    if state['attached']:
        return state
    raise ImproveError(
        _say('Gắn repository không thành công.', 'Attaching the repository did not work.')
    )


# Updating this install ----------------------------------------------------------------------


def wire(
    start: Callable[[], Awaitable[dict]] | None = None,
    versions: Callable[[], Awaitable[tuple]] | None = None,
    turn_busy: Callable[[str], bool] | None = None,
) -> None:
    """main.py calls this. `start()` is what the Update button runs (it returns that JSON),
    `versions()` returns (current, latest), and `turn_busy(chat_id)` tells whether that chat still
    has a turn running. Passing None for one keeps whatever was wired before."""
    for name, hook in (('start', start), ('versions', versions), ('turn_busy', turn_busy)):
        if hook is not None:
            _UPDATE[name] = hook


def _version_key(version) -> tuple:
    numbers = re.findall(r'\d+', str(version or ''))[:3]
    return tuple(map(int, numbers)) or (0,)


def _newer(a: str, b: str) -> bool:
    return _version_key(a) > _version_key(b)


async def versions() -> tuple:
    lookup = _UPDATE.get('versions')
    if lookup is None:
        return '', ''
    try:
        current, latest = await lookup()
    except Exception:  # noqa: BLE001
        return '', ''
    return str(current or ''), str(latest or '')


async def _wait_for_turn(chat_id, wait_s, poll_s, sleep) -> None:
    """Sleep one interval, then poll until the chat's turn is over or `wait_s` runs out. A busy
    check that raises is taken as "finished"."""
    busy = _UPDATE.get('turn_busy')
    elapsed = 0.0
    await sleep(poll_s)
    while busy is not None and chat_id and elapsed < wait_s:
        try:
            running = busy(chat_id)
        except Exception:  # noqa: BLE001
            running = False
        if not running:
            return
        await sleep(poll_s)
        elapsed += poll_s


async def schedule_update(
    chat_id: str = '',
    *,
    wait_s: float = UPDATE_WAIT_S,
    poll_s: float = 2.0,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> dict:
    """Run the update once a newer release is out and the turn in `chat_id` has ended (so its
    answer is saved before the server restarts). Answers at once with what is going to happen; the
    update runs in the background."""
    if _UPDATE.get('start') is None:
        return {
            'ok': False,
            'error': _say('Máy chủ chưa nối đường cập nhật.', 'The update path is not wired.'),
        }
    current, latest = await versions()
    if not latest:
        return {
            'ok': False,
            'error': _say(
                'Chưa đọc được bản mới nhất trên GitHub, thử lại sau ít phút.',
                'Could not read the latest release from GitHub, try again in a few minutes.',
            ),
        }
    if not _newer(latest, current):
        return {
            'ok': False,
            'current': current,
            'latest': latest,
            'error': _say(
                f'Máy đang ở bản mới nhất v{current}. Thay đổi vừa merge chưa thành bản phát hành: '
                'workflow Release thường ra số mới vài phút sau merge, rồi image Docker đóng gói '
                'thêm 2 đến 5 phút. Thử lại sau.',
                f'This install is on the latest release v{current}. The merged change is not '
                'released yet: the Release workflow numbers it a few minutes after the merge, and '
                'the Docker image takes 2 to 5 more minutes. Try again later.',
            ),
        }
    reply = {'ok': True, 'current': current, 'latest': latest}
    pending = _UPDATE.get('task')
    if pending is not None and not pending.done():
        return {**reply, 'already': True}

    async def launch():
        await _wait_for_turn(chat_id, wait_s, poll_s, sleep)
        try:
            result = await _UPDATE['start']()
        except Exception as error:  # noqa: BLE001
            result = {'ok': False, 'error': f'{type(error).__name__}: {error}'}
        _UPDATE['last'] = result
        if not (result or {}).get('ok'):
            problem = (result or {}).get('error')
            print(f'[self_upgrade] update did not start: {problem}', flush=True)
        return result

    _UPDATE['task'] = asyncio.ensure_future(launch())
    return reply


def last_update() -> dict | None:
    return _UPDATE.get('last')
