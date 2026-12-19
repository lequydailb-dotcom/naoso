"""Registry of working folders plus per-session bindings for the Coding page.

What this module keeps
----------------------
The ordinary chat has no notion of "which project am I editing". Running every turn inside the
brain made the model wander through the wrong tree, left no record of where work happened, and
let two parallel jobs on one project trample each other. So this store remembers three things:

  1. the folders each brain has registered, and where they live on disk;
  2. per chat session (keyed by the `session_id` of `sessions.py`): the folder list, the branch,
     the worktree and the permission level that session runs with;
  3. restore points, which are git tags that `git reset --hard` can return to.

Folders, not repositories
-------------------------
A folder does not have to be a git repo to be registered. A scripts folder, a docs folder or a
brand new project are all fine places to work, and forcing `git init` first would be chores for
the user's sake of our data model. Git is something we DETECT: without it the branch, worktree
and restore point features simply stay hidden, and the chat itself can run `git init` because it
already stands in that folder.

Deliberate limits
-----------------
- Removing a folder from the registry never touches the disk. "Forget this" must never turn into
  "delete my source code".
- A worktree always gets its own fresh branch `naota/<session>` cut from the chosen base. Git
  refuses to check out one branch in two worktrees, and the base branch is nearly always checked
  out in the main tree already.
- No commits are made on the user's behalf. A restore point is a tag on the current HEAD: it can be
  added and removed without rewriting anyone's history.

Only the standard library is used (no main, no FastAPI), so a temp folder is enough to test it.
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import winproc  # hides the console window git would flash on Windows
from config import STATE_DIR
import localefmt

STORE_PATH = STATE_DIR / 'coding.json'
_registry_lock = threading.RLock()

# One fixed channel name for every Coding session. The folder id is deliberately left out: the
# folder is what a session works IN and may change mid-way, it is not who the session is. A
# session with no folder picked yet still needs a channel to open.
KENH = 'coding:phien'

# Session worktrees live outside the project tree on purpose, otherwise the project's own test,
# lint and build scans would trip over a full copy of itself.
WORKTREE_DIR = STATE_DIR / 'worktrees'

# Internal names, kept as they are so the stored registry needs no migration. The screen shows
# them as Plan / Auto / Full access. `suggest` still lets the hub block file writes, but the prompt
# block below also tells the engine to stop at a plan for the user to approve.
MUC_QUYEN = ('suggest', 'auto', 'full')
# New sessions start at `auto`: read, edit and test, but nothing pushed out. Full access is one
# click on the chip, so turning it on is a choice rather than something silently inherited.
MUC_QUYEN_MAC_DINH = 'auto'

NAME_LIMIT = 60
GIT_TIMEOUT_SECONDS = 30

NEEDS_GIT_VI = (
    'Thư mục này chưa phải repo git nên chưa có {viec}. '
    'Nhắn Naota `git init` giúp một câu là xong, rồi thử lại.'
)
NEEDS_GIT_EN = (
    'This folder is not a git repo yet, so it has no {viec}. '
    'Ask Naota to run `git init` once, then try again.'
)
# English wording for the feature names passed to `_git_workdir`.
_FEATURE_NAMES_EN = {'điểm hồi': 'restore points', 'worktree': 'worktrees'}

_NO_FOLDER_VI = 'Phiên này chưa gắn thư mục nào.'
_NO_FOLDER_EN = 'This session has no folder attached.'
_NOT_REGISTERED_VI = 'Thư mục không có trong sổ.'
_NOT_REGISTERED_EN = 'That folder is not registered.'
_MAX_RESTORE_POINTS = 20


def _needs_git_text(feature: str) -> str:
    english = _FEATURE_NAMES_EN.get(feature, feature)
    return localefmt.chu(NEEDS_GIT_VI.format(viec=feature), NEEDS_GIT_EN.format(viec=english))


class LoiCoding(Exception):
    """An error whose message is fit for the user; the routes return it verbatim with a 400."""


def _timestamp() -> float:
    return time.time()


def _sid_ngan(sid: str) -> str:
    """First eight alphanumeric characters of a session id, for branch, worktree and tag names.

    Unique enough inside one brain and still readable on a phone. Anything that is not a letter or
    digit is dropped because the result goes straight into a git ref name.
    """
    short = re.sub(r'[^0-9a-zA-Z]', '', str(sid or ''))[:8]
    return short if short else 'phien'


# ---------------------------------------------------------------------------
# The JSON file
# ---------------------------------------------------------------------------
def _blank_registry() -> dict:
    return {'version': 2, 'thu_muc': [], 'phien': {}}


def _upgrade_legacy(registry: dict) -> dict:
    """Bring a version 1 registry (`repos` list, per-session `repo`) up to the current shape.

    Done on every read instead of through a migration script: the file is tiny, and a step the
    operator has to remember after an update is a step somebody will skip.
    """
    legacy_list = registry.get('repos')
    if isinstance(legacy_list, list) and not registry.get('thu_muc'):
        registry['thu_muc'] = registry.pop('repos')
    registry.pop('repos', None)
    for binding in (registry.get('phien') or {}).values():
        if not isinstance(binding, dict):
            continue
        if 'repo' in binding and 'thu_muc' not in binding:
            binding['thu_muc'] = binding.pop('repo')
        # Sessions may hold several folders now. `thu_muc` stays as the MAIN one (where the
        # engine runs and git commands go), so an old binding keeps working unchanged.
        if not isinstance(binding.get('thu_mucs'), list):
            main_id = (binding.get('thu_muc') or '').strip()
            binding['thu_mucs'] = [main_id] if main_id else []
        binding.pop('repo', None)
    registry['version'] = 2
    return registry


def _load() -> dict:
    try:
        registry = json.loads(STORE_PATH.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return _blank_registry()
    except Exception:
        # Unreadable file (disk filled mid-write, a bad hand edit). Set it aside and start fresh:
        # raising here would lock the whole Coding page over a list rebuilt in half a minute.
        try:
            STORE_PATH.rename(STORE_PATH.with_suffix('.json.hong'))
        except Exception:
            pass
        return _blank_registry()
    if not isinstance(registry, dict):
        return _blank_registry()
    if not isinstance(registry.get('thu_muc'), list):
        registry['thu_muc'] = []
    if not isinstance(registry.get('phien'), dict):
        registry['phien'] = {}
    return _upgrade_legacy(registry)


def _persist(registry: dict) -> None:
    STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
    staging = STORE_PATH.with_suffix('.json.tmp')
    staging.write_text(json.dumps(registry, ensure_ascii=False, indent=2), encoding='utf-8')
    staging.replace(STORE_PATH)


# ---------------------------------------------------------------------------
# Git: something we read off a folder, never a requirement to register it
# ---------------------------------------------------------------------------
def _run_git(argv: List[str], workdir: str) -> str:
    """Run `git <argv>` in `workdir` and return trimmed stdout; raise LoiCoding on any failure.

    The last line of git's own stderr is passed to the user on purpose: "fatal: 'x' is already
    checked out at '/y'" explains the problem better than any summary we could write.
    """
    try:
        proc = subprocess.run(
            ['git', *argv],
            cwd=workdir,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=GIT_TIMEOUT_SECONDS,
            creationflags=winproc.no_window(),
        )
    except FileNotFoundError:
        raise LoiCoding(
            localefmt.chu('Máy này chưa cài git.', 'git is not installed on this machine.')
        )
    except subprocess.TimeoutExpired:
        command_text = ' '.join(argv)
        raise LoiCoding(
            localefmt.chu(
                f'Lệnh git chạy quá {GIT_TIMEOUT_SECONDS} giây, đã dừng: git {command_text}',
                f'The git command ran over {GIT_TIMEOUT_SECONDS} seconds and was stopped: '
                f'git {command_text}',
            )
        )
    if proc.returncode == 0:
        return (proc.stdout or '').strip()
    output_lines = (proc.stderr or proc.stdout or '').strip().splitlines()
    reason_vi = output_lines[-1] if output_lines else 'không rõ lý do'
    reason_en = output_lines[-1] if output_lines else 'unknown reason'
    raise LoiCoding(
        localefmt.chu(f'git {argv[0]} hỏng: {reason_vi}', f'git {argv[0]} failed: {reason_en}')
    )


def la_git(duong_dan: str) -> bool:
    """Whether this folder is the root of a git repo. Informational only, nothing is blocked on it.

    Only the EXISTENCE of `.git` is checked: in a worktree or a submodule `.git` is a file that
    points elsewhere, and demanding a directory would reject exactly the trees this page creates.
    """
    try:
        marker = Path(duong_dan).expanduser().resolve() / '.git'
        return marker.exists()
    except Exception:
        return False


def _probe_git(folder: str, argv: List[str]) -> Optional[str]:
    """Output of a read-only git query, or None when the folder is no repo or git fails."""
    if la_git(folder):
        try:
            return _run_git(argv, folder)
        except Exception:
            pass
    return None


def nhanh_hien_tai(duong_dan: str) -> str:
    """Name of the checked-out branch; "" for a non-repo, a detached HEAD or a read error."""
    head_name = _probe_git(duong_dan, ['rev-parse', '--abbrev-ref', 'HEAD'])
    if head_name is None or head_name == 'HEAD':
        return ''
    return head_name


def danh_sach_nhanh(duong_dan: str) -> List[str]:
    listing = _probe_git(duong_dan, ['for-each-ref', '--format=%(refname:short)', 'refs/heads'])
    names = (line.strip() for line in (listing or '').splitlines())
    return [name for name in names if name]


def cay_sach(duong_dan: str) -> bool:
    """True only when the working tree has no uncommitted change; False for a non-repo or error.

    Leaning towards "dirty" is intended: a false dirty costs one extra warning, a false clean lets
    someone believe there is nothing to lose right before a rollback.
    """
    return _probe_git(duong_dan, ['status', '--porcelain']) == ''


# ---------------------------------------------------------------------------
# Folder registry
# ---------------------------------------------------------------------------
def danh_sach_thu_muc(brain: str = '') -> List[Dict[str, Any]]:
    folders = _load()['thu_muc']
    if brain:
        folders = [entry for entry in folders if (entry.get('brain') or '') == brain]
    return [dict(entry) for entry in folders]


def thu_muc(tid: str) -> Optional[Dict[str, Any]]:
    match = next((entry for entry in _load()['thu_muc'] if entry.get('id') == tid), None)
    return dict(match) if match is not None else None


def _resolve_folder(raw: str) -> Path:
    """Turn user input into an existing absolute directory, or raise a readable LoiCoding."""
    if not raw:
        raise LoiCoding(localefmt.chu('Chưa nhập đường dẫn thư mục.', 'No folder path entered.'))
    folder = Path(raw).expanduser()
    try:
        folder = folder.resolve()
    except Exception:
        raise LoiCoding(
            localefmt.chu(f'Đường dẫn không đọc được: {raw}', f'Cannot read path: {raw}')
        )
    if not folder.is_dir():
        raise LoiCoding(
            localefmt.chu(f'Không có thư mục {folder}', f'Folder does not exist: {folder}')
        )
    return folder


def them_thu_muc(
    duong_dan: str, brain: str = '', ten: str = '', nguon: str = '', repo: str = ''
) -> Dict[str, Any]:
    """Register a folder as a workplace. A git repo is NOT required.

    Only three inputs are refused: an empty string, a path that cannot be resolved, and something
    that is not a directory. Whether it has git is read later.

    `nguon="github"` with `repo="owner/name"` tags a clone made by github_repos. Such a folder keeps
    its entry when a chat unpins it, and only github_repos removes it from disk (spec section 5.3).
    """
    folder = _resolve_folder(str(duong_dan or '').strip())
    location = str(folder)
    owner_brain = brain or ''
    with _registry_lock:
        registry = _load()
        for entry in registry['thu_muc']:
            if entry.get('duong_dan') != location or (entry.get('brain') or '') != owner_brain:
                continue
            # Already registered for this brain: refresh the GitHub tag if it changed.
            if nguon and (entry.get('nguon') != nguon or entry.get('repo') != repo):
                entry['nguon'], entry['repo'] = nguon, repo
                _persist(registry)
            return dict(entry)
        display_name = str(ten).strip() or folder.name
        entry = {
            'id': uuid.uuid4().hex[:12],
            'ten': display_name[:NAME_LIMIT],
            'duong_dan': location,
            'brain': owner_brain,
            'them_luc': _timestamp(),
        }
        if nguon:
            entry['nguon'], entry['repo'] = nguon, repo
        registry['thu_muc'].append(entry)
        _persist(registry)
        return dict(entry)


def bo_thu_muc(tid: str) -> bool:
    """Drop the folder from the REGISTRY only. Nothing on disk is touched (see the module doc)."""
    with _registry_lock:
        registry = _load()
        kept = [entry for entry in registry['thu_muc'] if entry.get('id') != tid]
        if len(kept) == len(registry['thu_muc']):
            return False
        registry['thu_muc'] = kept
        _persist(registry)
        return True


# ---------------------------------------------------------------------------
# Session bindings
# ---------------------------------------------------------------------------
def rang_buoc(sid: str) -> Dict[str, Any]:
    return dict(_load()['phien'].get(str(sid or ''), {}))


def _dedupe_folder_ids(requested: List[str]) -> List[str]:
    """Drop blanks and repeats while keeping order (the first id is the main folder)."""
    ordered: List[str] = []
    for raw_id in requested:
        folder_id = str(raw_id or '').strip()
        if not folder_id or folder_id in ordered:
            continue
        if not thu_muc(folder_id):
            raise LoiCoding(localefmt.chu(_NOT_REGISTERED_VI, _NOT_REGISTERED_EN))
        ordered.append(folder_id)
    return ordered


def _store_binding(registry: dict, sid: str, binding: dict) -> None:
    binding.setdefault('muc_quyen', MUC_QUYEN_MAC_DINH)
    binding['sua_luc'] = _timestamp()
    registry['phien'][sid] = binding
    _persist(registry)


def dat_rang_buoc(
    sid: str,
    *,
    thu_muc_id: Optional[str] = None,
    nhanh: Optional[str] = None,
    muc_quyen: Optional[str] = None,
    worktree: Optional[str] = None,
    thu_muc_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Update a session binding field by field; any argument left as None keeps its old value.

    `thu_muc_id=""` is meaningful: it detaches the folder and the session chats in the brain again.

    `thu_muc_ids` replaces the WHOLE folder list at once. Its first item is the main folder, where
    the engine runs and every git action happens; an empty list detaches everything.
    """
    sid = str(sid or '').strip()
    if not sid:
        raise LoiCoding(localefmt.chu('Thiếu session id.', 'Missing session id.'))
    if muc_quyen is not None and muc_quyen not in MUC_QUYEN:
        allowed = ', '.join(MUC_QUYEN)
        raise LoiCoding(
            localefmt.chu(
                f'Mức quyền phải là một trong {allowed}.',
                f'Permission level must be one of {allowed}.',
            )
        )
    if thu_muc_id and not thu_muc(thu_muc_id):
        raise LoiCoding(localefmt.chu(_NOT_REGISTERED_VI, _NOT_REGISTERED_EN))
    if thu_muc_ids is not None:
        thu_muc_ids = _dedupe_folder_ids(thu_muc_ids)
    with _registry_lock:
        registry = _load()
        binding = dict(registry['phien'].get(sid, {}))
        if thu_muc_ids is not None:
            previous_main = (binding.get('thu_muc') or '').strip()
            binding['thu_mucs'] = list(thu_muc_ids)
            binding['thu_muc'] = thu_muc_ids[0] if thu_muc_ids else ''
            # Branch and worktree belong to the MAIN folder. Adding or removing an extra folder
            # must not wipe a worktree that still holds work in progress.
            main_changed = binding['thu_muc'] != previous_main
        elif thu_muc_id is not None:
            binding['thu_muc'] = thu_muc_id
            binding['thu_mucs'] = [thu_muc_id] if thu_muc_id else []
            # A new folder makes the old worktree and branch meaningless; keeping them would leave
            # a dead path in the binding for the next turn to run in.
            main_changed = True
        else:
            main_changed = False
        if main_changed:
            binding['worktree'] = ''
            binding['nhanh'] = ''
        overrides = (('nhanh', nhanh), ('muc_quyen', muc_quyen), ('worktree', worktree))
        for field, value in overrides:
            if value is not None:
                binding[field] = value
        _store_binding(registry, sid, binding)
        return dict(binding)


