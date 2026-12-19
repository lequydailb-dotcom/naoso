"""Improvement on the owner's request: an assistant may change itself, the brain, and Naota's own
code (2026-11-15).

The owner, 14/11/2026: "khi anh yêu cầu nó cải tiến thì nó cũng có thể thay đổi được chính nó và
cải tiến toàn bộ hệ thống được", and then picked the widest scope: everything in the brain AND
Naota's source code.

An assistant at Full access could already rewrite its own file or any skill or workflow by hand.
The tool `naota_improve` (system/plugins/naota-improve) adds the three things that were missing:

1. A boundary. Only a turn the owner started (`la_chu`, or a Kanban job or reminder the owner set
   up) may change anything here; Auto's own wake-ups and customer bots can only suggest. Writable
   paths are the brain's own definitions (agents, skills, workflows, loops, memory, the brain's
   CLAUDE.md), never plugins, settings or anything outside the brain.
2. Backup and undo. Each save keeps the previous bytes under a numbered change, and `undo` puts
   them back (an undo is a change too, so it can itself be undone). Edits made in chat had no undo
   before: the change receipt under an answer only removes NEW items.
3. A route for Naota's own code. `attach_source` attaches the official repo to the chat through
   GitHub in chat (github_repos.attach); the server checks, pushes, opens the PR, follows CI and
   merges on green as for any repo, and the Release workflow numbers the version. That only works
   on an install whose GitHub account can push there (its maintainers); every other install gets a
   prefilled issue link instead (`report_url`, 2026-11-20). `schedule_update` starts the same
   update as the Update button once that release exists, after the current turn has ended, so the
   answer is saved before the restart. The updater rolls back on its own when the new version does
   not come up healthy.

Plain functions taking explicit arguments; main.py connects the update entry points (`wire`).
Nothing here calls a model."""

from __future__ import annotations

import asyncio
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

SOURCE_REPO = 'vuongtex/naota'  # the repo every install updates from (updater.release_source)
STORE_DIR = STATE_DIR / 'self_upgrade'
OWNER_SCHEDULED = ('kanban', 'reminder')  # background work the owner set up carries their word
MAX_CHARS = 200_000
DIFF_LINES = 60
HISTORY_KEEP = 300
SKILL_DESC_MAX = 1024  # same as skill_router.SKILL_DESC_MAX (the Agent Skills standard)
UPDATE_WAIT_S = 180.0  # longest wait for the current turn to finish before updating

# Writable areas of the brain, keyed by their leading path parts, with the kind of file each holds.
_AREA_KINDS = {
    ('agents',): 'agent',
    ('skills',): 'skill',
    ('workflows',): 'workflow',
    ('Naota', 'loops'): 'loop',
    ('memory',): 'memory',
}
# Off limits even on request: switches and lists the owner sets on pages. Hidden paths too.
_DENY_NAMES = {'learning.json', 'forgotten.json'}
_DEFINITION_KINDS = ('agent', 'workflow', 'loop')

_LOCK = threading.RLock()
_UPDATE: dict = {'start': None, 'versions': None, 'turn_busy': None, 'task': None}


class ImproveError(ValueError):
    pass


def _say(vi: str, en: str) -> str:
    """The message in the reader's language, Vietnamese when localefmt is not available."""
    try:
        import localefmt

        return localefmt.chu(vi, en)
    except Exception:  # noqa: BLE001
        return vi


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _stamp(now) -> float:
    return float(time.time() if now is None else now)


# Who may ------------------------------------------------------------------------------------


def owner_turn(turn: dict | None) -> bool:
    """A turn the owner started: their own surface, or background work they set up. No turn at
    all (loops, Auto's wake-ups, engines that cannot carry the key) counts as nobody, never as the
    owner."""
    if not turn:
        return False
    return bool(turn.get('la_chu')) or str(turn.get('kenh') or '') in OWNER_SCHEDULED


# Where --------------------------------------------------------------------------------------


def _area_kind(parts: tuple) -> str:
    """Kind of a file under one of the writable areas (and not the area folder itself), or ""."""
    for prefix, kind in _AREA_KINDS.items():
        if len(parts) > len(prefix) and parts[: len(prefix)] == prefix:
            return kind
    return ''


