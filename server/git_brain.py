"""Git underneath a brain: the safety net for self-learning and the two-way GitHub backup.

Learning (learn.py, the curator, /reflect) can only be undone if the brain is a git checkout,
yet the default Docker volume that holds the brains has no git at all. So this module:

- refuses learning writes unless the brain is a checkout, and makes it one (a baseline commit)
  when the user switches learning on;
- stages exactly the paths the engine wrote, never the whole tree, so dirty state or a secret
  the redaction missed cannot slip into a learning commit;
- undoes the latest learning commit with `git revert`;
- offers BrainLock, a cross-process file lock every writer takes around snapshot, write and
  commit (an asyncio lock cannot keep an outside backup script out).

The second half mirrors the whole brains folder into a separate repo and syncs it both ways
with GitHub. Standard library only.
"""

from __future__ import annotations

import contextlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional


def _say(vi: str, en: str) -> str:
    """Wording of an error shown on the Learning or Backup page, in the interface language."""
    import localefmt

    return localefmt.chu(vi, en)


def _no_git_error() -> str:
    return _say('Máy chưa cài git', 'git is not installed on this machine')


# Subjects that count as learning: listed in Review and undoable. The baseline commit says
# "chore:" on purpose, so pressing undo before anything was learned reports "nothing to undo"
# instead of reverting the baseline. /reflect goes through the engine and commits as "learn:".
LEARN_COMMIT_PREFIXES = ('learn:', 'curator:')

# Upper bound for steps that walk the whole mirror (add, commit, fetch, push). A small tree is
# done in seconds; the first sync of a large brains folder (about 14,500 files, 175 MB on
# Windows) spent longer than 30 s hashing in `git add -A` alone and was killed every time, so
# nothing got backed up. Quick git calls keep the 30 s default.
BULK_GIT_TIMEOUT = 900


def _hidden_console_flag() -> int:
    if os.name != 'nt':
        return 0
    return subprocess.CREATE_NO_WINDOW


def has_git() -> bool:
    # Asking git_setup also notices a git installed after the server started (and puts it on PATH).
    import git_setup

    return git_setup.available()


def _git_env() -> dict:
    """Environment for a git child process with every message forced to English.

    Several branches below recognise a situation by git's own wording ("couldn't find remote
    ref" on an empty repo, "unrelated histories", "fetch first"). git translates those, so on a
    Vietnamese machine the empty-repo branch never matched and the first sync into a new GitHub
    repo failed. Homebrew git on macOS even reads the system language when the locale variables
    are empty, so LC_ALL=C is required; LANG and LANGUAGE are belt and braces for Linux gettext.
    Only the child gets this; the app keeps its own locale.
    """
    env = dict(os.environ)
    env.update(LC_ALL='C', LANG='C', LANGUAGE='C')
    return env


def _git(root: str, *args, timeout: int = 30) -> subprocess.CompletedProcess:
    """`git -C <root> ...` as text. A failing git does not raise: read returncode and output."""
    command = ['git', '-C', str(root), *args]
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=timeout,
        creationflags=_hidden_console_flag(),
        env=_git_env(),
    )


def _out(proc) -> str:
    return (proc.stdout or '').strip()


def is_git_checkout(root: str) -> bool:
    """True when <root> has a .git and git confirms it is inside a work tree."""
    try:
        if not (Path(root) / '.git').exists():
            return False
        probe = _git(root, 'rev-parse', '--is-inside-work-tree')
    except Exception:
        return False
    return probe.returncode == 0 and 'true' in (probe.stdout or '').lower()


# ------------------------------------------------------------------------------------------
# Only text goes into git, never media.
#
# git keeps every committed blob forever: deleting the file later only records that it is
# gone, the blob stays so old commits can still be checked out, and `git gc` cannot reclaim
# it. For text that is fine, git compresses and stores deltas, so many edits of a note cost
# little. Media is the opposite: an mp4 or jpg is already compressed, git finds nothing to
# share between two renders, and every re-export adds a whole new lump for good. A brain with
# a few hundred MB of media grows to gigabytes within months, a fresh clone downloads renders
# deleted long ago, and the only cure is rewriting history, which changes every commit hash
# and breaks every other machine's copy. With Naota syncing between machines that is a
# disaster, so media simply never enters git. It stays on disk and works as before; to back
# it up use something that stores the current state (Drive, an external disk).
# ------------------------------------------------------------------------------------------

# An allow list, not a block list: a media format invented tomorrow stays out without a patch.
_TEXT_EXT_GROUPS = {
    'notes': '.md .markdown .txt .rst .org',
    'pages': '.html .htm .css',
    'structured data': '.csv .tsv .json .jsonl .yaml .yml .toml .xml .ini .cfg .env-example',
    'Obsidian': '.canvas .base',
    'scripts and plugins': '.py .js .mjs .cjs .ts .sh .bat .ps1 .sql',
    # SVG is XML: git compresses and diffs it, and it weighs about as much as a page of text.
    'vector images': '.svg',
}
TEXT_EXTS = {ext for group in _TEXT_EXT_GROUPS.values() for ext in group.split()}

# Text files that have no extension but still belong in git.
TEXT_NAMES = {'.gitignore', '.gitattributes', 'LICENSE', 'README', 'CNAME', 'Makefile'}

# Optional image sync (backup.sync_images, off by default). Some people want screenshots and
# product photos to travel with their knowledge, so raster images under a per-file cap may go
# in once the user switches it on after reading the warning (they then stay in the history
# for good). Video, audio and other heavy files never do: those wreck a repo fastest.
IMAGE_EXTS = {'.jpg', '.jpeg', '.png', '.gif', '.webp'}
ANH_MAX_MB_DEFAULT = 10  # cap per image; GitHub hard-blocks 100 MB, real photos fit in 10


def anh_max_bytes() -> int:
    """Largest single image (bytes) the image sync carries. NAOTA_SYNC_ANH_MAX_MB overrides it."""
    megabytes = ANH_MAX_MB_DEFAULT
    try:
        override = int(os.getenv('NAOTA_SYNC_ANH_MAX_MB', '') or 0)
    except (TypeError, ValueError):
        override = 0
    if override > 0:
        megabytes = override
    return megabytes * 1024 * 1024


def _file_name(rel_or_name) -> str:
    return str(rel_or_name or '').replace('\\', '/').rsplit('/', 1)[-1]


def _extension(name: str) -> str:
    """Lower-cased suffix with its dot; '' when there is none or the name is a dot-file."""
    dot = name.rfind('.')
    return name[dot:].lower() if dot > 0 else ''


def la_anh(rel_or_name: str) -> bool:
    """Is this a raster image the optional image sync may carry?"""
    return _extension(_file_name(rel_or_name)) in IMAGE_EXTS


def la_file_chu(rel_or_name: str) -> bool:
    """May this file enter git? Shared by the .gitignore block and the mirror copy so the two
    can never disagree about the same file."""
    name = _file_name(rel_or_name)
    return name in TEXT_NAMES or _extension(name) in TEXT_EXTS


_GI_MO = '# >>> naota giữ khối này, đừng sửa bên trong'
_GI_DONG = '# <<< hết khối của naota - viết luật riêng của bạn ở DƯỚI dòng này'

# Order matters to git, the later rule wins: block everything, re-open text, then block again
# the folders that must stay out even when they hold text. Swap the last two steps and raw
# logs (which may hold secrets) get committed as .json.
_GITIGNORE_OPENING = """\
# Naota chỉ đưa CHỮ vào git, không đưa media. Lý do dài nằm ở server/git_brain.py;
# nói gọn: git nhớ mãi mãi, nên một file video commit vào là nằm đó vĩnh viễn, xoá về
# sau cũng không đòi lại được dung lượng. Media vẫn nằm nguyên trên đĩa, chỉ là không
# đi vào lịch sử git.

# 1. Chặn tất cả...
*
# 2. ...trừ thư mục (để git còn đi vào được) và các đuôi file là CHỮ:
!*/""".splitlines()