def sessions_using(tid: str) -> List[str]:
    """Session ids whose binding still lists folder `tid` (main or extra)."""
    users = []
    for sid, binding in _load()['phien'].items():
        listed = binding.get('thu_mucs')
        if not isinstance(listed, list):
            listed = [binding.get('thu_muc') or '']
        if tid and (tid in listed or binding.get('thu_muc') == tid):
            users.append(sid)
    return users


def xoa_rang_buoc(sid: str) -> None:
    with _registry_lock:
        registry = _load()
        removed = registry['phien'].pop(str(sid or ''), None)
        if removed is not None:
            _persist(registry)


def _worktree_map(binding: dict) -> dict:
    per_folder = binding.get('worktrees')
    return per_folder if isinstance(per_folder, dict) else {}


def worktree_thu_muc(sid: str, tid: str) -> str:
    """This session's worktree of folder `tid` (one per GitHub repo), or ""."""
    per_folder = rang_buoc(sid).get('worktrees')
    if not isinstance(per_folder, dict):
        return ''
    return str(per_folder.get(str(tid or ''), '') or '')


def dat_worktree_thu_muc(sid: str, tid: str, path: str) -> None:
    """Record (or clear with "") the session's worktree of one folder. Only github_repos calls it."""
    sid = str(sid or '').strip()
    tid = str(tid or '').strip()
    if not (sid and tid):
        return
    with _registry_lock:
        registry = _load()
        binding = dict(registry['phien'].get(sid, {}))
        per_folder = dict(binding.get('worktrees') or {})
        if path:
            per_folder[tid] = str(path)
        else:
            per_folder.pop(tid, None)
        binding['worktrees'] = per_folder
        _store_binding(registry, sid, binding)