def resolve(brain_root: str, path: str) -> tuple:
    """(absolute Path, relative posix path, kind) of a file an improvement may write; raises
    ImproveError for anything else."""
    root = Path(str(brain_root or '')).resolve()
    if not str(brain_root or '').strip() or not root.is_dir():
        raise ImproveError(_say('Không rõ brain đang làm việc.', 'Unknown working brain.'))
    wanted = str(path or '').strip().replace('\\', '/')
    if not wanted:
        raise ImproveError(_say('Thiếu path.', 'Missing path.'))
    given = Path(wanted)
    target = (given if given.is_absolute() else root / given).resolve()
    try:
        relative = target.relative_to(root).as_posix()
    except ValueError:
        raise ImproveError(
            _say(
                'Chỉ sửa được file trong brain. Mã nguồn Naota sửa qua op=source.',
                "Only files inside the brain. Naota's own code goes through op=source.",
            )
        )
    parts = tuple(relative.split('/'))
    hidden = any(part.startswith('.') for part in parts)
    if hidden or parts[-1] in _DENY_NAMES:
        raise ImproveError(
            _say(f'Không được sửa {relative}.', f'{relative} cannot be changed here.')
        )
    if relative == 'CLAUDE.md':
        return target, relative, 'brain_rules'
    kind = _area_kind(parts)
    if kind:
        return target, relative, kind
    raise ImproveError(
        _say(
            f'{relative} không thuộc vùng tự cải tiến (agents/, skills/, workflows/, Naota/loops/, '
            'memory/, CLAUDE.md của brain). Plugin dùng naota_plugin, cài đặt dùng công cụ riêng '
            'của nó.',
            f'{relative} is outside what an improvement may change (agents/, skills/, workflows/, '
            "Naota/loops/, memory/, the brain's CLAUDE.md). Plugins go through naota_plugin, "
            'settings through their own tools.',
        )
    )


def _frontmatter(text: str) -> dict | None:
    """The parsed leading --- block, or None when it is missing, unclosed, broken or not a map."""
    if not text.startswith('---'):
        return None
    close = text.find('\n---', 3)
    if close < 0:
        return None
    try:
        import fastyaml

        parsed = fastyaml.safe_load(text[3:close])
    except Exception:  # noqa: BLE001
        return None
    return parsed if isinstance(parsed, dict) else None


def _is_definition(kind: str, rel: str) -> bool:
    if not rel.endswith('.md'):
        return False
    return kind in _DEFINITION_KINDS or (kind == 'skill' and rel.endswith('/SKILL.md'))


def validate(kind: str, rel: str, text: str) -> str:
    """ "" when the new text keeps the file loadable, otherwise the reason. Checks only what would
    stop it from loading."""
    if not text.strip():
        return _say(
            'Nội dung rỗng. Muốn bỏ một thay đổi thì dùng op=undo.',
            'Empty content. Use op=undo to drop a change.',
        )
    if len(text) > MAX_CHARS:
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
    if kind != 'skill':
        return ''
    description = str(meta.get('description') or '')
    if not description.strip():
        return _say('Skill cần description.', 'A skill needs a description.')
    size = len(description)
    if size > SKILL_DESC_MAX:
        return _say(
            f'description của skill dài {size} ký tự, tối đa {SKILL_DESC_MAX} (Naota chỉ đọc '
            f'{SKILL_DESC_MAX} ký tự đầu để tìm skill).',
            f'The skill description is {size} characters, at most {SKILL_DESC_MAX} (Naota reads '
            'only that much to find a skill).',
        )
    return ''


# The change ledger --------------------------------------------------------------------------


def _brain_dir(brain_root: str) -> Path:
    resolved = str(Path(str(brain_root)).resolve())
    return STORE_DIR / hashlib.sha1(resolved.encode('utf-8')).hexdigest()[:12]


def _ledger_path(brain_root: str) -> Path:
    return _brain_dir(brain_root) / 'changes.json'