_GITIGNORE_CLOSING = """\

# 3. Và chặn lần nữa những thứ không được vào kể cả khi là chữ: khoá, log thô (có thể
#    chứa secret), nhật ký nền, hội thoại chưa chưng cất.
.naota-learn.lock
Naota/learn-staging/
Naota/learn-log/
Naota/loop-log/
Naota/skill-usage.json
memory/conversations/
Memory/conversations/
# Nhật ký thô từng lượt chạy agent (memory/agents/<slug>/runs/) cùng loại với
# loop-log: nguyên liệu chưa chưng cất, mỗi bước workflow đẻ thêm - không vào git.
# MEMORY.md của agent (tri thức đã chưng) thì VẪN vào.
memory/agents/*/runs/
Memory/agents/*/runs/
.naota-agy/
# Cấu hình MCP của hai engine CLI Google - chứa hub token của Naota, không phải tri thức.
.agents/mcp_config.json
.antigravity/
.antigravitycli/
.gemini/
# Cấu hình MCP của Grok Build - cũng chứa hub token (vá bảo mật 2026-11-05).
.grok/
# Learned knowledge that carries customer chat text (see
# server/learned_mirror.py): it stays in the brain folder but never goes to the backup.
Naota/learned/**/*.private.json
*.tmp
# Vùng cache media: ảnh sinh ra + file user gửi lên. Là NGUYÊN LIỆU đi qua, không phải
# tri thức, và media_gc.py tự dọn theo hạn. Bốn dòng attachments vì tên thư mục có thể
# là attachments / Attachments / 05 - attachments (git phân biệt hoa thường trên Linux,
# còn dấu * phủ mọi tiền tố số thứ tự).
attachments/
Attachments/
*attachments/
*Attachments/
inbox/""".splitlines()

_GITIGNORE_BODY = (
    _GITIGNORE_OPENING
    + ['!*' + ext for ext in sorted(TEXT_EXTS)]
    + ['!' + name for name in sorted(TEXT_NAMES)]
    + _GITIGNORE_CLOSING
)

_GITIGNORE = '\n'.join([_GI_MO, *_GITIGNORE_BODY, _GI_DONG]) + '\n'

# Every line an older template ever wrote. They are removed when an old brain is upgraded so
# they cannot sit outside the block and spoil the rule order above.
_LEGACY_GITIGNORE_LINES = set(
    """\
# Naota brain - KHÔNG commit: khoá, log thô (có thể chứa secret), nhật ký nền.
# Git chỉ version TRI THỨC ĐÃ CHƯNG CẤT (facts/wiki/skills/MEMORY.md) → undo sạch, an toàn.
.naota-learn.lock
Naota/learn-staging/
Naota/learn-log/
Naota/loop-log/
Naota/skill-usage.json
memory/conversations/
Memory/conversations/
*.tmp
# Vùng cache media: ảnh sinh ra + file user gửi lên. Là NGUYÊN LIỆU đi qua, không phải
# tri thức, và media_gc.py tự dọn theo hạn. Nếu commit thì mỗi tấm ảnh là một blob nằm
# vĩnh viễn trong lịch sử git - xoá file về sau cũng không lấy lại được dung lượng.
# Bốn dòng attachments vì tên thư mục có thể là attachments / Attachments / 05 - attachments
# (git phân biệt hoa thường trên Linux, còn dấu * phủ mọi tiền tố số thứ tự).
attachments/
Attachments/
*attachments/
*Attachments/
inbox/""".splitlines()
)


def _user_gitignore_lines(text: str) -> List[str]:
    """The user's own lines of a .gitignore: Naota's block and any old template line removed,
    blank edges trimmed so the file does not grow a blank line on every rewrite."""
    kept: List[str] = []
    inside_block = False
    for line in text.splitlines():
        marker = line.strip()
        if marker == _GI_MO:
            inside_block = True
        elif marker == _GI_DONG:
            inside_block = False
        elif not inside_block and marker not in _LEGACY_GITIGNORE_LINES:
            kept.append(line)
    while kept and not kept[0].strip():
        del kept[0]
    while kept and not kept[-1].strip():
        kept.pop()
    return kept


def _ensure_gitignore_lines(root) -> bool:
    """Rewrite Naota's block at the top of <root>/.gitignore, keeping every line the user added.

    The whole block is rewritten rather than missing lines appended: the allow list only works
    in the right order, and appending put the "block again" lines of an old brain before the
    "re-open text" line, so git re-opened `Naota/learn-log/*.json`, raw logs that can hold
    secrets. Naota's block comes first so the user's own rules can override it.
    Returns True when the file changed.
    """
    try:
        path = Path(root) / '.gitignore'
        current = path.read_text(encoding='utf-8') if path.exists() else ''
        user_lines = _user_gitignore_lines(current)
        wanted = _GITIGNORE
        if user_lines:
            wanted += '\n' + '\n'.join(user_lines) + '\n'
        if wanted == current:
            return False
        # newline='\n' keeps LF on Windows; CRLF on a file committed as LF would show the whole
        # file as changed on a machine with core.autocrlf=false.
        path.write_text(wanted, encoding='utf-8', newline='\n')
        return True
    except Exception as exc:
        print(f'[gitignore] {root}: {type(exc).__name__}: {exc}', file=sys.stderr)
        return False


# Same attachments-folder rule as media_gc.py and image_gen.py.
_ATTACHMENTS_DIR_RE = re.compile(r'^(\d+\s*[-_.]\s*)?attachments$', re.IGNORECASE)

# Engine config folders that carry the hub token; an old brain that committed one loses it
# from the index the same way as media.
_SECRET_CONFIG_DIRS = ('.grok',)


def _should_untrack(folder: str) -> bool:
    name = folder.strip()
    if name.lower() == 'inbox' or name in _SECRET_CONFIG_DIRS:
        return True
    return bool(_ATTACHMENTS_DIR_RE.match(name))


def untrack_media(root: str) -> int:
    """Drop attachments/, inbox/ and .grok/ from the git INDEX; the files stay on disk.

    .gitignore has no effect on files git already tracks, so a brain that once committed images
    kept committing new ones after the template was fixed. The next commit records them as
    deleted and another machine will no longer receive them; old blobs remain in history on
    purpose (no history rewrite). Safe to repeat. Returns how many folders were untracked.
    """
    untracked = 0
    try:
        for entry in sorted(os.listdir(root)):
            if not os.path.isdir(os.path.join(root, entry)) or not _should_untrack(entry):
                continue
            # Ask first: a folder with nothing tracked is skipped, so a clean brain counts 0.
            if not _out(_git(root, 'ls-files', '--', entry)):
                continue
            _git(root, 'rm', '-r', '--cached', '--ignore-unmatch', '-q', '--', entry)
            untracked += 1
    except Exception as exc:
        print(f'[untrack_media] {root}: {type(exc).__name__}: {exc}', file=sys.stderr)
    return untracked


def _set_identity(root: str, author: str) -> None:
    # A container may have no global git identity, so each repo gets its own.
    _git(root, 'config', 'user.email', 'naota@localhost')
    _git(root, 'config', 'user.name', author)


def _refresh_existing_repo(root: str) -> None:
    """Bring an existing brain repo up to the current .gitignore and commit that as 'chore:'.

    The file itself is rewritten outside the lock: git reads ignore rules from the work tree,
    so the protection holds at once even if the lock is busy. The commit needs the lock,
    because `git commit` takes the whole index and a learning run may have just staged its own
    files, which would then hide in a 'chore:' commit that Review never lists and undo skips.

    The commit also runs when .gitignore is merely dirty or inbox/ is still tracked; otherwise
    one busy lock would leave the fix uncommitted forever, since this only runs when learning
    is switched on or /reflect is pressed.

    The lock wait is 1 s, not 30: this is called straight from two async handlers and
    BrainLock waits with time.sleep, so a long wait would freeze every chat, poller and
    scheduler. A missed lock is healed by the next press anyway.
    """
    rewrote = _ensure_gitignore_lines(root)
    gitignore_dirty = bool(_out(_git(root, 'status', '--porcelain', '--', '.gitignore')))
    inbox_tracked = bool(_out(_git(root, 'ls-files', '--', 'inbox')))
    if not (rewrote or gitignore_dirty or inbox_tracked):
        return
    with BrainLock(root, timeout=1.0) as lock:
        if getattr(lock, 'acquired', False):
            # Untrack right before the commit, inside the lock, so the staged removal is
            # always committed by us and never swept into someone else's commit.
            untrack_media(root)
            commit_paths(root, ['.gitignore'], 'chore: cập nhật .gitignore brain')


def _init_brain_repo(root: str) -> dict:
    try:
        Path(root).mkdir(parents=True, exist_ok=True)
        init = _git(root, 'init')
        if init.returncode != 0:
            reason = init.stderr or _say('git init lỗi', 'git init failed')
            return {'ok': False, 'created': False, 'error': reason[:200]}
        _set_identity(root, 'Naota Learn')
        _ensure_gitignore_lines(root)  # merges: the brain may already have its own .gitignore
        _git(root, 'add', '.gitignore')
        # The baseline is the only commit allowed to stage everything: nothing learned yet.
        _git(root, 'add', '-A')
        baseline = _git(root, 'commit', '-m', 'chore: baseline brain snapshot (bật tự học)')
        return {'ok': True, 'created': True, 'commit': (baseline.stdout or '')[:120]}
    except Exception as exc:
        return {'ok': False, 'created': False, 'error': f'{type(exc).__name__}: {exc}'}