def muc_quyen_cua_phien(sid: str) -> str:
    return rang_buoc(sid).get('muc_quyen') or MUC_QUYEN_MAC_DINH


def _bound_folder_ids(binding: dict) -> List[str]:
    listed = binding.get('thu_mucs')
    if isinstance(listed, list):
        return listed
    main_id = (binding.get('thu_muc') or '').strip()
    return [main_id] if main_id else []


def thu_muc_cua_phien(sid: str) -> List[Dict[str, Any]]:
    """Every folder bound to the session, in order; the FIRST is the main folder.

    Ids no longer in the registry are skipped, otherwise the next turn would tell the engine about
    a path that is gone.

    Each record carries `lam_viec`: where this session actually works in that folder, its own
    worktree when it has one (GitHub repos), else the folder itself. Prompts and tool roots must
    use it, not `duong_dan`.
    """
    binding = rang_buoc(sid)
    per_folder = _worktree_map(binding)
    folders = []
    for folder_id in _bound_folder_ids(binding):
        entry = thu_muc(folder_id)
        if not entry:
            continue
        own_tree = str(per_folder.get(folder_id) or '')
        entry['lam_viec'] = own_tree if own_tree and Path(own_tree).is_dir() else entry['duong_dan']
        folders.append(entry)
    return folders