def _blob_path(brain_root: str, digest: str) -> Path:
    return _brain_dir(brain_root) / 'blobs' / f'{digest}.txt'


def _load(brain_root: str) -> dict:
    """The ledger of one brain. A missing or broken ledger starts over; the files themselves are
    never touched by that."""
    try:
        ledger = json.loads(_ledger_path(brain_root).read_text(encoding='utf-8'))
    except Exception:  # noqa: BLE001
        ledger = None
    if isinstance(ledger, dict) and isinstance(ledger.get('changes'), list):
        return ledger
    return {'next': 1, 'changes': []}


def _save_ledger(brain_root: str, d: dict) -> None:
    target = _ledger_path(brain_root)
    target.parent.mkdir(parents=True, exist_ok=True)
    d['changes'] = d['changes'][-HISTORY_KEEP:]
    staging = target.with_suffix('.tmp')
    staging.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(staging, target)


def _put_blob(brain_root: str, text: str) -> str:
    """Store `text` under its sha256 (once) and return the digest."""
    digest = _sha256(text)
    target = _blob_path(brain_root, digest)
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8', newline='')
    return digest


def _get_blob(brain_root: str, sha: str) -> str | None:
    try:
        return _blob_path(brain_root, sha).read_text(encoding='utf-8')
    except Exception:  # noqa: BLE001
        return None


def _write(full: Path, text: str) -> None:
    """Replace the file atomically through a sibling temporary file."""
    full.parent.mkdir(parents=True, exist_ok=True)
    staging = full.with_name(full.name + '.naota-tmp')
    staging.write_text(text, encoding='utf-8', newline='')
    os.replace(staging, full)


def _diff(rel: str, old: str, new: str) -> tuple:
    """(lines added, lines removed, a unified diff cut to DIFF_LINES lines)."""
    lines = list(
        difflib.unified_diff(
            old.splitlines(), new.splitlines(), f'a/{rel}', f'b/{rel}', lineterm='', n=1
        )
    )
    plus = sum(1 for line in lines if line.startswith('+') and not line.startswith('+++'))
    minus = sum(1 for line in lines if line.startswith('-') and not line.startswith('---'))
    preview = lines[:DIFF_LINES]
    hidden = len(lines) - DIFF_LINES
    if hidden > 0:
        preview.append(f'... ({hidden} dòng diff nữa)')
    return plus, minus, '\n'.join(preview)


def apply_edits(text: str, edits: Iterable[Any]) -> str:
    """Apply each {old, new} in order; every `old` must occur exactly once at that point."""
    result = text
    for number, edit in enumerate(list(edits or []), 1):
        if not isinstance(edit, dict):
            raise ImproveError(_say(f'Sửa thứ {number} sai dạng.', f'Edit {number} is malformed.'))
        before = str(edit.get('old') or '')
        after = edit.get('new')
        after = '' if after is None else str(after)
        if not before:
            raise ImproveError(
                _say(f'Sửa thứ {number} thiếu old.', f'Edit {number} has no old text.')
            )
        hits = result.count(before)
        if hits != 1:
            raise ImproveError(
                _say(
                    f'Sửa thứ {number}: đoạn old xuất hiện {hits} lần, phải đúng 1 lần.',
                    f'Edit {number}: the old text occurs {hits} times, it must occur exactly once.',
                )
            )
        result = result.replace(before, after, 1)
    return result


def _number(ledger: dict, entry: dict) -> None:
    """Give `entry` the ledger's next id and append it."""
    entry['id'] = int(ledger.get('next') or 1)
    ledger['next'] = entry['id'] + 1
    ledger['changes'].append(entry)


def _record(brain_root: str, entry: dict) -> dict:
    with _LOCK:
        ledger = _load(brain_root)
        _number(ledger, entry)
        _save_ledger(brain_root, ledger)
    return entry