def ensure_git_repo(root: str) -> dict:
    """Make the brain a git repo if it is not one yet (called when learning is switched on).
    Safe to repeat. Returns {ok, created, error}. Never pushes: backup is the user's choice."""
    root = str(root)
    if not has_git():
        return {'ok': False, 'created': False, 'error': _no_git_error()}
    if not is_git_checkout(root):
        return _init_brain_repo(root)
    _refresh_existing_repo(root)
    return {'ok': True, 'created': False}


def working_tree_dirty(root: str) -> bool:
    try:
        return bool(_out(_git(root, 'status', '--porcelain')))
    except Exception:
        return False


def _porcelain_path(line: str) -> str:
    """Path from one `status --porcelain` line ('XY path' or 'XY old -> new', new name wins)."""
    path = line[3:].strip() if len(line) > 3 else ''
    if ' -> ' in path:
        path = path.split(' -> ', 1)[1]
    return path


def changed_paths(root: str) -> List[str]:
    """Paths with uncommitted changes, for the learning diff-scope guard."""
    try:
        status = _git(root, 'status', '--porcelain')
        found = []
        for line in (status.stdout or '').splitlines():
            path = _porcelain_path(line)
            if path:
                found.append(path.strip('"'))
        return found
    except Exception:
        return []


def paths_within(paths: List[str], allowed_prefixes: List[str]) -> List[str]:
    """Paths that fall OUTSIDE every allowed prefix (empty list = all fine), compared as posix."""
    prefixes = [prefix.replace('\\', '/').rstrip('/') + '/' for prefix in allowed_prefixes]

    def allowed(path: str) -> bool:
        posix = path.replace('\\', '/')
        return any(posix.startswith(pre) or (posix + '/').startswith(pre) for pre in prefixes)

    return [path for path in paths if not allowed(path)]


def commit_paths(root: str, paths: List[str], msg: str) -> Optional[str]:
    """Stage exactly <paths> (never `add -A`) and commit. Short hash on success, else None."""
    if not paths:
        return None
    try:
        if _git(root, 'add', '--', *paths).returncode != 0:
            return None
        if _git(root, 'commit', '-m', msg).returncode != 0:
            return None
        short_hash = _out(_git(root, 'rev-parse', '--short', 'HEAD'))
    except Exception:
        return None
    return short_hash or 'committed'


def hard_reset_paths(root: str, paths: List[str]) -> List[str]:
    """Put paths that exist in HEAD back to their HEAD version (a learning run wrote outside
    its scope). Returns the paths restored.

    A file that git has never seen is left alone: it is not necessarily the engine's. The old
    `git clean -fd` wiped a wiki page chat had just written (chat does not commit) because a
    learning run had added one entry to it, and one untracked path also made a single
    `git checkout HEAD -- a b c` fail for every path. So each path is restored on its own.
    """
    restored: List[str] = []
    for path in paths or []:
        with contextlib.suppress(Exception):
            known = _git(root, 'cat-file', '-e', f'HEAD:{path}').returncode == 0
            if known and _git(root, 'checkout', 'HEAD', '--', path).returncode == 0:
                restored.append(path)
    return restored


def _learn_commit_from_block(block: str) -> Optional[dict]:
    lines = [line for line in block.splitlines() if line.strip()]
    if not lines:
        return None
    header = lines[0].split('\x1f')
    if len(header) < 3:
        return None
    short_hash, committed_at, subject = header[0], header[1], header[2]
    if not subject.startswith(LEARN_COMMIT_PREFIXES):
        return None
    return {
        'hash': short_hash,
        'ts': float(committed_at or 0),
        'subject': subject,
        'files': lines[1:],
    }


def list_learn_commits(root: str, n: int = 20) -> List[dict]:
    """Latest learning commits with the files each touched, for the Review page."""
    if not is_git_checkout(root):
        return []
    try:
        log = _git(root, 'log', '-n', str(n * 3), '--pretty=format:%h\x1f%ct\x1f%s', '--name-only')
        commits: List[dict] = []
        for block in (log.stdout or '').split('\n\n'):
            entry = _learn_commit_from_block(block)
            if entry is None:
                continue
            commits.append(entry)
            if len(commits) >= n:
                break
        return commits
    except Exception:
        return []


def revert_last_learn(root: str) -> dict:
    """One-click undo: `git revert` the newest learning commit. Returns {ok, reverted, subject, error}."""
    if not is_git_checkout(root):
        return {
            'ok': False,
            'error': _say(
                'Brain chưa phải git repository', 'The brain is not a git repository yet'
            ),
        }
    try:
        latest = list_learn_commits(root, 1)
        if not latest:
            return {
                'ok': False,
                'error': _say(
                    'Không có commit học nào để undo', 'There is no learning commit to undo'
                ),
            }
        target = latest[0]
        # Refuse only when a file of that very commit has unsaved hand edits; other dirty
        # files (conversations, logs, unrelated notes) do not block the undo.
        learned_files = set(target.get('files') or [])
        clashing = [path for path in changed_paths(root) if path in learned_files]
        if clashing:
            return {
                'ok': False,
                'error': _say(
                    f'Các file học đang bị sửa dở, hãy tự xử lý trước: {clashing[:3]}',
                    f'The learned files have unsaved edits, sort them out first: {clashing[:3]}',
                ),
            }
        revert = _git(root, 'revert', '--no-edit', target['hash'])
        if revert.returncode != 0:
            _git(root, 'revert', '--abort')  # leave no half-done revert behind
            return {
                'ok': False,
                'error': (revert.stderr or _say('revert lỗi', 'revert failed'))[:200],
            }
        return {'ok': True, 'reverted': target['hash'], 'subject': target['subject']}
    except Exception as exc:
        return {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}


# ------------------------------------------------------------------------------------------
# GitHub backup: the brains folder synced to a private repo, for a lost machine or VPS.
# ------------------------------------------------------------------------------------------
def _redact(text: str, *secrets: str) -> str:
    """Mask tokens before text reaches the UI or a log (git stderr can echo a URL with one)."""
    masked = text or ''
    for secret in secrets:
        if secret and len(secret) >= 6:
            masked = masked.replace(secret, '***')
    return masked


def _auth_url(repo_url: str, token: str) -> str:
    """HTTPS URL carrying the token for one command, so it never lands in .git/config.
    ssh://, git@ and file:// URLs come back untouched: they use keys or the local disk."""
    url = (repo_url or '').strip()
    if url.startswith(('ssh://', 'git@', 'file://')):
        return url
    if url.startswith('http://'):
        url = url[len('http://') :]
    elif url.startswith('https://'):
        url = url[len('https://') :]
    if '@' in url.split('/', 1)[0]:  # drop credentials the user pasted into the URL
        url = url.split('@', 1)[1]
    return f'https://x-access-token:{token}@{url}'


def remote_reachable(repo_url: str, token: str, timeout: int = 30) -> dict:
    """Check that token and repo work (`git ls-remote`). Returns {ok, error}, token masked."""
    if not has_git():
        return {'ok': False, 'error': _no_git_error()}
    if not repo_url or not token:
        return {
            'ok': False,
            'error': _say('Thiếu repository URL hoặc token', 'Missing repository URL or token'),
        }
    try:
        probe = subprocess.run(
            ['git', 'ls-remote', _auth_url(repo_url, token), 'HEAD'],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=timeout,
            creationflags=_hidden_console_flag(),
        )
    except Exception as exc:
        return {'ok': False, 'error': _redact(f'{type(exc).__name__}: {exc}', token)}
    if probe.returncode == 0:
        return {'ok': True}
    reason = (probe.stderr or _say('không kết nối được', 'could not connect')).strip()[:250]
    return {'ok': False, 'error': _redact(reason, token)}


# Folders never walked into (a nested .git would turn the mirror into a nested repo).
_NEVER_WALK = {'.git'}

# Posix fragments (matched against '/<rel>/') that never go to the backup: raw conversations,
# logs, lock-like sidecars, and engine config that holds the hub token.
_BACKUP_SKIP_SUBSTR = (
    '/memory/conversations/',
    '/Memory/conversations/',
    '/Naota/loop-log/',
    '/Naota/learn-log/',
    '/Naota/learn-staging/',
    '/Naota/skill-usage.json/',
    # Context file Naota writes for Antigravity CLI when a prompt is longer than a command line
    # allows: a .md copy of the system prompt, MEMORY.md and the whole chat. It is normally
    # deleted at the end of the turn, but a sync that lands while `agy` runs would push it,
    # and the .gitignore block re-opens every .md.
    '/.naota-agy/',
    # MCP config written for the two Google CLI engines carries `Authorization: Bearer <hub
    # token>` as .json, which the .gitignore re-opens. Only that file: `.agents/` also holds
    # the brain's skills, which must be backed up.
    '/.agents/mcp_config.json/',
    '/.antigravity/',
    '/.antigravitycli/',
    '/.gemini/',
    # Grok Build reads `<brain>/.grok/config.toml` with the same token; missed until the
    # security audit of 2026-11-05, when anyone holding the remote could call the hub at full.
    '/.grok/',
)