def cwd_cua_phien(sid: str) -> str:
    """Directory the engine must run in, or "" when the session has no folder.

    This is the only call main.py needs on the chat path. An empty answer keeps the old behaviour
    (run in the brain), so ordinary chats are untouched and a Coding session without a folder can
    still chat right away.

    A worktree deleted by hand outside the app falls back to the folder itself instead of raising:
    losing a scratch directory should not stop the whole session from sending messages.
    """
    binding = rang_buoc(sid)
    main_id = binding.get('thu_muc') or ''
    # A GitHub repo as main folder runs in this session's own worktree of it.
    repo_tree = str(_worktree_map(binding).get(main_id) or '')
    if repo_tree and Path(repo_tree).is_dir():
        return repo_tree
    session_tree = (binding.get('worktree') or '').strip()
    if session_tree and Path(session_tree).is_dir():
        return session_tree
    entry = thu_muc(main_id)
    if entry and Path(entry['duong_dan']).is_dir():
        return entry['duong_dan']
    return ''


def _git_workdir(sid: str, feature: str) -> str:
    """The session's cwd once it is known to be a git repo; otherwise explain how to get there."""
    workdir = cwd_cua_phien(sid)
    if not workdir:
        raise LoiCoding(localefmt.chu(_NO_FOLDER_VI, _NO_FOLDER_EN))
    if not la_git(workdir):
        raise LoiCoding(_needs_git_text(feature))
    return workdir