def _system_skill_note(rel: str) -> str:
    """A note when the saved skill ships with the app, "" otherwise (or when that cannot be told)."""
    slug = rel.split('/')[1]
    try:
        import system_sync

        if not system_sync.is_system_skill(slug):
            return ''
    except Exception:  # noqa: BLE001
        return ''
    return _say(
        f'{slug} là skill hệ thống: bản trong brain này đã khác bản gốc nên sẽ không tự cập nhật '
        'theo app nữa (hoàn tác để nhận lại cập nhật).',
        f"{slug} is a system skill: this brain's copy now differs from the shipped one, so app "
        'updates no longer replace it (undo to get updates again).',
    )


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
    """Write one brain file and keep a backup. Pass `content` (the whole new file) or `edits`
    ([{old, new}]), exactly one of them."""
    full, rel, kind = resolve(brain_root, path)
    if (content is None) == (not edits):
        raise ImproveError(
            _say(
                'Truyền content (cả file mới) HOẶC edits ([{old, new}]), không cả hai.',
                'Pass content (the whole new file) OR edits ([{old, new}]), not both.',
            )
        )
    with _LOCK:
        existed = full.is_file()
        previous = full.read_text(encoding='utf-8') if existed else ''
        if not edits:
            updated = str(content)
        elif existed:
            updated = apply_edits(previous, edits)
        else:
            raise ImproveError(
                _say(
                    f'{rel} chưa có, tạo mới thì truyền content.',
                    f'{rel} does not exist; pass content to create it.',
                )
            )
        problem = validate(kind, rel, updated)
        if problem:
            raise ImproveError(problem)
        if existed and updated == previous:
            return {'unchanged': True, 'path': rel}
        backup = _put_blob(brain_root, previous) if existed else ''
        _write(full, updated)
        plus, minus, diff = _diff(rel, previous, updated)
        entry = {
            'at': _stamp(now),
            'path': rel,
            'kind': kind,
            'created': not existed,
            'before': backup,
            'after': _sha256(updated),
            'reason': ' '.join(str(reason or '').split())[:300],
            'actor': str(actor or '')[:120],
            'added': plus,
            'removed': minus,
            'undo_of': None,
            'undone_by': None,
        }
        _record(brain_root, entry)
    result = dict(entry, diff=diff)
    if kind == 'skill':
        note = _system_skill_note(rel)
        if note:
            result['note'] = note
    return result


def undo(brain_root: str, change_id: Any, *, actor: str = '', now: float | None = None) -> dict:
    """Restore the bytes from before change `change_id` (a file that change created is deleted).
    The undo is recorded as a change of its own."""
    try:
        wanted = int(str(change_id).lstrip('#'))
    except (TypeError, ValueError):
        raise ImproveError(
            _say('id phải là số (xem op=history).', 'id must be a number (see op=history).')
        )
    with _LOCK:
        ledger = _load(brain_root)
        target = next((c for c in ledger['changes'] if c.get('id') == wanted), None)
        if target is None:
            raise ImproveError(_say(f'Không có thay đổi #{wanted}.', f'No change #{wanted}.'))
        undone_by = target.get('undone_by')
        if undone_by:
            raise ImproveError(
                _say(
                    f'Thay đổi #{wanted} đã được hoàn tác bởi #{undone_by}.',
                    f'Change #{wanted} was already undone by #{undone_by}.',
                )
            )
        full, rel, kind = resolve(brain_root, target['path'])
        current = full.read_text(encoding='utf-8') if full.is_file() else ''
        snapshot = _put_blob(brain_root, current) if full.is_file() else ''
        drifted = bool(current) and _sha256(current) != target.get('after')
        if target.get('created'):
            if full.is_file():
                full.unlink()
            restored = ''
        else:
            restored = _get_blob(brain_root, target.get('before') or '')
            if restored is None:
                raise ImproveError(
                    _say(
                        f'Mất bản sao lưu của thay đổi #{wanted}.',
                        f'The backup of change #{wanted} is gone.',
                    )
                )
            _write(full, restored)
        plus, minus, diff = _diff(rel, current, restored)
        entry = {
            'at': _stamp(now),
            'path': rel,
            'kind': kind,
            'created': not snapshot,
            'before': snapshot,
            'after': _sha256(restored),
            'reason': f'undo #{wanted}',
            'actor': str(actor or '')[:120],
            'added': plus,
            'removed': minus,
            'undo_of': wanted,
            'undone_by': None,
            'removed_file': bool(target.get('created')),
        }
        _number(ledger, entry)
        target['undone_by'] = entry['id']
        _save_ledger(brain_root, ledger)
    result = dict(entry, diff=diff)
    if drifted:
        result['note'] = _say(
            'File đã bị sửa thêm sau thay đổi đó; bản hiện tại được giữ trong lần hoàn tác này '
            f'(hoàn tác #{entry["id"]} để lấy lại).',
            'The file changed again after that change; the current text is kept in this undo '
            f'(undo #{entry["id"]} to get it back).',
        )
    return result