# Scratch and regenerable build output (temporary folders were most of a 14,500 file backup),
# matched as a whole folder name anywhere in the path. Out of scope both ways like
# `_raw_kept_out`. Build output is never knowledge, so the walk does not even enter it.
BUILD_DIR_NAMES = frozenset(
    {'__pycache__', 'node_modules', '.pytest_cache', '.mypy_cache', '.ruff_cache', '.venv', 'venv'}
)
# People also name their own folders like this ("Work/Temp/meeting.md"), so a note (.md) under
# one is still backed up; only the rest (engine scratch, downloads, images) is left out.
SCRATCH_DIR_NAMES = frozenset({'tmp', 'temp', '.tmp', '.temp', '.cache'})


def _in_scratch_dir(rel: str) -> bool:
    *folders, leaf = rel.replace('\\', '/').split('/')
    lowered = [folder.lower() for folder in folders]
    if any(folder in BUILD_DIR_NAMES for folder in lowered):
        return True
    if leaf.lower().endswith('.md'):
        return False
    return any(folder in SCRATCH_DIR_NAMES for folder in lowered)


def _derived_skill_copy(rel: str, brains_root) -> bool:
    """True for a file in `<brain>/.claude/skills/<slug>/` when `<brain>/skills/<slug>/SKILL.md`
    exists.

    system_sync.mirror_skills rebuilds that folder from skills/ on every chat turn, so backing
    it up stored each skill twice. A `.claude/skills/<slug>` without a canonical twin is a
    legacy skill living only there and is still backed up. Out of scope both ways: a copy
    already in the repo is neither pruned nor applied back, so a machine on an older version
    keeps its own copy (rebuilt only when its skills/ changes).
    """
    parts = rel.replace('\\', '/').split('/')
    for pos in range(len(parts) - 3):
        if parts[pos] != '.claude' or parts[pos + 1] != 'skills':
            continue
        slug = parts[pos + 2]
        if not slug or slug.startswith('.'):
            return False
        canonical = Path(brains_root).joinpath(*parts[:pos]) / 'skills' / slug / 'SKILL.md'
        return canonical.is_file()
    return False


def _raw_kept_out(rel: str) -> bool:
    """Raw text that never goes to the backup: agent run logs (`memory/agents/<slug>/runs/`),
    text under an attachments folder (what Naota extracts from a Team attachment, uploaded
    .txt or .csv), and scratch folders. The brain .gitignore already ignores these, but it is
    only written once learning is on, so a brain without it pushed all of them.

    Images under attachments are not decided here; the sync_images switch governs them.

    Out of scope both ways, like images on a machine with sync_images off: not copied, never
    pruned, never applied back. Copies an older version already pushed stay, or a machine still
    on that version would delete its own files on the next merge.
    """
    if _in_scratch_dir(rel):
        return True
    *folders, leaf = rel.replace('\\', '/').split('/')
    for pos in range(len(folders) - 3):
        in_memory = folders[pos] in ('memory', 'Memory') and folders[pos + 1] == 'agents'
        if in_memory and folders[pos + 3] == 'runs':
            return True
    return la_file_chu(leaf) and any(folder.lower().endswith('attachments') for folder in folders)


# Learned-knowledge files that carry customer chat text (server/learned_mirror.py) stay in the
# brain folder only; what was learned without chat text is backed up. A suffix rule does not fit
# `_BACKUP_SKIP_SUBSTR`, so `_backup_skip` checks it separately on every path.
_LEARNED_DIR = '/Naota/learned/'
_LEARNED_PRIVATE_SUFFIX = '.private.json'


def _learned_private(rel: str) -> bool:
    posix = '/' + rel.replace('\\', '/')
    return posix.endswith(_LEARNED_PRIVATE_SUFFIX) and _LEARNED_DIR in posix


def _backup_skip(rel: str, sync_images: bool = False) -> bool:
    """Does <rel> stay out of the mirror? Used for push, apply back and self-heal alike.

    This is a separate gate from .gitignore: .gitignore decides what git commits, this decides
    whether the file is copied into the mirror at all. Without it every sync would copy
    hundreds of MB of media for git to then ignore.
    """
    posix = rel.replace('\\', '/')
    wrapped = '/' + posix + '/'
    if any(fragment in wrapped for fragment in _BACKUP_SKIP_SUBSTR) or _learned_private(rel):
        return True
    name = posix.rsplit('/', 1)[-1]
    if name == '.naota-learn.lock' or name.endswith('.tmp') or _raw_kept_out(rel):
        return True
    if la_file_chu(name):
        return False
    # With sync_images on, images pass too (the size cap is checked while copying, since the
    # receiving side has no size to check). inbox/ is one chat's transit area, not knowledge,
    # so its images stay out; they used to be excluded only by their extension.
    image_passes = sync_images and la_anh(name) and '/inbox/' not in wrapped.lower()
    return not image_passes


def _count_skipped_media(report: dict, path: Path) -> None:
    report['media_bo_qua'] += 1
    with contextlib.suppress(OSError):
        report['media_bytes'] += path.stat().st_size


def _mirror_copy_is_current(source: Path, target: Path) -> bool:
    if not target.exists():
        return False
    have, want = target.stat(), source.stat()
    return have.st_size == want.st_size and int(have.st_mtime) >= int(want.st_mtime)


def _copy_into_mirror(src: Path, mirror: Path, sync_images: bool, report: dict) -> set:
    """Copy new or changed backup files from src into the mirror; return the posix paths kept."""
    kept = set()
    image_cap = anh_max_bytes()
    for folder, subdirs, files in os.walk(src):
        # node_modules alone can be tens of thousands of files: never walk into build output.
        subdirs[:] = [
            d for d in subdirs if d not in _NEVER_WALK and d.lower() not in BUILD_DIR_NAMES
        ]
        for file_name in files:
            source = Path(folder) / file_name
            rel = str(source.relative_to(src))
            if _derived_skill_copy(rel, src):
                continue
            if _backup_skip(rel, sync_images):
                if not la_file_chu(file_name):
                    _count_skipped_media(report, source)
                continue
            is_image = sync_images and la_anh(file_name) and not la_file_chu(file_name)
            if is_image:
                # The per-image cap can only be checked on the pushing side, where sizes are
                # known. An image over it is treated like other media: skipped and counted.
                try:
                    too_big = source.stat().st_size > image_cap
                except OSError:
                    continue
                if too_big:
                    _count_skipped_media(report, source)
                    continue
            posix_rel = rel.replace('\\', '/')
            kept.add(posix_rel)
            if is_image:
                report['image_rels'].append(posix_rel)
            target = mirror / rel
            try:
                if _mirror_copy_is_current(source, target):
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
            except Exception as exc:
                print(f'[backup sync copy] {rel}: {exc}', file=sys.stderr)
    return kept


def _prune_mirror(src: Path, mirror: Path, kept: set, sync_images: bool) -> None:
    """Delete mirror files (outside the mirror's own .git) that src no longer provides.

    Images follow a stricter rule because sync_images is a per-machine setting and machines
    sharing a repo can disagree. A machine with it off treats images as out of scope and never
    deletes them, or it would wipe what a machine with it on just pushed. A machine with it on
    deletes an image only when the file is really gone from disk; one that is merely missing
    from `kept` (over the cap, copy error) stays, so changing the cap is no mass delete.
    """
    for folder, _subdirs, files in os.walk(mirror):
        if '.git' in Path(folder).parts:
            continue
        for file_name in files:
            stale = Path(folder) / file_name
            rel = str(stale.relative_to(mirror)).replace('\\', '/')
            if rel in kept or _raw_kept_out(rel) or _derived_skill_copy(rel, src):
                continue
            if la_anh(file_name) and not la_file_chu(file_name):
                if not sync_images or (src / rel).exists():
                    continue
            with contextlib.suppress(Exception):
                stale.unlink()