# ---------------------------------------------------------------------------
# Worktrees
# ---------------------------------------------------------------------------
def tao_worktree(sid: str) -> Dict[str, Any]:
    """Open a private worktree for the session on a new branch `naota/<session>` from the base.

    A NEW branch, because git will not check out one branch in two worktrees and the base branch is
    almost always checked out in the main tree.
    """
    binding = rang_buoc(sid)
    folder = thu_muc(binding.get('thu_muc') or '')
    if not folder:
        raise LoiCoding(localefmt.chu(_NO_FOLDER_VI, _NO_FOLDER_EN))
    current_tree = (binding.get('worktree') or '').strip()
    if current_tree and Path(current_tree).is_dir():
        return {'worktree': current_tree, 'nhanh': binding.get('nhanh') or '', 'da_co': True}
    repo_root = folder['duong_dan']
    if not la_git(repo_root):
        raise LoiCoding(_needs_git_text('worktree'))
    base_ref = binding.get('nhanh') or nhanh_hien_tai(repo_root) or 'HEAD'
    short_id = _sid_ngan(sid)
    branch_name = f'naota/{short_id}'
    target_dir = WORKTREE_DIR / f'{folder["id"]}-{short_id}'
    WORKTREE_DIR.mkdir(parents=True, exist_ok=True)
    # Removing a worktree leaves its branch behind, so a second "open" would hit "a branch named
    # ... already exists" with `-b`. Reusing the branch is also what the user wants: their
    # unfinished work sits on it.
    if branch_name in danh_sach_nhanh(repo_root):
        add_args = [str(target_dir), branch_name]
    else:
        add_args = ['-b', branch_name, str(target_dir), base_ref]
    _run_git(['worktree', 'add', *add_args], repo_root)
    dat_rang_buoc(sid, worktree=str(target_dir), nhanh=branch_name)
    return {'worktree': str(target_dir), 'nhanh': branch_name, 'da_co': False}