def history(brain_root: str, limit: int = 10) -> list:
    with _LOCK:
        changes = _load(brain_root)['changes']
    return changes[::-1][: max(1, int(limit))]


# Naota's own code ---------------------------------------------------------------------------


def _is_source(full_name) -> bool:
    return str(full_name or '').lower() == SOURCE_REPO.lower()


def source_status(sid: str, brain_root: str) -> dict:
    """Whether GitHub is connected and the official repo is attached to this chat (with its
    worktree)."""
    import github_repos

    connection = github_repos.status()
    attached = None
    if sid:
        for row in github_repos.session_repos(sid, brain_root):
            if _is_source(row.get('full_name')):
                attached = row
    return {
        'repo': SOURCE_REPO,
        'connected': bool(connection.get('connected')),
        'has_git': bool(connection.get('has_git')),
        'attached': attached,
        'can_write': bool(attached) or can_write_source(),
    }


def can_write_source() -> bool:
    """True only when GitHub says the connected account may push to the official repo, which
    means a maintainer's install.

    Every install ships `op=source`, so before 2026-11-20 a user's Naota cloned the public repo,
    edited it for a whole turn and then failed to push with "account X cannot write to
    vuongtex/naota". The owner, 20/11/2026: keep the value (users sending fixes) without that dead
    end, in the smallest way: without write access nothing is cloned or edited and the model writes
    a bug report instead (`report_url`). Not connected, or GitHub not saying who may push
    (`permissions` missing, 401/403/404), counts as no. Any other failure (network) raises, so a
    maintainer whose GitHub hiccups is told to retry rather than handed a report link."""
    import github_repos
    from github_api import GitHubError

    if not github_repos.status().get('connected'):
        return False
    try:
        meta = github_repos.client().repo(SOURCE_REPO)
    except GitHubError as error:
        if error.status in (401, 403, 404):
            return False
        raise ImproveError(
            _say(
                f'Không hỏi được GitHub về {SOURCE_REPO}: {error}. Thử lại sau ít phút.',
                f'Could not ask GitHub about {SOURCE_REPO}: {error}. Try again in a few minutes.',
            )
        )
    except github_repos.RepoError:
        return False
    except Exception as error:  # noqa: BLE001 - network failures and the like
        failure = type(error).__name__
        raise ImproveError(
            _say(
                f'Không hỏi được GitHub về {SOURCE_REPO} ({failure}). Thử lại sau ít phút.',
                f'Could not ask GitHub about {SOURCE_REPO} ({failure}). Try again in a few '
                'minutes.',
            )
        )
    return (meta.get('permissions') or {}).get('push') is True


REPORT_URL_MAX = 7500  # GitHub answers 414 a little past 8 KB of URL; leave room for the browser
_REPORT_CUT = '\n\n_(... cut to fit the link, details on request)_'


def _longest_fitting_prefix(body: str, room: int, encode) -> int:
    """Length of the longest prefix of `body` whose encoded form, with the cut note, fits `room`."""
    low, high = 0, len(body)
    while low < high:
        middle = (low + high + 1) // 2
        if len(encode(body[:middle] + _REPORT_CUT)) <= room:
            low = middle
        else:
            high = middle - 1
    return low