def _sync_mirror(src: str, mirror: str, sync_images: bool = False) -> dict:
    """Make the mirror match src: copy what is new or changed (no nested .git, nothing private
    or temporary), delete what src dropped. With no nested repo, `git add -A` there is clean.

    Reports how many media files were skipped and their size so the caller can say so; skipping
    silently would one day let someone believe their photos were backed up. With sync_images
    on, `image_rels` lists the images copied so the commit step can force-add them.
    """
    src_path, mirror_path = Path(src), Path(mirror)
    report = {'media_bo_qua': 0, 'media_bytes': 0, 'image_rels': []}
    kept = _copy_into_mirror(src_path, mirror_path, sync_images, report)
    _prune_mirror(src_path, mirror_path, kept, sync_images)
    return report


# ------------------------------------------------------------------------------------------
# Two-way sync with GitHub (machine A <-> repo <-> machine B or a VPS).
#
# This replaced a one-way force push, where two machines backing up silently overwrote each
# other. One round of sync_brains():
#   1. snapshot brains into the mirror (its own repo, minus nested .git and private files) and
#      commit;
#   2. fetch, then fast-forward when possible or merge when the histories split. A file changed
#      on both sides: the newer commit wins and the other copy is kept beside it as
#      <name>.conflict-<local|remote>-<time>. Edited on one side and deleted on the other: the
#      edit wins, nothing is lost;
#   3. apply the merge result back to the brains folder, only the files the merge changed,
#      skipping files modified locally while the sync ran;
#   4. plain push (no force). If another machine pushed in between, fetch, merge and apply once
#      more.
# Invariant: never push before the result is applied locally. If applying fails the mirror is
# rolled back to before the merge, so it never holds remote data this machine lacks, and the
# next snapshot cannot mistake that data for something deleted here.
# ------------------------------------------------------------------------------------------
_SYNC_GUARD = threading.Lock()  # one sync per process: the button and the scheduler never overlap


def _machine_label() -> str:
    """Short host name for commit messages and conflict file names (which copy came from where)."""
    try:
        raw = (platform.node() or '').strip().lower()
        cleaned = ''.join(ch if ch.isalnum() or ch == '-' else '-' for ch in raw)
        return cleaned.strip('-')[:24] or 'may'
    except Exception:
        return 'may'


def _git_raw(root: str, *args, timeout: int = 30) -> subprocess.CompletedProcess:
    """git with stdout as BYTES, for `git show` of file content (safe for binaries and images)."""
    command = ['git', '-C', str(root), *args]
    return subprocess.run(
        command, capture_output=True, timeout=timeout, creationflags=_hidden_console_flag()
    )


def _git_paths_z(root: str, *args, timeout: int = 60) -> List[str]:
    """Paths from a `-z` git listing with quotepath off, so Vietnamese names come back verbatim."""
    listing = _git_raw(root, '-c', 'core.quotepath=false', *args, timeout=timeout)
    if listing.returncode != 0:
        return []
    raw = listing.stdout or b''
    return [chunk.decode('utf-8', 'replace') for chunk in raw.split(b'\0') if chunk]


def _commit_time(root: str, ref: str, path: str) -> int:
    try:
        stamp = _git(root, 'log', '-1', '--format=%ct', ref, '--', path)
        return int((stamp.stdout or '0').strip() or 0)
    except Exception:
        return 0


def _settle_conflict(root: str, path: str, ours, theirs, stamp: str) -> Optional[dict]:
    """Resolve one conflicted path in place and stage it. Returns the report entry, if any."""
    local = ours.stdout if ours.returncode == 0 else None
    remote = theirs.stdout if theirs.returncode == 0 else None
    target = Path(root) / path
    if local is None and remote is None:
        _git(root, 'rm', '-f', '--', path)
        return None
    if local is None or remote is None:
        # Deleted on one side, edited on the other: keep the edit, a sync must not lose data.
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(remote if local is None else local)
        _git(root, 'add', '--', path)
        return {
            'path': path,
            'winner': 'remote' if local is None else 'local',
            'note': _say('một bên xoá - giữ bản sửa', 'deleted on one side - kept the edited copy'),
        }
    remote_newer = _commit_time(root, 'MERGE_HEAD', path) > _commit_time(root, 'HEAD', path)
    winner, loser = (remote, local) if remote_newer else (local, remote)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(winner)
    if loser == winner:
        _git(root, 'add', '--', path)
        return None
    stem, ext = os.path.splitext(path)
    losing_side = 'local' if remote_newer else 'remote'
    saved = f'{stem}.conflict-{losing_side}-{stamp}{ext or ".md"}'
    (Path(root) / saved).write_bytes(loser)
    _git(root, 'add', '--', path, saved)
    return {'path': path, 'winner': 'remote' if remote_newer else 'local', 'saved': saved}


def _merge_with_policy(root: str) -> dict:
    """Merge FETCH_HEAD into the mirror HEAD. On conflict the newer commit wins and the losing
    copy is saved as a .conflict-* file next to it; an edit beats a delete.
    Returns {merged, conflicts: [{path, winner, saved?}]} or {error}."""
    merge = _git(root, 'merge', '--no-edit', 'FETCH_HEAD', timeout=BULK_GIT_TIMEOUT)
    said = (merge.stderr or '') + (merge.stdout or '')
    if merge.returncode != 0 and 'unrelated histories' in said:
        # Two machines created their mirrors separately; the first cross merge is legitimate.
        merge = _git(
            root,
            'merge',
            '--no-edit',
            '--allow-unrelated-histories',
            'FETCH_HEAD',
            timeout=BULK_GIT_TIMEOUT,
        )
    if merge.returncode == 0:
        return {'merged': True, 'conflicts': []}
    if _git(root, 'rev-parse', '-q', '--verify', 'MERGE_HEAD').returncode != 0:
        # Failed for some reason other than conflicts: clean up and report.
        _git(root, 'merge', '--abort')
        detail = (merge.stderr or merge.stdout or '?').strip()[:250]
        return {'error': _say('merge lỗi: ', 'merge failed: ') + detail}
    stamp = time.strftime('%Y%m%d-%H%M%S')
    conflicts = []
    for path in _git_paths_z(root, 'diff', '--name-only', '--diff-filter=U', '-z'):
        ours = _git_raw(root, 'show', f':2:{path}')  # stage 2: this machine
        theirs = _git_raw(root, 'show', f':3:{path}')  # stage 3: the remote
        try:
            entry = _settle_conflict(root, path, ours, theirs, stamp)
        except Exception as exc:
            _git(root, 'merge', '--abort')
            failure = f'{type(exc).__name__}: {exc}'
            return {
                'error': _say(
                    f'xử lý conflict {path}: {failure}', f'resolving conflict {path}: {failure}'
                )
            }
        if entry:
            conflicts.append(entry)
    finish = _git(root, 'commit', '--no-edit')
    if finish.returncode != 0:
        _git(root, 'merge', '--abort')
        detail = (finish.stderr or '?').strip()[:200]
        return {'error': _say('commit merge lỗi: ', 'merge commit failed: ') + detail}
    return {'merged': True, 'conflicts': conflicts}


def _integrate_remote(root: str, pre_head: Optional[str]) -> dict:
    """Bring FETCH_HEAD into the mirror. No local commit yet: take the remote as is (a restore).
    Remote already contained: nothing to do. Local contained in remote: fast-forward.
    Diverged: merge with the policy above."""
    if pre_head is None:
        taken = _git(root, 'reset', '--hard', 'FETCH_HEAD', timeout=BULK_GIT_TIMEOUT)
        if taken.returncode != 0:
            # Some git versions refuse on a branch that does not exist yet (empty repo).
            taken = _git(
                root, 'checkout', '-f', '-B', 'naota-sync', 'FETCH_HEAD', timeout=BULK_GIT_TIMEOUT
            )
            if taken.returncode != 0:
                detail = (taken.stderr or '?').strip()[:200]
                return {
                    'error': _say('nhận bản remote lỗi: ', 'taking the remote copy failed: ')
                    + detail
                }
        return {'merged': True, 'conflicts': []}
    local_head = _out(_git(root, 'rev-parse', 'HEAD'))
    fetched = _out(_git(root, 'rev-parse', 'FETCH_HEAD'))
    if local_head == fetched:
        return {'merged': False, 'conflicts': []}
    if _git(root, 'merge-base', '--is-ancestor', 'FETCH_HEAD', 'HEAD').returncode == 0:
        return {'merged': False, 'conflicts': []}
    if _git(root, 'merge-base', '--is-ancestor', 'HEAD', 'FETCH_HEAD').returncode != 0:
        return _merge_with_policy(root)
    forward = _git(root, 'merge', '--ff-only', 'FETCH_HEAD', timeout=BULK_GIT_TIMEOUT)
    if forward.returncode != 0:
        detail = (forward.stderr or '?').strip()[:200]
        return {'error': _say('fast-forward lỗi: ', 'fast-forward failed: ') + detail}
    return {'merged': True, 'conflicts': []}