def go_worktree(sid: str, ep: bool = False) -> Dict[str, Any]:
    """Remove the session's worktree.

    With uncommitted changes and no `ep`, refuse and say where the tree is kept. Silently dropping
    a folder with work in it is the kind of loss nobody expects.
    """
    binding = rang_buoc(sid)
    tree = (binding.get('worktree') or '').strip()
    if not tree:
        return {
            'da_go': False,
            'ly_do': localefmt.chu('Phiên này không có worktree.', 'This session has no worktree.'),
        }
    folder = thu_muc(binding.get('thu_muc') or '')
    if not folder:
        raise LoiCoding(localefmt.chu(_NO_FOLDER_VI, _NO_FOLDER_EN))
    has_unsaved_work = Path(tree).is_dir() and not ep and not cay_sach(tree)
    if has_unsaved_work:
        return {
            'da_go': False,
            'giu_tai': tree,
            'ly_do': localefmt.chu(
                f'Worktree còn sửa đổi chưa commit, đang giữ tại {tree}',
                f'The worktree has uncommitted changes, kept at {tree}',
            ),
        }
    _run_git(['worktree', 'remove', '--force', tree], folder['duong_dan'])
    dat_rang_buoc(sid, worktree='')
    return {'da_go': True}


# ---------------------------------------------------------------------------
# Restore points
# ---------------------------------------------------------------------------
def _next_restore_tag(sid: str, workdir: str) -> str:
    prefix = f'naota/{_sid_ngan(sid)}/'
    try:
        existing = _run_git(['tag', '--list', prefix + '*'], workdir).splitlines()
    except Exception:
        existing = []
    numbers = [0]
    for tag_name in existing:
        last_part = tag_name.strip().rsplit('/', 1)[-1]
        if last_part.isdigit():
            numbers.append(int(last_part))
    return f'{prefix}{max(numbers) + 1}'