def report_url(title: str, body: str, version: str = '') -> str:
    """A link opening a new issue on the official repo with title and body filled in. Nothing is
    sent: the person reads it and presses Submit (the owner, 20/11/2026: how an install that cannot
    push proposes a fix)."""
    from urllib.parse import quote

    def encode(text: str) -> str:
        return quote(text, safe='')

    title = ' '.join(str(title or '').split())[:200]
    if not title:
        raise ImproveError(
            _say(
                'Thiếu title: một dòng nói lỗi hay đề xuất là gì.',
                'Missing title: one line saying what the bug or proposal is.',
            )
        )
    body = str(body or '').strip()
    if version:
        body = f'{body}\n\n---\nNaota v{version}'
    base = f'https://github.com/{SOURCE_REPO}/issues/new?title={encode(title)}&body='
    room = REPORT_URL_MAX - len(base)
    whole = encode(body)
    if len(whole) <= room:
        return base + whole
    keep = _longest_fitting_prefix(body, room, encode)
    return base + encode(body[:keep].rstrip() + _REPORT_CUT)


def attach_source(sid: str, brain_root: str) -> dict:
    """Attach the official repo to this chat beside whatever it already has, returning its row
    (worktree, branch).

    Only on an install that can push to it (`can_write_source`). Anywhere else nothing is cloned
    and the answer is `{"report": True}`: the model writes a bug report with `report_url` rather
    than editing code it could never send."""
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
    current = [
        row['full_name']
        for row in github_repos.session_repos(sid, brain_root)
        if row.get('full_name')
    ]
    if not any(_is_source(name) for name in current):
        try:
            github_repos.attach(sid, brain_root, brain_root, current + [SOURCE_REPO])
        except github_repos.RepoError as error:
            raise ImproveError(str(error))
    status = source_status(sid, brain_root)
    if not status['attached']:
        raise ImproveError(
            _say('Gắn repository không thành công.', 'Attaching the repository did not work.')
        )
    return status


# Updating this install ----------------------------------------------------------------------


def wire(
    start: Callable[[], Awaitable[dict]] | None = None,
    versions: Callable[[], Awaitable[tuple]] | None = None,
    turn_busy: Callable[[str], bool] | None = None,
) -> None:
    """Called by main.py. `start()` is the Update button (returns its JSON), `versions()` gives
    (current, latest), `turn_busy(chat_id)` says a turn is still running in that chat. A None
    leaves the earlier hook in place."""
    hooks = {'start': start, 'versions': versions, 'turn_busy': turn_busy}
    _UPDATE.update({name: hook for name, hook in hooks.items() if hook is not None})


def _version_key(version) -> tuple:
    return tuple(int(part) for part in re.findall(r'\d+', str(version or ''))[:3]) or (0,)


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
    """Pause once, then keep polling until the chat's turn ends or `wait_s` has passed. A busy
    check that fails counts as finished."""
    is_busy = _UPDATE.get('turn_busy')
    waited = 0.0
    await sleep(poll_s)
    while is_busy is not None and chat_id and waited < wait_s:
        try:
            still_running = is_busy(chat_id)
        except Exception:  # noqa: BLE001
            return
        if not still_running:
            return
        await sleep(poll_s)
        waited += poll_s


async def schedule_update(
    chat_id: str = '',
    *,
    wait_s: float = UPDATE_WAIT_S,
    poll_s: float = 2.0,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> dict:
    """Start the update once a newer release exists and the turn in `chat_id` has ended (so the
    answer is saved before the server restarts). Returns right away with what will happen; the
    update itself runs in the background."""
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
    running = _UPDATE.get('task')
    if running is not None and not running.done():
        return {'ok': True, 'current': current, 'latest': latest, 'already': True}

    async def run():
        await _wait_for_turn(chat_id, wait_s, poll_s, sleep)
        try:
            outcome = await _UPDATE['start']()
        except Exception as error:  # noqa: BLE001
            outcome = {'ok': False, 'error': f'{type(error).__name__}: {error}'}
        _UPDATE['last'] = outcome
        if not (outcome or {}).get('ok'):
            print(
                f'[self_upgrade] update did not start: {(outcome or {}).get("error")}', flush=True
            )
        return outcome

    _UPDATE['task'] = asyncio.ensure_future(run())
    return {'ok': True, 'current': current, 'latest': latest}


def last_update() -> dict | None:
    return _UPDATE.get('last')