def _has_head(root: str) -> bool:
    return _git(root, 'rev-parse', '-q', '--verify', 'HEAD').returncode == 0


def _changed_by_integration(root: str, pre_head: Optional[str]) -> set:
    """Paths the integration step changed in the mirror (pre_head..HEAD): exactly what has to be
    applied back to the brains folder, no guessing from mtimes."""
    if not _has_head(root):
        return set()
    if pre_head is None:
        return set(_git_paths_z(root, 'ls-tree', '-r', '--name-only', '-z', 'HEAD'))
    return set(_git_paths_z(root, 'diff', '--name-only', '-z', pre_head, 'HEAD'))


def _lock_brains_for(brains: Path, rels: List[str]) -> list:
    """Take the BrainLock of every top-level brain the paths touch, so applying does not trample
    a learning run. A lock still busy after 30 s is skipped (learning holds it for seconds, so
    that long means a dead process) and the apply goes ahead."""
    held = []
    for top in sorted({rel.split('/', 1)[0] for rel in rels if '/' in rel}):
        brain = brains / top
        if not brain.is_dir():
            continue
        lock = BrainLock(str(brain), timeout=30)
        if lock.acquire():
            held.append(lock)
        else:
            print(
                f'[sync apply] lock on {top} still busy after 30s, applying anyway', file=sys.stderr
            )
    return held


def _apply_one(source: Path, target: Path, sync_start: float) -> str:
    """Copy or delete one path; returns 'applied', 'deleted' or '' when left alone. A local file
    modified during the sync (mtime >= sync_start) wins this round; the next round merges it."""
    if source.is_file():
        if target.exists() and target.stat().st_mtime >= sync_start:
            return ''
        target.parent.mkdir(parents=True, exist_ok=True)
        # The .tmp suffix is in _backup_skip, so a crash mid-copy leaves nothing for the backup.
        staging = target.parent / (target.name + '.naota-sync.tmp')
        shutil.copy2(source, staging)
        os.replace(staging, target)
        return 'applied'
    if not target.is_file() or target.stat().st_mtime >= sync_start:
        return ''
    target.unlink()
    return 'deleted'


def _apply_back(
    mirror: str, brains_dir: str, changed: set, sync_start: float, sync_images: bool = False
) -> dict:
    """Apply the integrated paths from the mirror to brains_dir, atomically per file.

    A machine with sync_images off does not receive images either (_backup_skip filters them):
    for it they are out of scope both ways. The size cap is not checked here: whatever another
    machine managed to push is accepted, the cap only saves space on the pushing side. The
    regenerated .claude skill copy is also out of scope, this machine rebuilds its own.
    """
    mirror_path, brains = Path(mirror), Path(brains_dir)
    report = {'applied': 0, 'deleted': 0, 'failed': [], 'applied_sample': [], 'deleted_sample': []}
    pending = [
        rel
        for rel in sorted(changed)
        if rel and not _backup_skip(rel, sync_images) and not _derived_skill_copy(rel, brains)
    ]
    if not pending:
        return report
    held = _lock_brains_for(brains, pending)
    try:
        for rel in pending:
            try:
                outcome = _apply_one(mirror_path / rel, brains / rel, sync_start)
            except Exception as exc:
                report['failed'].append(rel)
                print(f'[sync apply] {rel}: {type(exc).__name__}: {exc}', file=sys.stderr)
                continue
            if not outcome:
                continue
            report[outcome] += 1
            sample = report[outcome + '_sample']
            if len(sample) < 20:
                sample.append(rel)
    finally:
        for lock in held:
            lock.release()
    return report


def _rollback_mirror(root: str, pre_head: Optional[str]) -> None:
    """Put the mirror back where it was before the remote came in (applying failed): nothing is
    pushed, the remote keeps its data, and the next round starts over."""
    with contextlib.suppress(Exception):
        if pre_head:
            _git(root, 'reset', '--hard', pre_head)
            return
        branch = _out(_git(root, 'symbolic-ref', '--short', 'HEAD'))
        if branch:
            _git(root, 'update-ref', '-d', f'refs/heads/{branch}')


def _brains_has_content(brains_dir: str) -> bool:
    """Is there anything worth backing up? An empty folder (new machine, new volume) means
    restore mode: no snapshot, or the snapshot would record "everything deleted" and push it
    over the backup."""
    for folder, subdirs, files in os.walk(brains_dir):
        subdirs[:] = [d for d in subdirs if d not in _NEVER_WALK]
        for file_name in files:
            if not _backup_skip(str((Path(folder) / file_name).relative_to(brains_dir))):
                return True
    return False


def _restore_missing_brains(brains_dir: str, mirror_dir: str, protected_names) -> None:
    """Deleting does not win by default. A brain that is a direct child of the mirror (known
    from an earlier sync) but missing from brains_dir, with no valid tombstone, came back from
    the mirror right away: a stray manual delete, a crash or a broken volume.

    This must run before the snapshot in _sync_brains_locked, which treats everything missing
    as an intended delete, commits it and pushes it, after which nothing can bring the brain
    back. Only a real tombstone (handled by _apply_tombstones later in the same round) makes a
    brain go for good, and protected default brains always come back regardless.
    """
    if not is_git_checkout(mirror_dir):
        return
    protected = set(protected_names or ())
    tombstoned = {stone.get('name') for stone in _read_tombstones(brains_dir)}
    for child in Path(mirror_dir).iterdir():
        name = child.name
        if not child.is_dir() or name in ('.git', TOMBSTONE_DIR):
            continue
        if name in tombstoned and name not in protected:
            continue  # a valid tombstone: _apply_tombstones deletes it, do not revive it
        local_copy = Path(brains_dir) / name
        if local_copy.exists():
            continue
        try:
            shutil.copytree(str(child), str(local_copy))
        except Exception as exc:
            print(f'[sync restore] {name}: {type(exc).__name__}: {exc}', file=sys.stderr)


def _withdraw_tombstone(brains_dir: str, mirror_dir: str, stone: dict) -> None:
    _git(mirror_dir, 'rm', '-f', '--', f'{TOMBSTONE_DIR}/{stone["_file"]}')
    with contextlib.suppress(Exception):
        (Path(brains_dir) / TOMBSTONE_DIR / stone['_file']).unlink()


def _apply_tombstones(brains_dir: str, mirror_dir: str, trash_dir: str, protected_names) -> dict:
    """Carry out deliberate brain deletions (tombstones), overriding "deleting does not win".

    Tombstones are read from the mirror after integration, i.e. the union of all machines.
    A brain still present with a file newer than deleted_at was rebuilt on purpose: it is kept
    and the tombstone withdrawn everywhere. Otherwise the local folder goes to the trash and
    the mirror folder is `git rm`-ed so the delete is pushed. Protected default brains and
    anything that is not a direct child of brains_dir are never touched.
    Returns {deleted, superseded, failed}.
    """
    report = {'deleted': [], 'superseded': [], 'failed': []}
    protected = set(protected_names or ())
    stones = _read_tombstones(mirror_dir)
    if not stones:
        return report
    brains_root = Path(brains_dir).resolve()
    mirror_touched = False
    for stone in stones:
        name = stone.get('name') or ''
        deleted_at = int(stone.get('deleted_at', 0))
        if not name or name in protected:
            continue
        local_brain = Path(brains_dir) / name
        mirrored_brain = Path(mirror_dir) / name
        try:
            if local_brain.resolve().parent != brains_root:
                continue
        except Exception:
            continue
        if local_brain.is_dir() and _dir_newer_than(str(local_brain), deleted_at):
            _withdraw_tombstone(brains_dir, mirror_dir, stone)
            mirror_touched = True
            report['superseded'].append(name)
            continue
        removed = True
        if local_brain.is_dir():
            try:
                move_to_trash(str(local_brain), trash_dir, name)
            except Exception as exc:
                removed = False
                print(
                    f'[tombstone] move trash {name}: {type(exc).__name__}: {exc}', file=sys.stderr
                )
        if removed and mirrored_brain.exists():
            # --ignore-unmatch: on the machine that deleted the brain itself, the backup commit
            # at the start of this round already pruned it from git, leaving maybe an empty
            # folder on disk; a plain `git rm` would then fail with "did not match any files".
            unstaged = _git(mirror_dir, 'rm', '-r', '-f', '--ignore-unmatch', '--', name)
            if unstaged.returncode == 0:
                mirror_touched = True
                # Untracked leftovers (raw files the mirror never prunes, see _raw_kept_out)
                # would keep the folder alive and let _restore_missing_brains revive the brain
                # once the tombstone expires.
                shutil.rmtree(mirrored_brain, ignore_errors=True)
            else:
                removed = False
        report['deleted' if removed else 'failed'].append(name)
    if mirror_touched:
        _git(mirror_dir, 'commit', '-m', f'sync: áp giấy báo tử ({_machine_label()})')
    return report