def tao_diem_hoi(sid: str) -> Dict[str, Any]:
    """Tag the current HEAD so it can be rolled back to. Never commits anything.

    A repo with no commit has no HEAD to tag; that is common right after `git init`, so say it
    plainly instead of surfacing git's raw error.
    """
    workdir = _git_workdir(sid, 'điểm hồi')
    try:
        head_commit = _run_git(['rev-parse', 'HEAD'], workdir)
    except LoiCoding:
        raise LoiCoding(
            localefmt.chu(
                'Repository chưa có commit nào nên chưa đặt được điểm hồi. '
                'Commit lần đầu rồi thử lại.',
                'The repository has no commits yet, so a restore point cannot be set. '
                'Make the first commit and try again.',
            )
        )
    tag_name = _next_restore_tag(sid, workdir)
    _run_git(['tag', tag_name, head_commit], workdir)
    session_key = str(sid)
    with _registry_lock:
        registry = _load()
        binding = dict(registry['phien'].get(session_key, {}))
        history = list(binding.get('diem_hoi') or [])
        history.append({'tag': tag_name, 'commit': head_commit, 'luc': _timestamp()})
        # The latest few are enough to step back without the file growing forever.
        binding['diem_hoi'] = history[-_MAX_RESTORE_POINTS:]
        binding.setdefault('muc_quyen', MUC_QUYEN_MAC_DINH)
        registry['phien'][session_key] = binding
        _persist(registry)
    return {'tag': tag_name, 'commit': head_commit, 'cwd': workdir}


def danh_sach_diem_hoi(sid: str) -> List[Dict[str, Any]]:
    return list(rang_buoc(sid).get('diem_hoi') or [])


def rollback(sid: str, tag: str) -> Dict[str, Any]:
    """`git reset --hard <tag>`, accepted only for a tag this very session created.

    Any other tag would let one misclick drag the whole tree back to another session's point, and
    `--hard` asks no questions.
    """
    tag = str(tag or '').strip()
    workdir = _git_workdir(sid, 'điểm hồi')
    own_tags = {point.get('tag') for point in danh_sach_diem_hoi(sid)}
    if tag not in own_tags:
        raise LoiCoding(
            localefmt.chu(
                'Điểm hồi đó không phải của phiên này.',
                'That restore point does not belong to this session.',
            )
        )
    _run_git(['reset', '--hard', tag], workdir)
    return {'ok': True, 'tag': tag, 'cwd': workdir}


# ---------------------------------------------------------------------------
# Prompt blocks added to a chat turn
# ---------------------------------------------------------------------------
KHOI_PLAN = (
    'Chế độ PLAN đang bật. Đọc mã nguồn, tìm hiểu, rồi TRẢ VỀ MỘT KẾ HOẠCH: sửa file nào, '
    'vì sao, rủi ro gì, thứ tự làm. KHÔNG sửa file, không chạy lệnh thay đổi trạng thái. '
    'Chờ người dùng duyệt rồi họ sẽ đổi sang Tự động.'
)