def _force_add_anh(mirror_dir: str, rels: List[str], chunk: int = 100) -> None:
    """`git add -f` exactly the images copied into the mirror, in batches that stay under the
    command-line limit (about 32k characters on Windows). Forced because each brain's
    .gitignore ignores images; naming files one by one is far safer than loosening the
    .gitignore, which would also let the ignored raw logs in."""
    for start in range(0, len(rels), chunk):
        _git(mirror_dir, 'add', '-f', '--', *rels[start : start + chunk], timeout=120)


def sync_brains(
    brains_dir: str,
    mirror_dir: str,
    repo_url: str,
    token: str,
    branch: str = 'main',
    trash_dir: Optional[str] = None,
    protected_names=None,
    sync_images: bool = False,
) -> dict:
    """Two-way sync of the whole brains folder with the GitHub repo. Returns
    {ok, pushed, committed, merged, restored, conflicts, applied, deleted, error?}."""
    if not has_git():
        return {
            'ok': False,
            'error': _say(
                'Máy chưa cài git (cần cài git để đồng bộ)',
                'git is not installed on this machine (git is needed to sync)',
            ),
        }
    if not repo_url or not token:
        return {
            'ok': False,
            'error': _say(
                'Chưa cấu hình repository URL hoặc token',
                'Repository URL or token is not configured',
            ),
        }
    if not Path(brains_dir).is_dir():
        return {
            'ok': False,
            'error': _say(
                f'Thư mục brains không tồn tại: {brains_dir}',
                f'The brains folder does not exist: {brains_dir}',
            ),
        }
    if not _SYNC_GUARD.acquire(blocking=False):
        return {
            'ok': False,
            'busy': True,
            'error': _say(
                'Đang có phiên đồng bộ khác chạy - thử lại sau',
                'Another sync is running - try again later',
            ),
        }
    try:
        return _sync_brains_locked(
            str(brains_dir),
            str(mirror_dir),
            repo_url,
            token,
            branch,
            trash_dir,
            protected_names,
            sync_images,
        )
    except subprocess.TimeoutExpired as exc:
        return {'ok': False, 'error': _timeout_message(exc, token)}
    except Exception as exc:
        return {'ok': False, 'error': _redact(f'{type(exc).__name__}: {exc}', token)}
    finally:
        _SYNC_GUARD.release()


def _timeout_message(e: subprocess.TimeoutExpired, token: str = '') -> str:
    """Say in words which git step ran out of time, for how long, and what to do. The raw
    exception is a command line (`Command '[git, -C, ..., add, -A]' timed out after 30 seconds`)."""
    command = [str(part) for part in (e.cmd or [])]
    step = 'git'
    if len(command) > 3:
        step = next((part for part in command[3:] if not part.startswith('-')), 'git')
    minutes = max(1, int(round(float(e.timeout or 0) / 60)))
    message = _say(
        f'Lệnh git {step} chạy quá {minutes} phút nên bị dừng. Thư mục brains có quá nhiều file '
        f'(thường là thư mục tạm hay bản chép). Dọn bớt rồi bấm Đồng bộ ngay để thử lại.',
        f'git {step} ran longer than {minutes} minutes and was stopped. The brains folder has too '
        f'many files (often temporary folders or copies). Clean some up, then click Sync now to '
        f'try again.',
    )
    return _redact(message, token)


def _prepare_mirror(mirror_dir: str) -> Optional[str]:
    """Create the mirror repo if needed and configure it; returns an error text or None."""
    Path(mirror_dir).mkdir(parents=True, exist_ok=True)
    if not is_git_checkout(mirror_dir):
        init = _git(mirror_dir, 'init')
        if init.returncode != 0:
            return (init.stderr or _say('git init lỗi', 'git init failed'))[:200]
    _set_identity(mirror_dir, f'Naota Sync ({_machine_label()})')
    # Bytes travel verbatim between machines: with autocrlf, Windows git would flip LF and CRLF
    # on add and checkout and the same file would differ from the VPS copy forever.
    _git(mirror_dir, 'config', 'core.autocrlf', 'false')
    return None


def _snapshot_into_mirror(
    brains_dir: str, mirror_dir: str, sync_images: bool, report: dict
) -> None:
    snapshot = _sync_mirror(brains_dir, mirror_dir, sync_images)
    copied_images = snapshot.pop('image_rels', [])
    report.update(snapshot)
    _git(mirror_dir, 'add', '-A', timeout=BULK_GIT_TIMEOUT)
    # Each brain's .gitignore (text-only allow list) is copied into the mirror and git honours
    # it per folder, so `add -A` skips the images just copied. Force-add only that list, never
    # -f on the whole tree, which would sweep in the raw logs too. Deleted images are recorded
    # by `add -A` regardless of ignore rules.
    if sync_images and copied_images:
        _force_add_anh(mirror_dir, copied_images)
    label = f'backup: {time.strftime("%Y-%m-%d %H:%M:%S")} ({_machine_label()})'
    commit = _git(mirror_dir, 'commit', '-m', label, timeout=BULK_GIT_TIMEOUT)
    report['committed'] = commit.returncode == 0


def _missing_locally(brains_dir: str, mirror_dir: str, sync_images: bool) -> set:
    """Self-heal: files in the mirror HEAD that the brains folder lacks are always applied. This
    covers a restore when the mirror is already up to date (empty diff) but the brains were
    wiped. Only adds, never deletes: deletes only come through the integration diff."""
    if not _has_head(mirror_dir):
        return set()
    return {
        rel
        for rel in _git_paths_z(mirror_dir, 'ls-tree', '-r', '--name-only', '-z', 'HEAD')
        if not _backup_skip(rel, sync_images) and not (Path(brains_dir) / rel).exists()
    }


def _sync_brains_locked(
    brains_dir: str,
    mirror_dir: str,
    repo_url: str,
    token: str,
    branch: str,
    trash_dir: Optional[str] = None,
    protected_names=None,
    sync_images: bool = False,
) -> dict:
    report = {
        'ok': False,
        'pushed': False,
        'committed': False,
        'merged': False,
        'restored': False,
        'conflicts': [],
        'applied': 0,
        'deleted': 0,
        'applied_sample': [],
        'deleted_sample': [],
        'brains_deleted': [],
        # Media never goes to GitHub (see "Only text goes into git" above). The count is
        # reported so the page can say so plainly.
        'media_bo_qua': 0,
        'media_bytes': 0,
    }
    if not trash_dir:
        trash_dir = str(Path(mirror_dir).parent / 'brain-trash')  # next to the mirror, in STATE_DIR
    gc_trash(trash_dir, 30)
    gc_tombstones(brains_dir, _TOMBSTONE_LIFETIME)
    problem = _prepare_mirror(mirror_dir)
    if problem:
        return {**report, 'error': problem}

    # Must come before the snapshot: see _restore_missing_brains.
    _restore_missing_brains(brains_dir, mirror_dir, protected_names)

    sync_start = time.time()
    if _brains_has_content(brains_dir):
        _snapshot_into_mirror(brains_dir, mirror_dir, sync_images, report)
    else:
        report['restored'] = True  # empty brains: only receive, never record deletions

    head_probe = _git(mirror_dir, 'rev-parse', '-q', '--verify', 'HEAD')
    pre_head = _out(head_probe) if head_probe.returncode == 0 else None
    remote = _auth_url(repo_url, token)

    for attempt in (1, 2):
        fetch = _git(mirror_dir, 'fetch', remote, branch, timeout=BULK_GIT_TIMEOUT)
        fetch_said = ((fetch.stderr or '') + (fetch.stdout or '')).lower()
        branch_absent = fetch.returncode != 0 and "couldn't find remote ref" in fetch_said
        if fetch.returncode != 0 and not branch_absent:
            reason = (fetch.stderr or _say('lỗi', 'error')).strip()[:250]
            return {**report, 'error': _redact('fetch: ' + reason, token)}
        changed = set()
        if not branch_absent:
            merged = _integrate_remote(mirror_dir, pre_head)
            if merged.get('error'):
                return {**report, 'error': _redact(merged['error'], token)}
            report['merged'] = report['merged'] or bool(merged.get('merged'))
            report['conflicts'].extend(merged.get('conflicts', []))
            changed = _changed_by_integration(mirror_dir, pre_head)
        # Tombstones go first, before the self-heal and apply back can bring those brains back.
        tombs = _apply_tombstones(brains_dir, mirror_dir, trash_dir, protected_names)
        if tombs['failed']:
            _rollback_mirror(mirror_dir, pre_head)
            names = ', '.join(tombs['failed'][:2])
            return {
                **report,
                'error': _say(
                    'Áp giấy báo tử lỗi (' + names + ') - hoãn push, lần sau tự thử lại',
                    'Applying deletion markers failed (' + names + ') - push postponed, '
                    'it retries next time',
                ),
            }
        if tombs['deleted']:
            report['brains_deleted'] = (report['brains_deleted'] + tombs['deleted'])[:50]
        changed |= _missing_locally(brains_dir, mirror_dir, sync_images)
        if changed:
            applied = _apply_back(mirror_dir, brains_dir, changed, sync_start, sync_images)
            report['applied'] += applied['applied']
            report['deleted'] += applied['deleted']
            report['applied_sample'] = (report['applied_sample'] + applied['applied_sample'])[:20]
            report['deleted_sample'] = (report['deleted_sample'] + applied['deleted_sample'])[:20]
            failed = applied['failed']
            if failed:
                # The invariant: an incomplete apply rolls the mirror back and pushes nothing.
                _rollback_mirror(mirror_dir, pre_head)
                return {
                    **report,
                    'error': _say(
                        f'Áp bản đồng bộ về máy lỗi {len(failed)} file '
                        f'(vd {failed[:2]}) - đã hoãn push, lần sau tự thử lại',
                        f'Applying the synced copy to this machine failed for {len(failed)} '
                        f'files (e.g. {failed[:2]}) - push postponed, it retries next time',
                    ),
                }
        head_now = _git(mirror_dir, 'rev-parse', '-q', '--verify', 'HEAD')
        if head_now.returncode != 0:
            report['ok'] = True  # both sides empty: nothing to sync
            return report
        push = _git(
            mirror_dir, 'push', remote, f'HEAD:refs/heads/{branch}', timeout=BULK_GIT_TIMEOUT
        )
        if push.returncode == 0:
            report['ok'] = True
            report['pushed'] = True
            return report
        refusal = (push.stderr or '').strip()
        overtaken = any(hint in refusal for hint in ('fetch first', 'non-fast-forward', 'rejected'))
        if attempt == 1 and overtaken:
            pre_head = _out(head_now)  # another machine pushed in between: integrate again
            continue
        return {
            **report,
            'error': _redact(('push: ' + (refusal or _say('lỗi', 'error')))[:300], token),
        }
    return {
        **report,
        'error': _say(
            'push liên tục bị vượt - thử lại sau', 'push kept getting overtaken - try again later'
        ),
    }


# ------------------------------------------------------------------------------------------
# Tombstones: a deliberate brain delete, recorded so every machine deletes it too.
# One file per brain at <brains_dir>/.naota-tombstones/<name>.json. It syncs with the repo
# (not in _backup_skip) and never shows up as a brain (/brains hides names starting with '.').
# ------------------------------------------------------------------------------------------
TOMBSTONE_DIR = '.naota-tombstones'
# 180 days, longer than the trash, so a machine offline for months does not revive the brain.
_TOMBSTONE_LIFETIME = 180 * 86400


def _tombstone_path(brains_dir: str, name: str) -> Path:
    return Path(brains_dir) / TOMBSTONE_DIR / f'{name}.json'


def write_tombstone(brains_dir: str, name: str) -> None:
    """Record that brain <name> was deleted on purpose. Written atomically (.tmp then replace)."""
    if not name:
        return
    final = _tombstone_path(brains_dir, name)
    final.parent.mkdir(parents=True, exist_ok=True)
    record = {'name': name, 'deleted_at': int(time.time()), 'host': _machine_label(), 'v': 1}
    staging = Path(f'{final}.tmp')  # .tmp is in _backup_skip, a half-written file never syncs
    staging.write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
    os.replace(str(staging), str(final))


def clear_tombstone(brains_dir: str, name: str) -> None:
    """Withdraw brain <name>'s tombstone (a brain is created again under that name)."""
    try:
        _tombstone_path(brains_dir, name).unlink()
    except FileNotFoundError:
        return
    except Exception as exc:
        print(f'[tombstone clear] {name}: {exc}', file=sys.stderr)


def _read_tombstones(root: str) -> List[dict]:
    """Every readable tombstone under <root>/.naota-tombstones/, each tagged with `_file`."""
    folder = Path(root) / TOMBSTONE_DIR
    if not folder.is_dir():
        return []
    stones: List[dict] = []
    for path in sorted(folder.glob('*.json')):
        try:
            record = json.loads(path.read_text(encoding='utf-8'))
        except Exception:
            continue
        if isinstance(record, dict) and record.get('name'):
            record['_file'] = path.name
            stones.append(record)
    return stones


def gc_tombstones(brains_dir: str, ttl: int = _TOMBSTONE_LIFETIME) -> int:
    """Remove tombstones older than <ttl> seconds (180 days by default). Returns how many."""
    now = int(time.time())
    removed = 0
    for stone in _read_tombstones(brains_dir):
        if now - int(stone.get('deleted_at', now)) <= ttl:
            continue
        try:
            (Path(brains_dir) / TOMBSTONE_DIR / stone['_file']).unlink()
        except Exception:
            continue
        removed += 1
    return removed


# ------------------------------------------------------------------------------------------
# Local trash: deleted brains are kept 30 days for rescue. Outside the synced area, never in git.
# ------------------------------------------------------------------------------------------
def move_to_trash(brain_dir: str, trash_dir: str, name: str) -> Optional[str]:
    """Move a brain folder to <trash_dir>/<name>__<time>/ and return the new path, or None when
    the source is not a folder. shutil.move handles another drive. Three tries, because on
    Windows an engine may still hold a file open for a moment."""
    source = Path(brain_dir)
    if not source.is_dir():
        return None
    stamp = time.strftime('%Y%m%d-%H%M%S')
    target = Path(trash_dir) / f'{name}__{stamp}'
    suffix = 1
    while target.exists():
        target = Path(trash_dir) / f'{name}__{stamp}-{suffix}'
        suffix += 1
    target.parent.mkdir(parents=True, exist_ok=True)
    last_error = None
    for _try in range(3):
        try:
            shutil.move(str(source), str(target))
        except Exception as exc:
            last_error = exc
            time.sleep(0.3)
            continue
        return str(target)
    raise last_error


def gc_trash(trash_dir: str, days: int = 30) -> int:
    """Delete trash entries whose folder mtime is older than <days>. Returns how many."""
    trash = Path(trash_dir)
    if not trash.is_dir():
        return 0
    cutoff = time.time() - days * 86400
    removed = 0
    for entry in trash.iterdir():
        with contextlib.suppress(Exception):
            if entry.is_dir() and entry.stat().st_mtime < cutoff:
                shutil.rmtree(str(entry))
                removed += 1
    return removed


def _dir_newer_than(root: str, ts: int) -> bool:
    """Does any file under root (nested .git aside) have an mtime past ts, with 1 s of slack?
    A brain rebuilt or edited after its tombstone must not be deleted."""
    if ts <= 0:
        return False
    for folder, subdirs, files in os.walk(root):
        subdirs[:] = [d for d in subdirs if d not in _NEVER_WALK]
        for file_name in files:
            try:
                if os.path.getmtime(os.path.join(folder, file_name)) > ts + 1:
                    return True
            except Exception:
                continue
    return False


# ------------------------------------------------------------------------------------------
# BrainLock: a per-brain file lock that also keeps other processes out.
# ------------------------------------------------------------------------------------------
def _try_lock(handle) -> None:
    """Take the lock without waiting; raises OSError when someone else holds it."""
    if os.name == 'nt':
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        return
    import fcntl

    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(handle) -> None:
    if os.name == 'nt':
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class BrainLock:
    """Exclusive lock on one brain through <root>/.naota-learn.lock (flock on POSIX, msvcrt on
    Windows), polled until the timeout. Meant as a context manager inside a worker thread, since
    waiting blocks."""

    def __init__(self, root: str, timeout: float = 30.0):
        self.path = Path(root) / '.naota-learn.lock'
        self.timeout = timeout
        self._handle = None
        self._held = False

    def _close(self) -> None:
        with contextlib.suppress(Exception):
            self._handle.close()
        self._handle = None

    def acquire(self) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._handle = open(self.path, 'a+')
        except Exception:
            return False
        give_up_at = time.time() + self.timeout
        while True:
            try:
                _try_lock(self._handle)
            except OSError:
                if time.time() >= give_up_at:
                    self._close()
                    return False
                time.sleep(0.25)
                continue
            self._held = True
            return True

    def release(self) -> None:
        if not self._handle:
            return
        if self._held:
            with contextlib.suppress(Exception):
                _unlock(self._handle)
        self._close()
        self._held = False

    def __enter__(self):
        self.acquired = self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False