_AUTO_LEVEL_LINE = (
    'Mức Tự động: sửa file và chạy test trong thư mục này được. '
    'KHÔNG commit, không push, không deploy.'
)
_FULL_LEVEL_LINE = 'Mức Toàn quyền: được commit, push và deploy khi việc yêu cầu.'


def _level_line(level: Any) -> str:
    if level == 'suggest':
        return KHOI_PLAN
    if level == 'auto':
        return _AUTO_LEVEL_LINE
    return _FULL_LEVEL_LINE


def _extra_workdirs(bound: List[Dict[str, Any]], main_dir: str) -> List[str]:
    """Working paths of the other bound folders that still exist on disk."""
    return [
        entry['lam_viec']
        for entry in bound
        if entry['lam_viec'] != main_dir and Path(entry['lam_viec']).is_dir()
    ]


def khoi_prompt(sid: str) -> str:
    """Tell the engine where it stands and how far it may go; "" outside a bound Coding session.

    Setting `cwd` decides where commands run, but models still guess paths from memory. One
    explicit line naming the working folder is far cheaper than a turn spent editing the brain.
    """
    level = rang_buoc(sid).get('muc_quyen') or MUC_QUYEN_MAC_DINH
    cwd = cwd_cua_phien(sid)
    if not cwd:
        return ''
    out = ['', '# === PHIÊN CODING ===', f'Thư mục làm việc: {cwd}']
    # The engine can stand in only one place, so the other folders are listed by absolute path.
    # The chat runs without permission prompts, so shell engines read and write them normally.
    others = _extra_workdirs(thu_muc_cua_phien(sid), cwd)
    if others:
        out.append('Thư mục khác cũng thuộc việc này, dùng ĐƯỜNG DẪN TUYỆT ĐỐI để đọc và sửa:')
        out.extend(f'  - {path}' for path in others)
        out.append('Khi việc đụng tới nhiều thư mục, nói rõ mình đang sửa file ở thư mục nào.')
    if la_git(cwd):
        branch = nhanh_hien_tai(cwd)
        if branch:
            out.append(f'Nhánh git: {branch}')
        if others:
            out.append('Thao tác git (nhánh, worktree, điểm hồi) chỉ chạy ở thư mục làm việc.')
    out.append(_level_line(level))
    return '\n'.join(out) + '\n'


def _relative_to_brain(path: str, brain_root: str) -> str:
    if not brain_root:
        return ''
    try:
        return Path(path).resolve().relative_to(Path(brain_root).resolve()).as_posix()
    except (ValueError, OSError):
        return ''


def pinned_folder_prompt(sid: str, brain_root: str) -> str:
    """Prompt block for a NORMAL chat that has a pinned working folder.

    No permission level is mentioned: a normal chat runs at `full`, and a line about Plan or Auto
    would contradict what the hub really allows. The brain-relative path helps API brains, whose
    file tools are rooted at the brain. Returns "" without a folder or when it is gone from disk.
    The wording stays Vietnamese like `khoi_prompt` because it is prompt content.
    """
    cwd = cwd_cua_phien(sid)
    if not cwd:
        return ''
    out = ['', '# === THƯ MỤC LÀM VIỆC ===', f'Thư mục làm việc: {cwd}']
    inside_brain = _relative_to_brain(cwd, brain_root)
    if inside_brain and inside_brain != '.':
        out.append(
            f'Thư mục này nằm trong brain: {inside_brain} '
            '(công cụ file của brain dùng đường dẫn này).'
        )
    others = _extra_workdirs(thu_muc_cua_phien(sid), cwd)
    if others:
        out.append('Thư mục khác cũng thuộc việc này, dùng ĐƯỜNG DẪN TUYỆT ĐỐI:')
        out.extend(f'  - {path}' for path in others)
    if la_git(cwd):
        branch = nhanh_hien_tai(cwd)
        if branch:
            out.append(f'Nhánh git: {branch}')
    out.append('Đọc, sửa và tạo file trong thư mục này trừ khi người dùng nói khác.')
    return '\n'.join(out) + '\n'
