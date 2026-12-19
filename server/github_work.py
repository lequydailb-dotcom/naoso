"""GitHub work Naota carries out for the repos attached to a chat (spec github-trong-chat-spec,
sections 8 and 9).

Once a turn is saved (`after_turn`), each attached repo whose worktree moved goes through:

    local gate (section 7) --red--> fix turn in the same chat (counted, MAX_FIX_ROUNDS at most)
         |
        green --> commit --> push the branch --> open or reuse a draft PR --> CI pending

A background watcher (`tick`, every POLL_FAST_S or POLL_SLOW_S) then asks GitHub about each
pushed commit:

    CI red    --> looks like runner trouble: rerun the job once; otherwise a fix turn with the
                  failing logs. Same checks red on the base branch: not our failure, say so, stop.
    CI green  --> PR marked ready, `integ=ready`, merged when the repo allows it. A cross review
                  runs first only with the repo's review switch on (off by default) or when a
                  person asks; its findings wait for the person to choose "fix them" or "skip
                  and merge".
    no checks --> after NO_CI_GRACE_S: `no_ci`, never counted as green
    too slow  --> after CI_WAIT_S: stuck, with the reason

Facts come from git and GitHub, never from what a model claimed (section 4.1). Each outward step
is keyed in github_store, so a repeated event or a restart can never push, open a PR or start a
fix round twice. Results are posted in the chat owning the repo (`notify`), and a fix round is the
next turn of that chat (`start_turn`), in the same worktree with the same engine.

main hands in notify / start_turn / session_info through `configure`; nothing here imports main.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import threading
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import github_gate
import github_repos
import github_store
import localefmt
from github_api import GitHubError

MAX_FIX_ROUNDS = 3  # spec 9.4
CI_WAIT_S = 60 * 60  # spec 9.4: one hour per commit
NO_CI_GRACE_S = 180  # spec 9.3: checks get three minutes to show up
POLL_FAST_S = 30  # during the first ten minutes after a push
POLL_SLOW_S = 120
FAST_WINDOW_S = 600
LOG_TAIL = 6000
FIX_MARKER = '[Naota GitHub]'
REVIEW_DIFF_MAX = 60000
REVIEW_TIMEOUT_S = 600
# How many reviewers are tried on one head before the review is dropped. With a single try, one
# engine that could not run skipped the review entirely and gave no reason.
REVIEW_TRY_MAX = 2
LESSONS_MAX = 30
# After a green gate a failed push or PR is retried rather than left for someone to spot ("once
# GitHub is connected it must push on its own, like Claude's cloud sessions"). Triggers: the
# chat's next turn, the watcher on this schedule, GitHub being reconnected (immediately) and the
# "Push again" button.
SHIP_RETRY_S = (60, 120, 300, 600, 1800)
SHIP_RETRY_MAX = 30  # roughly 13 hours; a reconnect or the button still retries afterwards

Notify = Callable[[str, str, bool], Awaitable[Any]]
StartTurn = Callable[[str, str], Awaitable[bool]]
SessionInfo = Callable[[str], Dict[str, Any]]
# review(prompt, provider, model) -> raw text of a text-only turn on THAT provider (phase G5,
# spec section 10). An empty model means the one chosen on the provider's Models page card.
Review = Callable[[str, str, str], Awaitable[str]]

# Hooks filled in by `configure`.
_notify_chat: Optional[Notify] = None
_start_turn: Optional[StartTurn] = None
_chat_info_hook: Optional[SessionInfo] = None
_review: Optional[Review] = None
_reviewer_list: Optional[Callable[[], List[str]]] = None
# "groq (openai/gpt-oss-120b)": the chat names the exact model behind a review, not just the provider.
_label_hook: Callable[..., str] = lambda p, m='': f'{p} ({m})' if m else p
_brain_dir: Callable[[str], str] = lambda b: b

# Gate bookkeeping, shared between the event loop and worker threads.
_last_gate: Dict[str, str] = {}  # chat:repo -> fingerprint the last gate ran on
_gating: Dict[str, bool] = {}  # chat:repo -> a gate is running right now
_gate_lock = threading.Lock()
# The latest green gate per chat and repo, with the fingerprint it is valid for. Retrying a failed
# push reuses it instead of rerunning every local check on code that did not change.
_green_reports: Dict[str, Tuple[str, Dict[str, Any]]] = {}
# chat+repo keys with a push under way. Everything runs on one event loop, so a plain set is
# enough to stop two pushes racing.
_PUSHES_IN_FLIGHT: set = set()
_BG_TASKS: set = set()


def _tr(vi: str, en: str) -> str:
    return localefmt.chu(vi, en)


def configure(
    notify: Optional[Notify] = None,
    start_turn: Optional[StartTurn] = None,
    session_info: Optional[SessionInfo] = None,
    review: Optional[Review] = None,
    reviewers: Optional[Callable[[], List[str]]] = None,
    brain_root: Optional[Callable[[str], str]] = None,
    reviewer_label: Optional[Callable[..., str]] = None,
) -> None:
    """Install main's hooks; any argument left as None keeps what was there before."""
    global _notify_chat, _start_turn, _chat_info_hook, _review, _reviewer_list
    global _brain_dir, _label_hook
    _notify_chat = notify if notify is not None else _notify_chat
    _start_turn = start_turn if start_turn is not None else _start_turn
    _chat_info_hook = session_info if session_info is not None else _chat_info_hook
    _review = review if review is not None else _review
    _reviewer_list = reviewers if reviewers is not None else _reviewer_list
    _brain_dir = brain_root if brain_root is not None else _brain_dir
    _label_hook = reviewer_label if reviewer_label is not None else _label_hook


def st() -> github_store.Store:
    return github_store.store()


async def _post(sid: str, text: str, ok: bool, once: str = '') -> None:
    """Write into the chat. With `once`, the same message is never posted twice, restarts included."""
    if once and not st().mark_step(f'notify:{once}'):
        return
    if not text or _notify_chat is None:
        return
    try:
        await _notify_chat(sid, text, ok)
    except Exception:
        pass


def _pr_link_line(row: Dict[str, Any]) -> str:
    url = row.get('pr_url')
    return f'\n{url}' if url else ''


def _head_of(worktree: str) -> str:
    return github_repos.git_out(['rev-parse', 'HEAD'], worktree)


# ---- Local gate (phase G2) ----------------------------------------------------------------------
def checks_for(rec: Dict[str, Any], worktree: str) -> List[Dict[str, str]]:
    """The repo's saved checks when it has a list, else what github_gate suggests for the tree."""
    stored = rec.get('checks')
    if not isinstance(stored, list):
        return github_gate.suggest_checks(worktree)
    return [check for check in stored if isinstance(check, dict) and check.get('run')]


def fingerprint(worktree: str) -> str:
    parts = (
        _head_of(worktree),
        github_repos.git_out(['status', '--porcelain', '--untracked-files=all'], worktree),
        github_repos.git_out(['diff', 'HEAD'], worktree),
    )
    return hashlib.sha256('\n'.join(parts).encode('utf-8', 'replace')).hexdigest()


def _base_branch_of(repo: Dict[str, Any]) -> str:
    return repo.get('base_branch') or repo.get('default_branch') or 'main'


def _remote_base(repo: Dict[str, Any]) -> str:
    return 'origin/' + _base_branch_of(repo)


def _has_work(repo: Dict[str, Any]) -> bool:
    tree = repo['worktree']
    count = github_repos.git_out(['rev-list', '--count', f'{_remote_base(repo)}..HEAD'], tree)
    return (count or '0') != '0' or github_repos.is_dirty(tree)


def _has_unpushed(repo: Dict[str, Any], row: Dict[str, Any]) -> bool:
    """Is there anything GitHub lacks: uncommitted edits, or a HEAD other than the pushed one?"""
    tree = repo['worktree']
    if github_repos.is_dirty(tree):
        return True
    return _head_of(tree) != (row.get('head_sha') or '') and _has_work(repo)


def gate_repo(
    sid: str, brain: str, repo: Dict[str, Any], force: bool = False
) -> Optional[Dict[str, Any]]:
    """Gate one attached repo when its worktree changed since the previous gate. None when there
    is nothing to do."""
    tree = repo.get('worktree') or ''
    if not tree:
        return None
    slot = f"{sid}:{repo.get('full_name')}"
    try:
        state = fingerprint(tree)
    except github_repos.RepoError:
        return None
    with _gate_lock:
        unchanged = not force and _last_gate.get(slot) == state
        if _gating.get(slot) or unchanged:
            return None
        _gating[slot] = True
    try:
        report = None
        if _has_work(repo):
            settings = github_repos.find(brain, repo['full_name']) or {}
            report = github_gate.run_gate(tree, _remote_base(repo), checks_for(settings, tree))
            report['full_name'] = repo['full_name']
        with _gate_lock:
            _last_gate[slot] = state
        return report
    finally:
        with _gate_lock:
            _gating.pop(slot, None)


# ---- Commit, push and PR (section 8) ------------------------------------------------------------
def _slug(text: str) -> str:
    import unicodedata

    # NFKD leaves the Vietnamese "d with stroke" whole, so it is mapped by hand first.
    plain = str(text or '').translate(str.maketrans({'đ': 'd', 'Đ': 'D'}))
    plain = unicodedata.normalize('NFKD', plain).encode('ascii', 'ignore').decode().lower()
    words = re.sub(r'[^a-z0-9]+', '-', plain).strip('-').split('-')
    return '-'.join(words[:6])[:40].strip('-')


def _committer_env() -> Dict[str, str]:
    who = github_repos.identity()
    env = {}
    for role in ('AUTHOR', 'COMMITTER'):
        env[f'GIT_{role}_NAME'] = who['name']
        env[f'GIT_{role}_EMAIL'] = who['email']
    return env


def commit_all(worktree: str, message: str) -> str:
    """Commit everything in the worktree (.gitignore respected) and return the new HEAD."""
    import subprocess

    import winproc

    github_repos.git(['add', '-A'], worktree)
    staged = github_repos.git_out(['diff', '--cached', '--name-only'], worktree)
    if staged:
        result = subprocess.run(
            ['git', 'commit', '-q', '-F', '-'],
            cwd=worktree,
            input=message,
            text=True,
            capture_output=True,
            env={**github_repos.git_env(), **_committer_env()},
            encoding='utf-8',
            errors='replace',
            creationflags=winproc.no_window(),
        )
        if result.returncode != 0:
            said = (result.stderr or result.stdout or '').strip().splitlines()
            last = said[-1] if said else '?'
            raise github_repos.RepoError(_tr('Không commit được: ', 'Commit failed: ') + last)
    return _head_of(worktree)


def _task_title(task: str) -> str:
    """First line the person actually typed, skipping the bracketed blocks the dashboard adds.

    A turn looks like "[NGỮ CẢNH GIAO DIỆN: trang=workspace]", "[File đính kèm để ĐỌC ...: -
    /path ...]", "[Giờ gửi tin này: ...]" and then the request. Using the very first line gave every
    job of a chat the same name ("ngu-canh-giao-dien-trang-workspace"), so the second job found its
    branch name already in use (owner/blog, 13/11/2026)."""
    in_block = False
    for line in (raw.strip() for raw in str(task or '').splitlines()):
        if in_block or line.startswith('['):
            # A block may span lines; it ends on the line closing the bracket.
            in_block = not line.endswith(']')
            continue
        if line and not line.startswith('\U0001f4ce'):  # skip "📎 /path" attachment lines
            return line
    return ''


def _local_branch_exists(tree: str, name: str) -> bool:
    probe = github_repos.git(
        ['rev-parse', '--verify', '--quiet', f'refs/heads/{name}'], tree, check=False
    )
    return probe.returncode == 0


def _branch_taken(wt: str, name: str, cur: str) -> bool:
    """Would pushing HEAD to `name` collide? Yes when another local branch has that name, or when
    origin's branch of that name holds commits HEAD lacks (say an older job whose PR was squashed)."""
    if name != cur and _local_branch_exists(wt, name):
        return True
    try:
        listing = github_repos.git(
            ['ls-remote', 'origin', f'refs/heads/{name}'], wt, auth=True, check=False, timeout=60
        )
    except github_repos.RepoError:
        return False  # cannot ask; the push will report whatever is really wrong
    remote = (listing.stdout or '').split() if listing.returncode == 0 else []
    if not remote:
        return False
    # Usable only as a fast-forward, i.e. HEAD contains it. An unknown sha fails the check: taken.
    contained = github_repos.git(
        ['merge-base', '--is-ancestor', remote[0], 'HEAD'], wt, check=False
    )
    return contained.returncode != 0


def _pick_branch(sid: str, repo: Dict[str, Any], title: str) -> str:
    """Settle on `naota/<slug>-<id6>` at the first push (spec 6); the branch is fixed afterwards.

    The result is always a name Naota can push to without overwriting: if the wanted name is in use
    locally, or on GitHub with other history, `-2`, `-3`... is appended. Naota never force-pushes,
    so a collision used to halt the job with "has commits this machine lacks" until someone renamed
    the branch by hand."""
    tree = repo['worktree']
    current = github_repos.git_out(['rev-parse', '--abbrev-ref', 'HEAD'], tree)
    session_branch = github_repos.session_branch(sid)
    slug = _slug(title)
    if current == session_branch and slug:
        wanted = f"naota/{slug}-{session_branch.split('/', 1)[1][:6]}"
    else:
        wanted = current
    choice = wanted
    suffix = 2
    while suffix < 60 and _branch_taken(tree, choice, current):
        choice = f'{wanted}-{suffix}'
        suffix += 1
    if choice == current:
        return current
    renamed = github_repos.git(['branch', '-m', choice], tree, check=False)
    return choice if renamed.returncode == 0 else current


class PushError(github_repos.RepoError):
    """A failed push or PR step, tagged with its kind, which picks the wording and the retry."""

    def __init__(self, message: str, kind: str):
        super().__init__(message)
        self.kind = kind  # one of auth, perm, diverged, other


_AUTH_RE = re.compile(
    r'(could not read Username|Authentication failed|Invalid username or password|'
    r'returned error: 401|terminal prompts disabled|Bad credentials)',
    re.I,
)
_NO_WRITE_RE = re.compile(
    r'(returned error: 403|returned error: 404|Permission to \S+ denied|'
    r'Write access to repository not granted|Repository not found|denied to )',
    re.I,
)


def auth_message() -> str:
    return _tr(
        'GitHub không nhận đăng nhập của Naota khi đẩy code: chưa kết nối, hoặc token đã hết hạn'
        ' hay bị thu hồi. Vào trang Kết nối, đăng nhập lại GitHub. Kết nối xong Naota tự đẩy lại'
        ' ngay, không cần nhắn gì, code đã commit trên máy không mất.',
        "GitHub did not accept Naota's sign-in when pushing: not connected, or the token expired"
        ' or was revoked. Sign in to GitHub again on the Connections page. Once connected Naota'
        ' pushes again on its own, no message needed; the committed code on this machine is safe.',
    )


def _no_write_message(full_name: str) -> str:
    login = '?'
    if github_repos.token():
        login = github_repos.status().get('login') or '?'
    return _tr(
        f'Tài khoản GitHub {login} không có quyền ghi vào {full_name}. Đăng nhập bằng nút Đăng'
        ' nhập với GitHub thì cài app Naota cho repository này (trang Kết nối, phần chọn'
        ' repository); dùng token thì token cần quyền ghi Contents (token cổ điển: quyền'
        ' repository). Sửa xong Naota tự đẩy lại.',
        f'GitHub account {login} cannot write to {full_name}. With Sign in with GitHub, install'
        ' the Naota app on this repository (Connections page, repository picker); with a token, it'
        ' needs Contents write (classic token: the repository scope). Once fixed Naota pushes'
        ' again on its own.',
    )


def push_error(stderr: str, branch: str, full_name: str) -> PushError:
    """Turn a failed `git ls-remote` / `git push` into words a person can act on, never the raw
    git prompt error."""
    raw = str(stderr or '')
    lines = raw.strip().splitlines()
    last = github_repos._redact(lines[-1] if lines else '?')
    if 'non-fast-forward' in raw or 'fetch first' in raw:
        text = _tr(
            f'Nhánh {branch} trên GitHub có commit mà máy này không có, Naota không ghi đè. ({last})',
            f'Branch {branch} on GitHub has commits this machine lacks; Naota does not overwrite'
            f' them. ({last})',
        )
        return PushError(text, 'diverged')
    if _AUTH_RE.search(raw):
        return PushError(auth_message(), 'auth')
    if _NO_WRITE_RE.search(raw):
        return PushError(_no_write_message(full_name), 'perm')
    text = _tr(
        f'Đẩy lên không được: {last}. Naota tự thử lại sau ít phút.',
        f'Push failed: {last}. Naota tries again in a few minutes.',
    )
    return PushError(text, 'other')


def fail_kind(e: BaseException) -> str:
    if isinstance(e, PushError):
        return e.kind
    if not isinstance(e, GitHubError):
        return 'other' if github_repos.token() else 'auth'
    if e.status == 401:
        return 'auth'
    return 'perm' if e.status in (403, 404) else 'other'


def push(repo: Dict[str, Any], branch: str) -> Tuple[str, bool]:
    """Push HEAD to origin/<branch> without ever forcing. Returns (sha, pushed_now)."""
    tree, full_name = repo['worktree'], repo.get('full_name') or ''
    sha = _head_of(tree)
    if not github_repos.token():
        raise PushError(auth_message(), 'auth')
    ref = f'refs/heads/{branch}'
    listing = github_repos.git(['ls-remote', 'origin', ref], tree, auth=True, check=False)
    if listing.returncode != 0:
        raise push_error(listing.stderr or listing.stdout, branch, full_name)
    remote = (listing.stdout or '').split()
    if remote and remote[0] == sha:
        return sha, False
    sent = github_repos.git(
        ['push', 'origin', f'HEAD:{ref}'], tree, auth=True, check=False, timeout=300
    )
    if sent.returncode != 0:
        raise push_error(sent.stderr or sent.stdout, branch, full_name)
    github_repos.git(['branch', f'--set-upstream-to=origin/{branch}'], tree, check=False)
    return sha, True


_CHECK_WORDS = {
    'pass': 'passed',
    'fail': 'FAILED',
    'skipped': 'skipped (tool missing here, CI decides)',
}


def pr_body(info: Dict[str, Any], report: Dict[str, Any], sid: str) -> str:
    out = ['Opened by Naota from a chat.', '']
    task = info.get('task')
    if task:
        quoted = str(task)[:1500].replace('\n', '\n> ')
        out.extend(['**Task**', '', f'> {quoted}', ''])
    checks = report.get('checks') or []
    if not checks:
        out.extend(['No local check could run before push.', ''])
    else:
        out.extend(['**Local checks before push**', ''])
        for check in checks:
            command = check['run'].splitlines()[0][:100]
            out.append(f"- `{command}`: {_CHECK_WORDS[check['status']]}")
        out.append('')
    blocked = report.get('merge_block')
    if blocked:
        out.extend(['**Needs a person before merging**', ''])
        out.extend(f"- `{item['path']}`: {item['kind']}" for item in blocked[:10])
        out.append('')
    if report.get('too_big'):
        limit = github_gate.DIFF_THRESHOLD
        out.extend([f"Diff: {report['diff_lines']} lines, over the {limit}-line threshold.", ''])
    engine = ' '.join(part for part in (info.get('engine'), info.get('model')) if part)
    if engine:
        out.append(f'Engine: {engine}')
    out.append(f'Naota chat: `{sid[:8]}`')
    return '\n'.join(out)


def ensure_pr(repo: Dict[str, Any], branch: str, title: str, body: str) -> Dict[str, Any]:
    api = github_repos.client()
    full_name = repo['full_name']
    existing = api.find_pull(full_name, branch)
    if existing and existing.get('state') == 'open':
        return existing
    return api.create_pull(
        full_name, branch, _base_branch_of(repo), title[:120] or branch, body, draft=True
    )


def _chat_info(sid: str) -> Dict[str, Any]:
    try:
        found = _chat_info_hook(sid) if _chat_info_hook else {}
        return dict(found or {})
    except Exception:
        return {}


# Everything a new job starts from once the previous PR of the chat is merged.
_FRESH_JOB = dict(
    branch='',
    head_sha='',
    pr_number=0,
    pr_url='',
    pr_node_id='',
    ci='none',
    integ='no_pr',
    post_merge='',
    merged_sha='',
    fix_rounds=0,
    rerun_used=0,
)


def ship(sid: str, brain: str, repo: Dict[str, Any], report: Dict[str, Any]) -> Dict[str, Any]:
    """The gate passed: commit, push, open or reuse the PR, and record the pushed commit as CI
    pending."""
    full_name = repo['full_name']
    info = _chat_info(sid)
    # The job's own request names the PR; the chat title only describes the chat's FIRST job.
    title = (
        _task_title(str(info.get('task') or ''))[:100]
        or (info.get('title') or '').strip()
        or _tr('Thay đổi từ Naota', 'Changes from Naota')
    )
    row = st().ensure(
        sid,
        full_name,
        brain=brain,
        worktree=repo['worktree'],
        base_branch=_base_branch_of(repo),
        engine=str(info.get('engine') or ''),
        model=str(info.get('model') or ''),
    )
    owed = ship_failed(row)
    if owed.get('task'):
        # Retrying a failed push: the job is what was asked back then, not the "push it" since.
        info['task'] = owed['task']
    merged = row.get('integ') == 'merged'
    if owed and row.get('title') and not merged:
        title = row['title']
    elif merged or not row.get('pr_number'):
        # A new job: named by its own request and aimed at the base the chat uses now.
        row = st().update(sid, full_name, title=title[:200], base_branch=_base_branch_of(repo))
    else:
        title = row.get('title') or title  # later pushes of the same job keep the PR's name
    if row.get('integ') == 'merged':
        # The chat's last PR is merged, so this is a new job on whatever branch the tree is on.
        row = st().update(sid, full_name, **_FRESH_JOB)
    commit_all(repo['worktree'], f'{title[:72]}\n\nNaota chat {sid[:8]}')
    # A branch is settled once a push to it succeeded. A name stored by a push that never went
    # through (GitHub held other history there, or a row older than the clash check) is not ours
    # yet, so choose again; otherwise every retry and the "Push again" button kept hitting the
    # same taken name (14/11/2026).
    settled = row.get('head_sha') or row.get('pr_number')
    branch = (row.get('branch') if settled else '') or _pick_branch(sid, repo, title)
    if branch != row.get('branch'):
        # Stored right away, so a retry after a failed push lands on the same branch.
        st().update(sid, full_name, branch=branch)
    pushed_sha, pushed_now = push(repo, branch)
    pr = ensure_pr(repo, branch, title, pr_body(info, report, sid))
    changes = {
        'branch': branch,
        'head_sha': pushed_sha,
        'exec': 'done',
        'stuck_reason': '',
        'pr_number': int(pr.get('number') or 0),
        'pr_url': pr.get('html_url') or '',
        'pr_node_id': pr.get('node_id') or '',
        'merge_block': report.get('merge_block') or [],
        'gate': {name: report.get(name) for name in ('diff_lines', 'too_big', 'skipped')},
        'integ': 'pr_open',
    }
    if pushed_sha != row.get('head_sha') or row.get('ci') in ('none', ''):
        changes.update(ci='pending', pushed_at=time.time(), rerun_used=0)
    row = st().update(sid, full_name, **changes)
    row['_pushed_now'] = pushed_now
    return row


# ---- Fix rounds --------------------------------------------------------------------------------
_FIX_STEPS = (
    'Làm đúng thứ tự: 1) tái hiện ĐÚNG lỗi này ở máy, trong thư mục làm việc của repo (chạy lại'
    ' đúng lệnh đã đỏ); 2) tìm nguyên nhân gốc rồi sửa; 3) chạy lại đúng lệnh đó cho xanh. KHÔNG'
    ' bỏ qua, xoá hay nới test, không sửa workflow CI để cho xanh. Nếu lỗi không do thay đổi của'
    ' nhánh này thì nói rõ vì sao và dừng. Naota tự kiểm tra và đẩy lên sau lượt này.'
)


async def _open_turn(sid: str, prompt: str) -> bool:
    """Start the chat's next turn with `prompt`; False when no turn could be started."""
    if _start_turn is None:
        return False
    try:
        return bool(await _start_turn(sid, prompt))
    except Exception:
        return False


async def request_fix(row: Dict[str, Any], why: str, details: str, key: str) -> bool:
    """Have the chat's engine fix something in the chat's next turn. Rounds are counted; past the
    limit the row is marked stuck."""
    sid, full_name = row['sid'], row['full_name']
    if not st().mark_step(f'fix:{key}'):
        return False
    round_no = int(row.get('fix_rounds') or 0) + 1
    if round_no > MAX_FIX_ROUNDS:
        reason = _tr(
            f'Đã sửa {MAX_FIX_ROUNDS} vòng mà vẫn đỏ: {why}',
            f'Still red after {MAX_FIX_ROUNDS} fix rounds: {why}',
        )
        # Note the commit it got stuck on: a later green tick on that SAME commit must not lift it
        # (the cross review can use up the rounds on a commit whose CI is green).
        gate = {**(row.get('gate') or {}), 'stuck_head': row.get('head_sha') or ''}
        st().update(sid, full_name, exec='stuck', stuck_reason=reason, gate=gate)
        await _post(
            sid, f'**{full_name}**: {reason}{_pr_link_line(row)}', False, once=f'stuck:{key}'
        )
        return False
    st().update(sid, full_name, fix_rounds=round_no, exec='running')
    pr_part = f", PR #{row['pr_number']}" if row.get('pr_number') else ''
    header = f'{FIX_MARKER} {why} (vòng sửa {round_no}/{MAX_FIX_ROUNDS}, repo {full_name}{pr_part})'
    started = await _open_turn(sid, '\n'.join([header, details, '', _FIX_STEPS]))
    if not started:
        reason = _tr(
            'Cần một lượt chat để sửa nhưng chưa mở được lượt tự động (máy chủ vừa khởi động lại?).'
            ' Nhắn "sửa tiếp" để Naota làm.',
            'A fix turn is needed but could not start on its own (did the server restart?).'
            ' Send "keep fixing" and Naota takes it from there.',
        )
        st().update(sid, full_name, exec='stuck', stuck_reason=reason)
        await _post(
            sid, f'**{full_name}**: {why}\n\n{details}\n\n{reason}', False, once=f'nofix:{key}'
        )
    return started


# ---- After each turn -----------------------------------------------------------------------------
async def after_turn(sid: str, brain: str, user_message: str = '') -> List[Dict[str, Any]]:
    """Runs after each saved web turn. Costs one registry read when the chat has no GitHub repo."""
    try:
        attached = await asyncio.to_thread(github_repos.session_repos, sid, brain)
    except Exception:
        return []
    attached = [repo for repo in attached if repo.get('worktree')]
    if not attached:
        return []
    # A turn the person started (not a fix round) is a new instruction: the round count resets.
    if user_message and not str(user_message).lstrip().startswith(FIX_MARKER):
        for repo in attached:
            if st().get(sid, repo['full_name']):
                st().update(sid, repo['full_name'], fix_rounds=0)
    reports = []
    for repo in attached:
        slot = _ship_key(sid, repo['full_name'])
        if slot in _PUSHES_IN_FLIGHT:
            continue  # a push retry for this repo is running; it will see this turn's state
        _PUSHES_IN_FLIGHT.add(slot)
        try:
            reports.append(await _handle_repo_turn(sid, brain, repo, user_message))
        except Exception as e:  # noqa: BLE001 - one broken repo must not hold up the rest
            await _post(sid, f"**{repo['full_name']}**: {e}", False)
        finally:
            _PUSHES_IN_FLIGHT.discard(slot)
    return [report for report in reports if report]


def _ship_key(sid: str, full_name: str) -> str:
    return f"{sid}:{str(full_name or '').lower()}"


def ship_failed(row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The retry owed for a push or PR that failed after a green gate; {} when none is owed."""
    gate = (row or {}).get('gate') or {}
    return dict(gate.get('ship_failed') or {})


def _gate_before_ship(
    sid: str, brain: str, repo: Dict[str, Any], retry: bool = False
) -> Optional[Dict[str, Any]]:
    """This turn's gate. With `retry` a failed push is owed, so an unchanged worktree does not mean
    "nothing to do" (it used to: the gate remembered the state and every later turn skipped it, so
    the push never happened again)."""
    if retry:
        # The commit made before the failed push changed the fingerprint; the plain gate would
        # rerun every check on code that already passed them.
        try:
            state = fingerprint(repo['worktree'])
        except github_repos.RepoError:
            return None
        cached = _green_reports.get(_ship_key(sid, repo['full_name']))
        if cached and cached[0] == state:
            with _gate_lock:
                _last_gate[f"{sid}:{repo.get('full_name')}"] = state
            return cached[1]
    report = gate_repo(sid, brain, repo)
    if report is None and retry:
        report = gate_repo(sid, brain, repo, force=True)
    if report and report.get('ok'):
        _keep_green_report(sid, repo, report)
    return report


def _keep_green_report(sid: str, repo: Dict[str, Any], report: Dict[str, Any]) -> None:
    try:
        state = fingerprint(repo['worktree'])
    except github_repos.RepoError:
        return
    _green_reports[_ship_key(sid, repo['full_name'])] = (state, report)


def _note_ship_failure(sid: str, fn: str, reason: str, kind: str) -> Dict[str, Any]:
    row = st().get(sid, fn) or {}
    gate = dict(row.get('gate') or {})
    earlier = dict(gate.get('ship_failed') or {})
    attempts = int(earlier.get('tries') or 0) + 1
    now = time.time()
    wait = SHIP_RETRY_S[min(attempts, len(SHIP_RETRY_S)) - 1]
    gate['ship_failed'] = {
        'kind': kind,
        'tries': attempts,
        'at': now,
        'next_at': now + wait,
        'task': earlier.get('task') or str(_chat_info(sid).get('task') or '')[:2000],
    }
    return st().update(sid, fn, exec='stuck', stuck_reason=reason, gate=gate)


def _without_ship_failure(row: Dict[str, Any]) -> Dict[str, Any]:
    gate = dict(row.get('gate') or {})
    gate.pop('ship_failed', None)
    return gate


async def _nothing_to_push(sid, row, full_name, owed, user_message) -> None:
    """The worktree matches what GitHub has. Clears an owed retry and closes a review round that
    changed nothing."""
    if owed:
        # GitHub has this commit already (pushed by other means): nothing is owed any more.
        st().update(
            sid,
            full_name,
            gate=_without_ship_failure(row),
            exec='done' if row.get('head_sha') else 'idle',
            stuck_reason='',
        )
    # A review round with no change means the author weighed the findings and rejected them
    # (spec 10). The reasons are in the chat, and the findings stop holding the merge.
    review_open = (row.get('gate') or {}).get('review_open')
    if not (row and _turn_is_review(user_message) and review_open):
        return
    gate = dict(row.get('gate') or {})
    gate['review_dismissed'] = gate.pop('review_open')
    st().update(sid, full_name, gate=gate, exec='done')
    await _post(
        sid,
        _tr(
            f'**{full_name}**: tác giả bác bỏ các phát hiện của review chéo (lý do ở trên), không'
            ' sửa gì.',
            f'**{full_name}**: the author rejected the cross-review findings (reasons above) and'
            ' changed nothing.',
        ),
        True,
        once=f"dismiss:{sid}:{full_name}:{row.get('head_sha')}",
    )


async def _handle_repo_turn(
    sid: str, brain: str, repo: Dict[str, Any], user_message: str = '', retry: bool = False
) -> Optional[Dict[str, Any]]:
    full_name = repo['full_name']
    row = st().get(sid, full_name) or {}
    owed = bool(ship_failed(row))
    if not await asyncio.to_thread(_has_unpushed, repo, row):
        await _nothing_to_push(sid, row, full_name, owed, user_message)
        return None
    st().ensure(sid, full_name, brain=brain, worktree=repo['worktree'])
    st().update(sid, full_name, exec='running', stuck_reason='')
    report = await asyncio.to_thread(_gate_before_ship, sid, brain, repo, retry or owed)
    if report is None:
        if owed:
            # Nothing ran (another gate holds the repo): keep showing the failure, never a quiet "idle".
            st().update(sid, full_name, exec='stuck', stuck_reason=row.get('stuck_reason') or '')
        else:
            st().update(sid, full_name, exec='done' if row.get('head_sha') else 'idle')
        return None
    if report['ok']:
        return await _ship_and_report(sid, brain, repo, report, owed)
    row = st().get(sid, full_name) or {}
    if owed:
        # Red now: nothing is owed to GitHub until the code is fixed, so the watcher stops retrying.
        row = st().update(sid, full_name, gate=_without_ship_failure(row))
    head = await asyncio.to_thread(_head_of, repo['worktree'])
    if report['secrets']:
        why = _tr(
            'Diff có thứ giống thông tin bí mật, chưa commit',
            'The diff looks like it has a secret, not committed',
        )
    else:
        why = _tr('Kiểm tra ở máy đỏ trước khi đẩy lên', 'Local checks failed before push')
    summary = github_gate.summary(report)
    await asyncio.to_thread(learn_from_gate, brain, full_name, report)
    await _post(sid, f'**{full_name}**\n{summary}', False)
    fix_key = f'{sid}:{full_name}:gate:{head}:{_short_fingerprint(repo)}'
    if not await request_fix(row, why, summary + _failed_output(report), fix_key):
        # No fix turn started: request_fix marked the row stuck already, or this exact state went
        # out for a fix before and the turn changed nothing. Nobody works on it either way, so it
        # must not stay "running" (the chat icon pulsed orange forever beside a merged repo).
        if (st().get(sid, full_name) or {}).get('exec') == 'running':
            st().update(sid, full_name, exec='stuck', stuck_reason=why)
    return report


async def _ship_and_report(
    sid: str, brain: str, repo: Dict[str, Any], report: Dict[str, Any], owed: bool
) -> Dict[str, Any]:
    """Green gate: push, open the PR and tell the chat. A failure is stored and retried, not lost."""
    full_name = repo['full_name']
    try:
        if not repo.get('can_push', True):
            raise PushError(_no_write_message(full_name), 'perm')
        row = await asyncio.to_thread(ship, sid, brain, repo, report)
    except (github_repos.RepoError, GitHubError) as e:
        kind = fail_kind(e)
        if isinstance(e, PushError) or kind != 'auth':
            reason = str(e)
        else:
            reason = auth_message()
        # ship() may have committed before the push broke: remember the green gate for that state,
        # so the retry pushes straight away instead of running every check again.
        await asyncio.to_thread(_keep_green_report, sid, repo, report)
        await asyncio.to_thread(_note_ship_failure, sid, full_name, reason, kind)
        head = await asyncio.to_thread(_head_of, repo['worktree'])
        # One message per commit and kind of failure; the watcher's retries stay quiet.
        await _post(
            sid,
            f'**{full_name}**: {reason}',
            False,
            once=f'shipfail:{sid}:{full_name}:{head}:{kind}',
        )
        return report
    if not (row.get('_pushed_now') or owed):
        return report
    lead = _tr('Đã đẩy lại được. ', 'Pushed after all. ') if owed else ''
    where = f"`{row['branch']}`, PR #{row['pr_number']}: {row['pr_url']}"
    status = _tr(
        f'{lead}Đã đẩy lên nhánh {where}\nĐang chờ CI.',
        f'{lead}Pushed to {where}\nWaiting for CI.',
    )
    summary = github_gate.summary(report)
    body = f'**{full_name}**\n{summary}\n{status}' if summary else f'**{full_name}**\n{status}'
    await _post(sid, body, True, once=f"pushed:{sid}:{full_name}:{row['head_sha']}")
    return report


async def retry_ship(sid: str, full_name: str, by_person: bool = False) -> Dict[str, Any]:
    """Push again a commit whose push or PR failed. With `by_person` (the "Push again" button) a
    persisting failure is raised as well, so the panel can show the reason."""

    def refuse(vi: str, en: str) -> None:
        raise github_repos.RepoError(_tr(vi, en))

    row = st().get(sid, full_name)
    if not row:
        refuse(
            'Cuộc này chưa có việc GitHub nào cho repository đó.',
            'This chat has no GitHub work for that repository.',
        )
    name = row['full_name']
    slot = _ship_key(sid, name)
    if slot in _PUSHES_IN_FLIGHT:
        if by_person:
            refuse(
                'Naota đang đẩy repository này rồi, chờ chút.',
                'Naota is pushing this repository already.',
            )
        return row
    if not await asyncio.to_thread(github_repos.token):
        if by_person:
            raise github_repos.RepoError(auth_message())
        return row
    brain = row.get('brain') or ''
    attached = await asyncio.to_thread(github_repos.session_repos, sid, brain)
    wanted = name.lower()
    repo = next(
        (r for r in attached if r.get('worktree') and r['full_name'].lower() == wanted), None
    )
    if repo is None:
        if by_person:
            refuse(
                'Repository này không còn gắn với cuộc trò chuyện.',
                'This repository is no longer attached to the chat.',
            )
        return row
    _PUSHES_IN_FLIGHT.add(slot)
    try:
        await _handle_repo_turn(sid, brain, repo, retry=True)
    finally:
        _PUSHES_IN_FLIGHT.discard(slot)
    row = st().get(sid, name) or row
    if by_person and ship_failed(row):
        raise github_repos.RepoError(
            row.get('stuck_reason') or _tr('Vẫn chưa đẩy được.', 'Still not pushed.')
        )
    return row


async def retry_due(force: bool = False) -> int:
    """Retry failed pushes whose wait has passed. `force` (GitHub just reconnected) retries all."""
    pending = await asyncio.to_thread(st().ship_pending)
    if not pending or not await asyncio.to_thread(github_repos.token):
        return 0
    now = time.time()
    retried = 0
    for row in pending:
        owed = ship_failed(row)
        waiting = float(owed.get('next_at') or 0) > now
        gave_up = int(owed.get('tries') or 0) >= SHIP_RETRY_MAX
        if not force and (waiting or gave_up):
            continue
        try:
            await retry_ship(row['sid'], row['full_name'])
            retried += 1
        except Exception as e:  # noqa: BLE001 - one row must not block the others
            print(f"[github retry] {row.get('full_name')}: {type(e).__name__}: {e}")
    return retried


def on_connected() -> None:
    """GitHub got connected again (token, backup token or sign-in): push whatever failed for lack
    of it, right now."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    job = loop.create_task(retry_due(force=True))
    _BG_TASKS.add(job)
    job.add_done_callback(_BG_TASKS.discard)


def _short_fingerprint(repo: Dict[str, Any]) -> str:
    try:
        return fingerprint(repo['worktree'])[:12]
    except Exception:
        return str(time.time())


def _failed_output(report: Dict[str, Any]) -> str:
    blocks = [
        f"\nLệnh đỏ: `{failed['run']}`\n```\n{_scrub(failed.get('output') or '')[-LOG_TAIL:]}\n```"
        for failed in report.get('failed') or []
    ]
    return ''.join(blocks)


def _scrub(text: str) -> str:
    """Remove tokens and other secrets from text bound for a chat or a model."""
    try:
        import secret_redact

        return secret_redact.redact_secrets(github_repos._redact(text))
    except Exception:
        return text


# ---- CI (section 9) ------------------------------------------------------------------------------
_RED_CONCLUSIONS = {'failure', 'timed_out', 'action_required', 'startup_failure'}
_PASS_CONCLUSIONS = {'success', 'neutral'}
_STATUS_CONCLUSION = {'success': 'success', 'failure': 'failure', 'error': 'failure'}


def _from_check_run(run: Dict[str, Any]) -> Dict[str, Any]:
    on_actions = (run.get('app') or {}).get('slug') == 'github-actions'
    return {
        'name': run.get('name') or '',
        'status': run.get('status') or '',
        'conclusion': run.get('conclusion') or '',
        'url': run.get('html_url') or run.get('details_url') or '',
        'job_id': int(run.get('id') or 0) if on_actions else 0,
    }


def _from_commit_status(status: Dict[str, Any]) -> Dict[str, Any]:
    state = status.get('state') or ''
    return {
        'name': status.get('context') or '',
        'status': 'in_progress' if state == 'pending' else 'completed',
        'conclusion': _STATUS_CONCLUSION.get(state, ''),
        'url': status.get('target_url') or '',
        'job_id': 0,
    }


def normalize_runs(
    runs: List[Dict[str, Any]], statuses: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Check runs and commit statuses as one list of {name, status, conclusion, url, job_id}."""
    # A check shows up once per rerun: the last entry for each name wins.
    latest: Dict[str, Dict[str, Any]] = {}
    merged = [_from_check_run(r) for r in runs] + [_from_commit_status(s) for s in statuses]
    for item in merged:
        latest[item['name']] = item
    return list(latest.values())


def aggregate(items: List[Dict[str, Any]], required: Optional[List[str]]) -> str:
    """CI verdict for ONE commit: none, running, red, cancelled, no_ci or green (spec 9.2-9.3)."""
    if required:
        by_name = {item['name']: item for item in items}
        placeholder = {'status': 'queued', 'conclusion': ''}
        items = [by_name.get(name) or {'name': name, **placeholder} for name in required]
    if not items:
        return 'none'
    conclusions = [item['conclusion'] for item in items]
    if any(item['status'] != 'completed' for item in items):
        return 'running'
    if any(c in _RED_CONCLUSIONS for c in conclusions):
        return 'red'
    if 'cancelled' in conclusions:
        return 'cancelled'
    if any(c in _PASS_CONCLUSIONS for c in conclusions):
        return 'green'
    return 'no_ci'  # all skipped: nothing really checked this commit


_RUNNER_TROUBLE = re.compile(
    r'(runner has received a shutdown signal|lost communication with the server|'
    r'The operation was canceled|ECONNRESET|ETIMEDOUT|rate limit|503 Service Unavailable|'
    r'Could not resolve host|No space left on device|exit code 143)',
    re.I,
)


def _read_ci(row: Dict[str, Any]) -> Dict[str, Any]:
    """Ask GitHub about a row: its PR, the checks of the PR's CURRENT head, the required checks."""
    api = github_repos.client()
    full_name = row['full_name']
    pr = api.pull(full_name, row['pr_number']) if row.get('pr_number') else {}
    head = (pr.get('head') or {}).get('sha') or row['head_sha']
    runs = api.check_runs(full_name, head)
    try:
        statuses = api.statuses(full_name, head)
    except GitHubError:
        statuses = []
    return {
        'pr': pr,
        'head': head,
        'items': normalize_runs(runs, statuses),
        'required': api.required_checks(full_name, row.get('base_branch') or 'main'),
    }


# Why a red job came without a log. The fix turn used to receive just a link, and the engine hunted
# for a bug in code that builds fine (a private repo whose job never produced a log).
NO_LOG_DENIED = (
    'GitHub từ chối cho đọc log của job này (GitHub {status}): token GitHub của Naota thiếu quyền'
    ' Actions (Read). Người dùng cấp thêm ở thẻ GitHub trên trang Kết nối. Không có log thì đừng'
    ' đoán lỗi trong code.'
)
NO_LOG_NEVER_RAN = (
    'GitHub không có log cho job này: job gần như chắc chưa hề chạy (repo private hết phút GitHub'
    ' Actions, chạm hạn mức chi tiêu, hoặc máy chạy CI lỗi). Nếu đúng commit này chạy xanh ở máy'
    ' thì lỗi không nằm ở code: nói rõ vậy, không sửa gì, và chỉ người dùng mở link job để đọc'
    ' dòng lỗi.'
)
NO_LOG_UNREACHABLE = 'Không tải được log của job này ({error}).'


def _job_log(api, full_name: str, job_id: int) -> Tuple[str, str, bool]:
    """(log, note, never_ran) for one Actions job."""
    try:
        log = api.job_log(full_name, job_id, strict=True)
    except GitHubError as e:
        if e.status in (401, 403):
            return '', NO_LOG_DENIED.format(status=e.status), False
        if e.status in (404, 410):
            return '', NO_LOG_NEVER_RAN, True
        return '', NO_LOG_UNREACHABLE.format(error=e), False
    if log.strip():
        return log, '', False
    return log, NO_LOG_NEVER_RAN, True


def _collect_failure_logs(row: Dict[str, Any], failed: List[Dict[str, Any]]) -> Tuple[str, bool]:
    """Logs of the failed jobs for the fix turn, and whether every Actions job among them left no
    log at all (so it never ran, worth one rerun like a runner failure). When GitHub refuses or
    cannot send a log, the reason is given instead."""
    api = github_repos.client()
    sections = []
    jobs = silent = 0
    for check in failed[:3]:
        log, note = '', ''
        if check.get('job_id'):
            jobs += 1
            log, note, never_ran = _job_log(api, row['full_name'], check['job_id'])
            silent += 1 if never_ran else 0
        section = f"Kiểm tra đỏ: {check['name']} ({check.get('url') or ''})"
        tail = _scrub(log)[-LOG_TAIL:] if log.strip() else ''
        if tail:
            section += f'\n```\n{tail}\n```'
        if note:
            section += f'\n{note}'
        sections.append(section)
    return '\n\n'.join(sections), jobs > 0 and silent == jobs


def _base_fails_same(row: Dict[str, Any], failed_names: List[str]) -> bool:
    """Do the same checks fail on the base branch's head too? Then it is not this chat's
    failure (spec 9.3)."""
    try:
        api = github_repos.client()
        base_sha = api.branch_sha(row['full_name'], row.get('base_branch') or 'main')
        if not base_sha:
            return False
        base_items = normalize_runs(api.check_runs(row['full_name'], base_sha), [])
        red_on_base = {i['name'] for i in base_items if i['conclusion'] in _RED_CONCLUSIONS}
        return bool(failed_names) and set(failed_names) <= red_on_base
    except Exception:
        return False


async def _stuck_with(row: Dict[str, Any], reason: str, tag: str, **fields) -> Dict[str, Any]:
    """Mark the row stuck for `reason`, say it once under `tag`, and return the fresh row."""
    sid, full_name = row['sid'], row['full_name']
    st().update(sid, full_name, exec='stuck', stuck_reason=reason, **fields)
    await _post(
        sid,
        f'**{full_name}**: {reason}{_pr_link_line(row)}',
        False,
        once=f'{tag}:{sid}:{full_name}:{row["head_sha"]}',
    )
    return st().get(sid, full_name) or row


async def check_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """One watcher pass over one row; returns the row as it is afterwards."""
    sid, full_name = row['sid'], row['full_name']
    if row.get('integ') == 'merged':
        if row.get('post_merge') == 'pending':
            return await check_post_merge(row)
        return row
    try:
        snap = await asyncio.to_thread(_read_ci, row)
    except (GitHubError, github_repos.RepoError):
        return row  # GitHub unreachable or disconnected: leave everything for the next tick
    pr = snap['pr'] or {}
    # The PR first: merged or closed by somebody outside Naota.
    if pr.get('merged'):
        return await on_merged(row, pr)
    if pr and pr.get('state') == 'closed':
        reason = _tr('PR đã bị đóng mà không merge.', 'The PR was closed without merging.')
        st().update(sid, full_name, exec='stuck', stuck_reason=reason, integ='no_pr', ci='none')
        await _post(
            sid,
            f'**{full_name}**: {reason}{_pr_link_line(row)}',
            False,
            once=f"closed:{sid}:{full_name}:{row['pr_number']}",
        )
        return st().get(sid, full_name) or row
    if snap['head'] != row['head_sha']:
        # A newer commit took the place of the recorded one; CI results belong to it alone (9.3).
        row = st().update(
            sid,
            full_name,
            head_sha=snap['head'],
            ci='pending',
            pushed_at=time.time(),
            rerun_used=0,
            integ='pr_open',
        )
    st().save_checks(full_name, row['head_sha'], snap['items'])
    verdict = aggregate(snap['items'], snap['required'])
    summary = [
        {'name': i['name'], 'conclusion': i['conclusion'] or i['status'], 'url': i['url']}
        for i in snap['items']
    ]
    waited = time.time() - float(row.get('pushed_at') or time.time())
    if verdict == 'none':
        if waited > NO_CI_GRACE_S:
            row = st().update(sid, full_name, ci='no_ci', checks_summary=summary)
            await on_no_ci(row, pr)
        return st().get(sid, full_name) or row
    if verdict == 'running':
        if waited <= CI_WAIT_S:
            st().update(sid, full_name, ci='running', checks_summary=summary)
            return st().get(sid, full_name) or row
        reason = _tr('CI chạy quá 60 phút chưa xong.', 'CI has run for over 60 minutes.')
        return await _stuck_with(row, reason, 'slow', ci='running', checks_summary=summary)
    if verdict == 'red':
        return await on_red(st().update(sid, full_name, ci='red', checks_summary=summary), snap)
    if verdict == 'cancelled':
        reason = _tr('CI bị huỷ (không phải xanh).', 'CI was cancelled (not green).')
        return await _stuck_with(row, reason, 'cancel', ci='cancelled', checks_summary=summary)
    if verdict == 'no_ci':
        row = st().update(sid, full_name, ci='no_ci', checks_summary=summary)
        await on_no_ci(row, pr)
        return st().get(sid, full_name) or row
    # Green from here on.
    red_before = [
        c for c in row.get('checks_summary') or [] if c.get('conclusion') in _RED_CONCLUSIONS
    ]
    stuck_here = (row.get('gate') or {}).get('stuck_head') == row['head_sha']
    if row.get('exec') == 'stuck' and stuck_here:
        # Stuck on this very commit (rounds used up): green CI does not lift it; a new commit or a
        # person does.
        st().update(sid, full_name, ci='green', checks_summary=summary)
        return st().get(sid, full_name) or row
    row = st().update(
        sid, full_name, ci='green', checks_summary=summary, exec='done', stuck_reason=''
    )
    if int(row.get('fix_rounds') or 0) > 0:
        await asyncio.to_thread(learn_from_fix, row, red_before)
    return await on_green(row, pr)


async def _rerun_runner_failures(row: Dict[str, Any], failed: List[Dict[str, Any]]) -> bool:
    """Rerun the failed Actions jobs once for this head. True when the rerun was started."""
    sid, full_name = row['sid'], row['full_name']
    if not st().mark_step(f"rerun:{sid}:{full_name}:{row['head_sha']}"):
        return False
    try:
        api = github_repos.client()
        for check in failed:
            if check.get('job_id'):
                await asyncio.to_thread(api.rerun_job, full_name, check['job_id'])
        st().update(sid, full_name, rerun_used=1, ci='running', pushed_at=time.time())
        await _post(
            sid,
            _tr(
                f'**{full_name}**: CI đỏ vì lỗi máy chạy CI, chạy lại một lần.',
                f'**{full_name}**: CI failed on the runner, rerunning once.',
            ),
            True,
        )
        return True
    except (GitHubError, github_repos.RepoError):
        return False


async def on_red(row: Dict[str, Any], snap: Dict[str, Any]) -> Dict[str, Any]:
    sid, full_name = row['sid'], row['full_name']
    failed = [i for i in snap['items'] if i['conclusion'] in _RED_CONCLUSIONS]
    required = snap.get('required')
    if required:
        failed = [i for i in failed if i['name'] in required] or failed
    names = [i['name'] for i in failed]
    listed = ', '.join(names)
    logs, never_ran = await asyncio.to_thread(_collect_failure_logs, row, failed)
    if await asyncio.to_thread(_base_fails_same, row, names):
        base = row.get('base_branch')
        reason = _tr(
            f'CI đỏ ({listed}) nhưng nhánh {base} cũng đỏ đúng các kiểm tra đó: không phải lỗi của'
            ' thay đổi này. Naota không sửa lan ra ngoài phạm vi.',
            f"CI is red ({listed}) but {base} fails the same checks: not this change's fault."
            ' Naota does not widen the job to fix it.',
        )
        return await _stuck_with(row, reason, 'basered')
    # A single rerun, only when it looks like the runner rather than the code (spec 9.3). A job
    # with no log at all never ran (minutes, spending limit, runner) and is treated the same.
    looks_like_runner = never_ran or _RUNNER_TROUBLE.search(logs or '')
    has_jobs = any(i.get('job_id') for i in failed)
    if not row.get('rerun_used') and looks_like_runner and has_jobs:
        if await _rerun_runner_failures(row, failed):
            return st().get(sid, full_name) or row
    why = _tr(f"CI đỏ: {listed or '?'}", f"CI failed: {listed or '?'}")
    # A rerun a person asked for (`rerun_ci`) that fails again is a new result on the same commit:
    # it gets its own notice and fix round rather than hitting the first red's step keys.
    reruns = int((row.get('gate') or {}).get('reruns') or 0)
    tag = f"{row['head_sha']}:rerun{reruns}" if reruns else row['head_sha']
    await _post(
        sid,
        f'**{full_name}**: {why}{_pr_link_line(row)}',
        False,
        once=f'red:{sid}:{full_name}:{tag}',
    )
    await request_fix(row, why, logs, f'{sid}:{full_name}:ci:{tag}')
    return st().get(sid, full_name) or row


def _why_not_merge(row: Dict[str, Any], pr: Dict[str, Any]) -> List[str]:
    """Reasons Naota must not merge this PR by itself right now (spec 11.1); empty means it may."""
    reasons = []
    settings = github_repos.find(row.get('brain') or '', row['full_name']) or {}
    if not github_repos.auto_merge_on(settings):
        reasons.append(
            _tr('tự merge đang tắt cho repository này', 'auto-merge is off for this repository')
        )
    if row.get('merge_block'):
        what = ', '.join(f"{b['path']} ({b['kind']})" for b in row['merge_block'][:5])
        reasons.append(
            _tr(f'thay đổi cần người xem: {what}', f'changes a person must look at: {what}')
        )
    if row.get('ci') != 'green':
        reasons.append(_tr('chưa có CI xanh trên commit này', 'no green CI on this commit'))
    still_open = len(open_findings(row))
    if still_open:
        reasons.append(
            _tr(
                f'review chéo còn {still_open} phát hiện mở',
                f'cross review has {still_open} open findings',
            )
        )
    if pr.get('mergeable_state') == 'blocked':
        reasons.append(
            _tr(
                'repository còn điều kiện chưa đạt (cần người duyệt hoặc kiểm tra bắt buộc)',
                'the repository still requires something (a review or a required check)',
            )
        )
    return reasons


_REPO_MERGE_LOCKS: Dict[str, asyncio.Lock] = {}


async def merge_now(
    row: Dict[str, Any], pr: Dict[str, Any], by_person: bool = False
) -> Dict[str, Any]:
    """Merge the PR at exactly the head CI was green on, one merge per repo at a time (spec 11.1)."""
    sid, full_name, head = row['sid'], row['full_name'], row['head_sha']
    async with _REPO_MERGE_LOCKS.setdefault(full_name.lower(), asyncio.Lock()):
        # Automatic merges try once per head; a person pressing Merge again is a fresh decision.
        step = f'merge:{full_name}:{head}'
        if by_person:
            step += f':person:{time.time_ns()}'
        if not st().mark_step(step):
            return st().get(sid, full_name) or row
        api = github_repos.client()
        # Read again right before merging: the base may have moved since the tick that saw green.
        try:
            fresh = await asyncio.to_thread(api.pull, full_name, row['pr_number'])
        except GitHubError:
            fresh = pr
        if (fresh.get('head') or {}).get('sha') not in (None, '', head):
            st().update(
                sid,
                full_name,
                head_sha=fresh['head']['sha'],
                ci='pending',
                pushed_at=time.time(),
                integ='pr_open',
            )
            return st().get(sid, full_name) or row
        if fresh.get('mergeable') is False:
            return await _handle_conflict(row)
        if by_person and fresh.get('draft') and row.get('pr_node_id'):
            # Naota opens drafts and flips them to ready only on green CI (on_green). Without CI a
            # person's Merge on this head is that go-ahead; GitHub refuses to merge a draft.
            try:
                await asyncio.to_thread(api.mark_ready, full_name, row['pr_node_id'])
            except (GitHubError, github_repos.RepoError):
                pass
        settings = github_repos.find(row.get('brain') or '', full_name) or {}
        last_error = ''
        for method in settings.get('merge_methods') or ['squash', 'merge', 'rebase']:
            try:
                merged = await asyncio.to_thread(
                    api.merge_pull, full_name, row['pr_number'], head, method
                )
            except GitHubError as e:
                last_error = e.message
                if e.status == 405 and 'not allowed' in e.message.lower():
                    continue
                if e.status == 409:  # the head moved underneath: the next tick follows it
                    st().update(
                        sid, full_name, ci='pending', pushed_at=time.time(), integ='pr_open'
                    )
                    return st().get(sid, full_name) or row
                break
            return await _after_merge(row, method, (merged or {}).get('sha') or '', by_person)
        reason = _tr(f'Merge không được: {last_error}', f'Merge failed: {last_error}')
        st().update(sid, full_name, integ='merge_failed', stuck_reason=reason)
        await _post(
            sid,
            f'**{full_name}**: {reason}{_pr_link_line(row)}',
            False,
            once=f'mergefail:{sid}:{full_name}:{head}',
        )
        return st().get(sid, full_name) or row


async def _after_merge(row: Dict[str, Any], method: str, sha: str, by_person: bool):
    sid, full_name = row['sid'], row['full_name']
    row = st().update(
        sid,
        full_name,
        integ='merged',
        merged_sha=sha,
        post_merge='pending',
        pushed_at=time.time(),
        exec='done',
        stuck_reason='',
    )
    _log_metric(row, 'merged')
    if by_person:
        who = _tr('Đã merge', 'Merged')
    else:
        who = _tr('Đã tự merge', 'Auto-merged')
    pr_ref = f"PR #{row['pr_number']} ({method})"
    base = row.get('base_branch')
    await _post(
        sid,
        _tr(
            f'**{full_name}**: {who} {pr_ref}. Đang chờ kiểm tra trên nhánh {base}.'
            f'{_pr_link_line(row)}',
            f'**{full_name}**: {who} {pr_ref}. Waiting for the checks on {base}.'
            f'{_pr_link_line(row)}',
        ),
        True,
        once=f"merged:{sid}:{full_name}:{row['pr_number']}",
    )
    await asyncio.to_thread(_restart_branch, row)
    return row


def _prefetch_base(row: Dict[str, Any]) -> str:
    """Prepare the worktree so `git merge origin/<base>` works WITHOUT a credential. Returns "" when
    ready, else the reason it is not.

    The engine resolving the conflict has no token in its shell (see github_repos), and the clone
    is partial, so on a private repo it can neither fetch the base nor let git pull in, mid-merge,
    the file contents the merge reads. Naota does both here with its own token:
      1. fetch the base branch;
      2. pull in every file content that differs between each merge base and either side.
         `git diff --shortstat` reads both versions of each changed path, and git fetches the
         missing ones in a batch. That covers everything the merge reads (base, ours, theirs,
         rename candidates) and writes into the worktree.
    Only objects arrive; the worktree and index stay as they were."""
    tree = row.get('worktree') or ''
    if not tree:
        return ''
    branch = row.get('base_branch') or 'main'
    remote_ref = f'origin/{branch}'
    # `git merge` wants a committer before anything else. A worktree from before clones got their
    # own identity would stop the engine right there on a machine without one.
    github_repos.ensure_identity(tree)
    try:
        github_repos.git(
            ['fetch', 'origin', f'+refs/heads/{branch}:refs/remotes/{remote_ref}'],
            tree,
            auth=True,
            timeout=300,
        )
        # Normally one merge base; unrelated histories have none and need nothing.
        bases = github_repos.git(['merge-base', '--all', 'HEAD', remote_ref], tree, check=False)
        diff_flags = ['diff', '--shortstat', '--no-renames', '--no-ext-diff', '--no-textconv']
        for merge_base in bases.stdout.split():
            for side in ('HEAD', remote_ref):
                github_repos.git(diff_flags + [merge_base, side], tree, **github_repos.CHECKOUT)
    except github_repos.RepoError as e:
        return str(e)
    return ''


async def _handle_conflict(row: Dict[str, Any]) -> Dict[str, Any]:
    sid, full_name = row['sid'], row['full_name']
    key = f"{sid}:{full_name}:conflict:{row['head_sha']}"
    reason = _tr(
        'PR bị xung đột với nhánh chính, cần làm lại.', 'The PR conflicts with the base branch.'
    )
    if not st().step_done(f'fix:{key}'):
        problem = await asyncio.to_thread(_prefetch_base, row)
        if problem:
            # No fix round, the merge could not work. `integ` stays as it is so the watcher keeps
            # the row and tries the download again next tick ("conflict" would drop it).
            reason += ' ' + _tr(
                f'Naota chưa tải được nhánh chính về để gộp ({problem}), sẽ tự thử lại.',
                f'Naota could not download the base branch to merge it ({problem}) and will try'
                ' again.',
            )
            st().update(sid, full_name, stuck_reason=reason)
            await _post(
                sid,
                f'**{full_name}**: {reason}{_pr_link_line(row)}',
                False,
                once=f"conflict-wait:{sid}:{full_name}:{row['head_sha']}",
            )
            return st().get(sid, full_name) or row
    st().update(sid, full_name, integ='conflict', stuck_reason=reason)
    await _post(
        sid,
        f'**{full_name}**: {reason}{_pr_link_line(row)}',
        False,
        once=f"conflict:{sid}:{full_name}:{row['head_sha']}",
    )
    # A conflict is the chat's job: one fix round merging the base in and resolving it. The engine
    # only merges and is never asked to fetch, as its shell holds no GitHub credential.
    base = row.get('base_branch')
    await request_fix(
        st().get(sid, full_name) or row,
        _tr('PR xung đột với nhánh chính', 'The PR conflicts with the base'),
        f'Naota đã tải sẵn bản mới nhất của nhánh {base} về máy, không cần tải lại. Trong thư mục'
        f' làm việc của {full_name}: `git merge origin/{base}`, giải quyết xung đột giữ đúng ý của'
        ' cả hai bên, chạy lại test. Không rebase, không force push.',
        key,
    )
    return st().get(sid, full_name) or row


def _restart_branch(row: Dict[str, Any]) -> None:
    """After a merge, put the chat's worktree on a fresh branch from the updated base, provided
    nothing is left on the old one. The next job then starts clean instead of piling onto a branch
    whose history was squashed into the base."""
    tree = row.get('worktree') or ''
    try:
        if not tree or github_repos.is_dirty(tree):
            return
        if _head_of(tree) != row.get('head_sha'):
            return
        github_repos.git(['fetch', 'origin'], tree, auth=True, timeout=300)
        stem = github_repos.session_branch(row['sid'])
        number = 2
        while _local_branch_exists(tree, f'{stem}-r{number}'):
            number += 1
        start_point = f"origin/{row.get('base_branch') or 'main'}"
        github_repos.git(
            ['checkout', '-q', '-b', f'{stem}-r{number}', start_point],
            tree,
            **github_repos.CHECKOUT,
        )
    except github_repos.RepoError:
        pass


async def on_green(row: Dict[str, Any], pr: Dict[str, Any]) -> Dict[str, Any]:
    """Green CI on the current head: ready, and merged at once when nothing is in the way (11.1)."""
    sid, full_name = row['sid'], row['full_name']
    mergeable = pr.get('mergeable')
    if mergeable is None:
        return row  # GitHub is still working out mergeability; ask on the next tick
    if mergeable is False or pr.get('mergeable_state') == 'dirty':
        return await _handle_conflict(row)
    behind = pr.get('mergeable_state') == 'behind'
    if behind and st().mark_step(f"update:{full_name}:{row['head_sha']}"):
        # Branch protection wants an up-to-date branch: GitHub merges the base in and CI reruns.
        try:
            await asyncio.to_thread(
                github_repos.client().update_branch, full_name, row['pr_number'], row['head_sha']
            )
            st().update(sid, full_name, ci='pending', pushed_at=time.time(), integ='pr_open')
            base = row.get('base_branch')
            await _post(
                sid,
                _tr(
                    f'**{full_name}**: nhánh cũ hơn {base}, GitHub đang cập nhật nhánh, CI chạy lại.',
                    f'**{full_name}**: the branch is behind {base}; GitHub is updating it and CI'
                    ' runs again.',
                ),
                True,
            )
            return st().get(sid, full_name) or row
        except (GitHubError, github_repos.RepoError):
            pass
    if pr.get('draft') and row.get('pr_node_id'):
        try:
            await asyncio.to_thread(github_repos.client().mark_ready, full_name, row['pr_node_id'])
        except (GitHubError, github_repos.RepoError):
            pass
    row = st().update(sid, full_name, integ='ready')
    if repo_review(row)['on']:
        row = await cross_review(row)
    if (row.get('gate') or {}).get('review_running'):
        return row  # a review is under way (repo switch, or a person asked): merge after it
    blockers = await asyncio.to_thread(_why_not_merge, row, pr)
    if not blockers:
        return await merge_now(row, pr)
    because = '; '.join(blockers)
    await _post(
        sid,
        _tr(
            f"**{full_name}**: CI xanh, PR #{row['pr_number']} sẵn sàng merge. Naota chưa tự merge"
            f' vì {because}.{_pr_link_line(row)}',
            f"**{full_name}**: CI green, PR #{row['pr_number']} is ready to merge. Naota did not"
            f' merge it because {because}.{_pr_link_line(row)}',
        ),
        True,
        once=f"green:{sid}:{full_name}:{row['head_sha']}",
    )
    return row


async def on_no_ci(row: Dict[str, Any], pr: Dict[str, Any]) -> Dict[str, Any]:
    """No check ran on the commit. That is never green: a person merges by hand (spec 17)."""
    sid, full_name = row['sid'], row['full_name']
    if pr.get('mergeable') is False:
        return await on_green(row, pr)  # same wording and state as a conflict
    st().update(sid, full_name, integ='ready')
    await _post(
        sid,
        _tr(
            f'**{full_name}**: repository không có CI cho commit này. Kiểm tra ở máy đã qua; PR'
            f" #{row['pr_number']} chờ người bấm merge, Naota không tự merge khi không có CI."
            f'{_pr_link_line(row)}',
            f"**{full_name}**: no CI ran on this commit. Local checks passed; PR #{row['pr_number']}"
            ' waits for a person to merge, Naota never auto-merges without CI.'
            f'{_pr_link_line(row)}',
        ),
        True,
        once=f"noci:{sid}:{full_name}:{row['head_sha']}",
    )
    return st().get(sid, full_name) or row


async def on_merged(row: Dict[str, Any], pr: Dict[str, Any]) -> Dict[str, Any]:
    """The PR got merged on GitHub, by a person or by Naota on an earlier tick."""
    sid, full_name = row['sid'], row['full_name']
    if row.get('integ') == 'merged':
        return row
    merge_sha = pr.get('merge_commit_sha') or ''
    row = st().update(
        sid,
        full_name,
        integ='merged',
        merged_sha=merge_sha,
        exec='done',
        post_merge='pending' if merge_sha else '',
        pushed_at=time.time(),
        stuck_reason='',
    )
    _log_metric(row, 'merged')
    await _post(
        sid,
        _tr(
            f"**{full_name}**: PR #{row['pr_number']} đã merge.{_pr_link_line(row)}",
            f"**{full_name}**: PR #{row['pr_number']} is merged.{_pr_link_line(row)}",
        ),
        True,
        once=f"merged:{sid}:{full_name}:{row['pr_number']}",
    )
    await asyncio.to_thread(_restart_branch, row)
    if not row.get('post_merge'):
        await maybe_next(sid)
    return row


async def _settle_post_merge(row: Dict[str, Any], outcome: str) -> Dict[str, Any]:
    row = st().update(row['sid'], row['full_name'], post_merge=outcome)
    await maybe_next(row['sid'])
    return row


async def check_post_merge(row: Dict[str, Any]) -> Dict[str, Any]:
    """The checks of the merge commit on the base branch (spec 11.2), which queued jobs wait for."""
    sid, full_name, sha = row['sid'], row['full_name'], row.get('merged_sha') or ''
    if not sha:
        return await _settle_post_merge(row, '')
    try:
        api = github_repos.client()
        runs = await asyncio.to_thread(api.check_runs, full_name, sha)
        try:
            statuses = await asyncio.to_thread(api.statuses, full_name, sha)
        except GitHubError:
            statuses = []
    except (GitHubError, github_repos.RepoError):
        return row
    verdict = aggregate(normalize_runs(runs, statuses), None)
    waited = time.time() - float(row.get('pushed_at') or time.time())
    if verdict in ('none', 'no_ci', 'running'):
        limit = CI_WAIT_S if verdict == 'running' else NO_CI_GRACE_S
        return await _settle_post_merge(row, '') if waited > limit else row
    if verdict not in ('red', 'cancelled'):
        return await _settle_post_merge(row, 'green')
    row = st().update(sid, full_name, post_merge='red')
    base = row.get('base_branch')
    await _post(
        sid,
        _tr(
            f'**{full_name}**: đã merge, nhưng kiểm tra trên nhánh {base} sau merge bị đỏ. Việc kế'
            ' tiếp đang chờ sẽ không chạy cho tới khi nhánh xanh lại.',
            f'**{full_name}**: merged, but the checks on {base} after the merge failed. Waiting'
            ' next jobs will not start until the branch is green again.',
        ),
        False,
        once=f'postred:{sid}:{full_name}:{sha}',
    )
    return row


async def maybe_next(sid: str) -> bool:
    """Start the chat's next queued job once every repo of it is merged and settled (spec 11.2)."""
    rows = st().for_session(sid)

    def settled(r) -> bool:
        return r['integ'] == 'merged' and r.get('post_merge') in ('', 'green')

    if not rows or not all(settled(r) for r in rows):
        return False
    job = st().queue_take(sid)
    if not job:
        return False
    prompt = (
        f'{FIX_MARKER} Việc kế tiếp người dùng đã giao (PR trước đã merge, kiểm tra sau merge đã'
        f" qua):\n{job['text']}\n\nLàm việc này trên nhánh mới tách từ nhánh chính mới nhất. Chỉ"
        ' làm đúng việc này.'
    )
    started = await _open_turn(sid, prompt)
    if not started:
        await _post(
            sid,
            _tr(
                f"Việc kế tiếp đã tới lượt nhưng chưa tự mở được lượt chat: {job['text']}\n"
                'Nhắn "làm tiếp" để Naota bắt đầu.',
                f"The next job is due but no automatic turn could start: {job['text']}\n"
                'Send "go on" and Naota starts it.',
            ),
            False,
            once=f"next:{job['id']}",
        )
    return started


def _log_metric(row: Dict[str, Any], outcome: str) -> None:
    try:
        rounds = int(row.get('fix_rounds') or 0)
        st().add_metric(
            sid=row['sid'],
            full_name=row['full_name'],
            engine=row.get('engine') or '',
            model=row.get('model') or '',
            first_push_green=rounds == 0,
            fix_rounds=rounds,
            review_findings=int((row.get('gate') or {}).get('review_found') or 0),
            seconds=time.time() - float(row.get('created_at') or time.time()),
            outcome=outcome,
        )
    except Exception:
        pass


# ---- Cross review (phase G5, spec section 10) ----------------------------------------------------
REVIEW_PROMPT = """Bạn là người review code độc lập cho PR "{title}" trên repo {repo}. Một engine khác đã viết thay đổi này.

Yêu cầu mới nhất của người dùng cho việc này (đánh giá thay đổi theo đúng yêu cầu này, không theo việc cũ):
{task}

Chỉ nêu LỖI có đường gây hỏng CỤ THỂ: với đầu vào hay tình huống nào thì ra kết quả sai, chương trình hỏng, mất dữ liệu,
hay một lỗ hổng bảo mật. KHÔNG nêu đặt tên, phong cách, khẩu vị, gợi ý cải tiến, hay thứ có từ trước thay đổi này.
Không chắc thì không nêu. Không có lỗi thì trả danh sách rỗng.

Trả về DUY NHẤT một JSON, không lời dẫn:
{{"findings": [{{"file": "đường/dẫn", "line": 12, "problem": "lỗi gì", "scenario": "đầu vào nào thì hỏng ra sao"}}]}}

Diff:
```diff
{diff}
```"""


def _reviewer_name(provider: str, model: str = '') -> str:
    try:
        named = _label_hook(provider, model) if model else _label_hook(provider)
        return str(named or provider)
    except Exception:  # noqa: BLE001 - a label is never worth a failed review
        return f'{provider} ({model})' if model else provider


def _brief_error(e: BaseException) -> str:
    if isinstance(e, asyncio.TimeoutError):
        return _tr('quá thời gian chờ', 'timed out')
    text = ' '.join(str(e or '').split())
    if len(text) > 160:
        return text[:160] + '...'
    return text or type(e).__name__


def _clean_finding(item: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(item, dict) or not str(item.get('problem') or '').strip():
        return None
    line = str(item.get('line') or '0')
    return {
        'file': str(item.get('file') or '')[:200],
        'line': int(item.get('line') or 0) if line.isdigit() else 0,
        'problem': str(item.get('problem'))[:500],
        'scenario': str(item.get('scenario') or '')[:500],
    }


def parse_findings(raw: str) -> Optional[List[Dict[str, Any]]]:
    """Findings out of a reviewer's answer; None when it cannot be read (counts as no review)."""
    import json

    block = re.search(r'\{.*\}', str(raw or ''), re.S)
    if block is None:
        return None
    try:
        parsed = json.loads(block.group(0))
    except ValueError:
        return None
    listed = (parsed.get('findings') if isinstance(parsed, dict) else None) or []
    cleaned = [f for f in (_clean_finding(item) for item in listed) if f is not None]
    return cleaned[:10]


def _diff_for_review(row: Dict[str, Any]) -> str:
    base = f"origin/{row.get('base_branch') or 'main'}"
    diff = github_repos.git_out(['diff', '--no-color', f'{base}...HEAD'], row.get('worktree') or '')
    if len(diff) <= REVIEW_DIFF_MAX:
        return diff
    return diff[:REVIEW_DIFF_MAX] + '\n[... diff cắt bớt ...]'


def repo_review(row: Dict[str, Any]) -> Dict[str, Any]:
    """The repo's cross-review switch and pinned reviewer (github_repos.review_settings); off when
    the repo is unknown."""
    try:
        settings = github_repos.find(row.get('brain') or '', row['full_name']) or {}
    except Exception:  # noqa: BLE001
        settings = {}
    return github_repos.review_settings(settings)


def open_findings(row: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Findings still waiting on the person, for the commit they were raised on. Any newer commit
    (the fix or anything else) leaves them behind and they stop holding the merge."""
    gate = row.get('gate') or {}
    pending = gate.get('review_open') or []
    if not pending:
        return []
    raised_on = gate.get('review_head')
    if raised_on and raised_on != row.get('head_sha'):
        return []
    return list(pending)


def reviewer_options() -> List[Dict[str, str]]:
    """Engines a person can pick as reviewer: text-only ones ready now, labelled with their model."""
    return [{'provider': p, 'label': _reviewer_name(p)} for p in _ready_reviewers()]


def _ready_reviewers() -> List[str]:
    try:
        return list(_reviewer_list() if _reviewer_list else [])
    except Exception:  # noqa: BLE001
        return []


def _reviewer_plan(row: Dict[str, Any], provider: str) -> Tuple[List[Dict[str, str]], str]:
    """Reviewers to try in order, as [{provider, model}], and the reason when nobody can.

    A provider the person named comes first, else the repo's pinned one. Otherwise the chat's own
    engine on the chat's own model ("the model I chat with is fine, it need not be another one"),
    then the other ready engines in Models page order with the background model first. Only engines
    running text-only can review a repo's diff."""
    ready = _ready_reviewers()
    chosen = str(provider or '').strip() or repo_review(row)['provider']
    own = row.get('engine') or ''
    if chosen:
        if chosen not in ready:
            return [], _tr(
                f'{chosen} chưa review được: chưa kết nối, đang hết hạn mức, hoặc là gói chạy qua'
                ' CLI (ChatGPT, Grok Build, Antigravity) còn công cụ đọc ghi file.',
                f'{chosen} cannot review now: not connected, out of quota, or a plan run through a'
                ' CLI (ChatGPT, Grok Build, Antigravity) that keeps file tools.',
            )
        model = str(row.get('model') or '') if chosen == own else ''
        return [{'provider': chosen, 'model': model}], ''
    plan: List[Dict[str, str]] = []
    if own and own in ready:
        plan.append({'provider': own, 'model': str(row.get('model') or '')})
    plan.extend({'provider': p, 'model': ''} for p in ready if p != own)
    if plan:
        return plan[:REVIEW_TRY_MAX], ''
    return [], _tr(
        'chưa có engine nào chạy được ở chế độ chỉ chữ: Claude, hoặc một nhà dùng API key (OpenAI,'
        ' Gemini, DeepSeek, OpenRouter...). Gói ChatGPT, Grok Build và Antigravity chạy qua CLI còn'
        ' công cụ đọc ghi file nên không được đọc diff của repository.',
        'no engine can run text-only: Claude, or a provider on an API key (OpenAI, Gemini,'
        ' DeepSeek, OpenRouter...). The ChatGPT, Grok Build and Antigravity plans run through a CLI'
        " that keeps file tools, so they never read a repository's diff.",
    )


async def _ask_reviewers(row, plan, prompt) -> Tuple[Optional[List[Dict[str, Any]]], str, str]:
    """Try each planned reviewer until one gives readable findings. (findings, shown, why)."""
    full_name = row['full_name']
    findings, why = None, ''
    shown = _reviewer_name(plan[0]['provider'], plan[0]['model'])
    for candidate in plan if prompt else []:
        shown = _reviewer_name(candidate['provider'], candidate['model'])
        try:
            answer = await asyncio.wait_for(
                _review(prompt, candidate['provider'], candidate['model']),
                timeout=REVIEW_TIMEOUT_S,
            )
            findings = parse_findings(answer)
            if findings is not None:
                break
            why = _tr('câu trả lời không đúng khuôn JSON', 'the answer was not the JSON asked for')
        except Exception as e:  # noqa: BLE001 - a broken reviewer must not block the PR: next one
            why = _brief_error(e)
            print(f'[github review] {full_name}: {shown}: {type(e).__name__}: {e}')
    return findings, shown, why


async def cross_review(
    row: Dict[str, Any], provider: str = '', manual: bool = False
) -> Dict[str, Any]:
    """Have another engine review the head commit and show the person what it found.

    Runs only with the repo's switch on (once per commit, ahead of the merge) or when a person asks
    (`manual`, any time before the merge, on `provider` if given). Findings hold the merge until
    the person chooses "Fix them" or "Skip and merge"; Naota does not pass them to the author
    by itself."""
    sid, full_name, head = row['sid'], row['full_name'], row['head_sha']
    gate = dict(row.get('gate') or {})
    if not manual and gate.get('reviewed_sha') == head:
        return row

    def once(tag: str) -> str:
        return '' if manual else f'{tag}:{full_name}:{head}'

    plan, nobody_why = _reviewer_plan(row, provider)
    if not plan or _review is None:
        gate.update(reviewed_sha=head, review_skipped=True)
        gate.pop('review_running', None)
        row = st().update(sid, full_name, gate=gate)
        why = nobody_why or _tr('Naota chưa sẵn sàng review.', 'Naota is not ready to review.')
        await _post(
            sid,
            _tr(
                f'**{full_name}**: chưa review chéo được, {why}',
                f'**{full_name}**: not cross-reviewed, {why}',
            ),
            True,
            once=once('noreviewsay'),
        )
        return row
    step = f'review:{full_name}:{head}'
    if manual:
        step += f':person:{time.time():.3f}'
    if not st().mark_step(step):
        return row
    gate['review_running'] = True
    st().update(sid, full_name, gate=gate)
    prompt, why = '', ''
    try:
        diff = await asyncio.to_thread(_diff_for_review, row)
        task = str(_chat_info(sid).get('task') or row.get('title') or '')[:2000]
        prompt = REVIEW_PROMPT.format(
            title=row.get('title') or '', repo=full_name, diff=diff, task=task
        )
    except Exception as e:  # noqa: BLE001
        why = _brief_error(e)
        print(f'[github review] {full_name}: diff: {type(e).__name__}: {e}')
    findings, shown, reviewer_why = await _ask_reviewers(row, plan, prompt)
    why = reviewer_why or why
    gate = dict((st().get(sid, full_name) or row).get('gate') or {})
    gate.pop('review_running', None)
    gate.update(reviewed_sha=head, reviewer=shown)
    if findings is None:
        gate['review_skipped'] = True
        row = st().update(sid, full_name, gate=gate)
        tried = ', '.join(_reviewer_name(c['provider'], c['model']) for c in plan)
        await _post(
            sid,
            _tr(
                f'**{full_name}**: review chéo bằng {tried} không chạy được ({why}), bỏ qua lần này.',
                f'**{full_name}**: cross review with {tried} did not run ({why}); skipped this time.',
            ),
            True,
            once=once('reviewfail'),
        )
        return row
    gate.pop('review_skipped', None)
    if not findings:
        gate['review_open'] = []
        row = st().update(sid, full_name, gate=gate)
        await _post(
            sid,
            _tr(
                f'**{full_name}**: review chéo ({shown}) không thấy lỗi nào.',
                f'**{full_name}**: cross review ({shown}) found no issue.',
            ),
            True,
            once=once('reviewclean'),
        )
        return row
    gate.update(
        review_open=findings,
        review_head=head,
        review_found=int(gate.get('review_found') or 0) + len(findings),
    )
    row = st().update(sid, full_name, gate=gate)
    count = len(findings)
    headline = _tr(
        f'**{full_name}**: review chéo ({shown}) có {count} phát hiện.',
        f'**{full_name}**: cross review ({shown}) found {count} issue(s).',
    )
    choice = _tr(
        'Naota chưa merge. Bấm biểu tượng GitHub của cuộc trò chuyện, chọn **Sửa các lỗi này** hoặc'
        ' **Bỏ qua, merge**, hay nhắn ngay tại đây.',
        "Naota has not merged. Open the chat's GitHub icon and pick **Fix them** or **Skip and"
        ' merge**, or reply right here.',
    )
    listing = '\n'.join(_format_findings(findings))
    await _post(sid, f'{headline}\n{listing}\n\n{choice}', False, once=once('reviewsay'))
    return st().get(sid, full_name) or row


def _format_findings(findings: List[Dict[str, Any]]) -> List[str]:
    lines = []
    for item in findings:
        line = f"- `{item['file']}:{item['line']}` {item['problem']}"
        if item.get('scenario'):
            line += f" (khi: {item['scenario']})"
        lines.append(line)
    return lines


# Reviews a person started, by chat and repo. Each is its own task, so the request (or chat turn)
# asking for it returns at once, and closing the panel does not cancel it.
_PERSON_REVIEWS: Dict[str, 'asyncio.Task[Dict[str, Any]]'] = {}


def _no_pr_error() -> github_repos.RepoError:
    return github_repos.RepoError(
        _tr('Cuộc này chưa có PR cho repository đó.', 'This chat has no PR for that repository.')
    )


def _row_for_review(sid: str, full_name: str) -> Dict[str, Any]:
    row = st().get(sid, full_name)
    if not row or not row.get('pr_number'):
        raise _no_pr_error()
    if row.get('integ') == 'merged':
        raise github_repos.RepoError(
            _tr('PR đã merge, không còn gì để review.', 'The PR is merged, nothing to review.')
        )
    return row


def _finish_person_task(registry: Dict, key: str, task, tag: str, quiet=()) -> None:
    """Forget a finished person-started task and log its failure, unless it is of a `quiet` type.
    Reading the exception also stops asyncio warning that it was never retrieved."""
    if registry.get(key) is task:
        registry.pop(key, None)
    if task.cancelled():
        return
    err = task.exception()
    if err is not None and not isinstance(err, quiet):
        repo = key.split('\n')[-1]
        print(f'[github {tag}] {repo}: {type(err).__name__}: {err}')


async def _review_with_cleanup(row: Dict[str, Any], provider: str) -> Dict[str, Any]:
    try:
        return await cross_review(row, provider, manual=True)
    finally:
        # Never leave "review running" behind after a crash: the merge waits on that flag.
        current = st().get(row['sid'], row['full_name']) or {}
        gate = dict(current.get('gate') or {})
        if gate.pop('review_running', None):
            st().update(row['sid'], row['full_name'], gate=gate)


def _task_running(registry: Dict, sid: str, full_name: str) -> bool:
    task = registry.get(_person_key(sid, full_name))
    return task is not None and not task.done()


def reviewing(sid: str, full_name: str) -> bool:
    return _task_running(_PERSON_REVIEWS, sid, full_name)


def review_now(sid: str, full_name: str, provider: str = '') -> Dict[str, Any]:
    """A person asked for a review (the Review now button, or the chat). Starts it and returns
    straight away; findings arrive in the chat. Call it on the event loop."""
    row = _row_for_review(sid, full_name)
    key = _person_key(sid, full_name)
    if reviewing(sid, full_name) or (row.get('gate') or {}).get('review_running'):
        raise github_repos.RepoError(
            _tr(
                'Đang review PR này rồi, kết quả sẽ hiện trong chat.',
                'This PR is being reviewed already; the result will show in the chat.',
            )
        )
    plan, why = _reviewer_plan(row, provider)
    if not plan:
        raise github_repos.RepoError(why)
    # Raise the flag before the task starts, so a watcher tick in between cannot merge past it.
    row = st().update(sid, full_name, gate={**(row.get('gate') or {}), 'review_running': True})
    task = asyncio.get_running_loop().create_task(_review_with_cleanup(row, provider))
    _PERSON_REVIEWS[key] = task
    task.add_done_callback(lambda t, k=key: _finish_person_task(_PERSON_REVIEWS, k, t, 'review'))
    return {'started': True, 'reviewer': _reviewer_name(plan[0]['provider'], plan[0]['model'])}


async def review_fix(sid: str, full_name: str) -> Dict[str, Any]:
    """ "Fix them": the open findings go to the engine that wrote the code as one fix round."""
    row = _row_for_review(sid, full_name)
    pending = open_findings(row)
    if not pending:
        raise github_repos.RepoError(
            _tr('Không còn phát hiện nào đang chờ.', 'No finding is waiting.')
        )
    shown = (row.get('gate') or {}).get('reviewer') or ''
    instructions = (
        '\n'.join(_format_findings(pending))
        + '\n\nNgười dùng đã chọn sửa. Kiểm chứng TỪNG phát hiện bằng cách lần theo đúng đường gây'
        ' hỏng. Đúng thì sửa (kèm test tái hiện). Sai thì nói rõ vì sao bác bỏ, không sửa gì cho'
        ' phát hiện đó.'
    )
    started = await request_fix(
        row,
        f'Review chéo ({shown}) có {len(pending)} phát hiện',
        instructions,
        f"{sid}:{full_name}:review:{row['head_sha']}:person",
    )
    if not started:
        raise github_repos.RepoError(
            _tr(
                'Chưa mở được lượt sửa (cuộc trò chuyện đang bận hoặc đã hết vòng sửa).',
                'No fix round started (the chat is busy or out of fix rounds).',
            )
        )
    return {'row': _row_view(st().get(sid, full_name) or row)}


async def review_skip(sid: str, full_name: str, merge: bool = True) -> Dict[str, Any]:
    """ "Skip and merge": the findings stop holding the PR, which merges now if CI is green.

    "merge_failed" qualifies too: asking again after a refused merge (a draft marked ready since)
    is a new decision. merge_now rereads the PR first, so a moved head goes back to CI instead."""
    row = _row_for_review(sid, full_name)
    gate = dict(row.get('gate') or {})
    if gate.get('review_open'):
        gate['review_dismissed'] = gate.pop('review_open')
        row = st().update(sid, full_name, gate=gate)
        await _post(
            sid,
            _tr(
                f'**{full_name}**: đã bỏ qua các phát hiện của review chéo theo lựa chọn của bạn.',
                f'**{full_name}**: the cross-review findings were skipped, as you chose.',
            ),
            True,
        )
    can_merge = row.get('integ') in ('ready', 'merge_failed') and row.get('ci') in (
        'green',
        'no_ci',
    )
    if merge and can_merge:
        return await merge_by_person(sid, full_name)
    return {'row': _row_view(row)}


def _rerun_permission_text(status: int) -> str:
    return _tr(
        f'GitHub không cho chạy lại (GitHub {status}): token GitHub của Naota cần quyền Actions là'
        ' Read and write. Cấp thêm ở thẻ GitHub trên trang Kết nối rồi thử lại.',
        f"GitHub refused the rerun (GitHub {status}): Naota's GitHub token needs Actions set to"
        ' Read and write. Grant it on the GitHub card of the Connections page, then try again.',
    )


async def rerun_ci(sid: str, full_name: str) -> Dict[str, Any]:
    """A person asked to rerun the failed CI of the chat's PR. The failed GitHub Actions jobs of
    the PR's current head run again; the watcher follows the result as usual, and a second red on
    the same commit gets its own notice and fix round."""
    row = st().get(sid, full_name)
    if not row or not row.get('pr_number'):
        raise _no_pr_error()
    if row.get('integ') == 'merged':
        raise github_repos.RepoError(
            _tr('PR đã merge, không còn CI nào để chạy lại.', 'The PR is merged, no CI to rerun.')
        )
    try:
        snap = await asyncio.to_thread(_read_ci, row)
    except GitHubError as e:
        raise github_repos.RepoError(
            _tr(f'Chưa đọc được CI từ GitHub ({e}).', f'Could not read CI from GitHub ({e}).')
        ) from None
    rerunnable = _RED_CONCLUSIONS | {'cancelled'}
    jobs = [i for i in snap['items'] if i.get('job_id') and i['conclusion'] in rerunnable]
    if not jobs:
        if any(i['status'] != 'completed' for i in snap['items']):
            raise github_repos.RepoError(
                _tr(
                    'CI đang chạy, chưa có job đỏ nào để chạy lại.',
                    'CI is still running; no failed job to rerun yet.',
                )
            )
        raise github_repos.RepoError(
            _tr(
                'Không có job GitHub Actions nào đỏ hoặc bị huỷ để chạy lại.',
                'No failed or cancelled GitHub Actions job to rerun.',
            )
        )
    api = github_repos.client()
    for job in jobs:
        try:
            await asyncio.to_thread(api.rerun_job, full_name, job['job_id'])
        except GitHubError as e:
            if e.status in (401, 403):
                raise github_repos.RepoError(_rerun_permission_text(e.status)) from None
            raise github_repos.RepoError(
                _tr(
                    f"GitHub không chạy lại được {job['name']} ({e}).",
                    f"GitHub could not rerun {job['name']} ({e}).",
                )
            ) from None
    gate = dict(row.get('gate') or {})
    gate['reruns'] = int(gate.get('reruns') or 0) + 1
    # The person chose to retry this commit: an old "stuck on this commit" mark must not hold its green.
    gate.pop('stuck_head', None)
    # rerun_used: the automatic rerun is not spent again on top of the person's.
    row = st().update(
        sid,
        full_name,
        head_sha=snap['head'],
        ci='running',
        pushed_at=time.time(),
        exec='running',
        stuck_reason='',
        rerun_used=1,
        gate=gate,
    )
    rerun_names = [job['name'] for job in jobs]
    listed = ', '.join(rerun_names)
    await _post(
        sid,
        _tr(
            f'**{full_name}**: đã chạy lại CI ({listed}). Naota theo dõi kết quả như mọi lần.',
            f'**{full_name}**: CI rerun started ({listed}). Naota follows the result as usual.',
        ),
        True,
    )
    return {'rerun': rerun_names, 'row': _row_view(row)}


def _turn_is_review(user_message: str) -> bool:
    return str(user_message or '').lstrip().startswith(f'{FIX_MARKER} Review chéo')


# ---- Lessons per repo (phase G5, spec 13.1) ------------------------------------------------------
def lessons_path(brain: str, full_name: str):
    from pathlib import Path

    folder = Path(_brain_dir(brain) or brain or '.') / 'Naota' / 'learned' / 'repos'
    return folder / (full_name.replace('/', '__') + '.md')


def read_lessons(brain: str, full_name: str) -> List[str]:
    try:
        text = lessons_path(brain, full_name).read_text(encoding='utf-8')
    except OSError:
        return []
    return [line[2:].strip() for line in text.splitlines() if line.startswith('- ')]


def add_lesson(brain: str, full_name: str, lesson: str) -> bool:
    """Store one lesson line, skipping duplicates and keeping the newest LESSONS_MAX. Kept in the
    brain, never in the repo."""
    lesson = ' '.join(str(lesson or '').split())[:300]
    if not lesson:
        return False
    known = read_lessons(brain, full_name)
    if lesson.lower() in {k.lower() for k in known}:
        return False
    kept = (known + [lesson])[-LESSONS_MAX:]
    path = lessons_path(brain, full_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        f'# Bài học của repo {full_name}\n\n'
        'Naota tự ghi khi một lỗi thật vừa được sửa. Mỗi dòng một bài học.\n\n'
    )
    path.write_text(header + ''.join(f'- {k}\n' for k in kept), encoding='utf-8')
    return True


def learn_from_fix(row: Dict[str, Any], failed_before: List[Dict[str, Any]]) -> None:
    """CI turned green after fix rounds: note which checks broke so later turns run them first."""
    brain, full_name = row.get('brain') or '', row['full_name']
    for check in failed_before[:3]:
        add_lesson(
            brain,
            full_name,
            f"Kiểm tra CI `{check.get('name')}` từng đỏ ở repo này: chạy lệnh tương ứng ở máy và"
            ' cho xanh trước khi kết thúc lượt.',
        )


def learn_from_gate(brain: str, full_name: str, report: Dict[str, Any]) -> None:
    for failed in (report.get('failed') or [])[:2]:
        command = failed['run'].splitlines()[0][:120]
        add_lesson(
            brain,
            full_name,
            f'Lệnh `{command}` từng đỏ ở máy: chạy nó trước khi kết thúc lượt.',
        )


# ---- Metrics (phase G5, spec 13.2) ---------------------------------------------------------------
def metrics_summary(full_name: str = '') -> List[Dict[str, Any]]:
    """Per engine and model: jobs merged, share green on the first push, mean fix rounds, review
    findings and mean minutes."""
    # Grouped on the joined "engine|model" text; the first row of a group names it.
    totals: Dict[str, Dict[str, Any]] = {}
    for metric in st().metrics(full_name):
        bucket = totals.setdefault(
            f"{metric['engine']}|{metric['model']}",
            {
                'jobs': 0,
                'first_green': 0,
                'rounds': 0,
                'findings': 0,
                'seconds': 0.0,
                'who': (metric['engine'], metric['model']),
            },
        )
        bucket['jobs'] += 1
        bucket['first_green'] += int(metric['first_push_green'])
        bucket['rounds'] += int(metric['fix_rounds'])
        bucket['findings'] += int(metric['review_findings'])
        bucket['seconds'] += float(metric['seconds'])
    summary = []
    for bucket in totals.values():
        engine, model = bucket['who']
        jobs = bucket['jobs']
        per_job = max(1, jobs)
        summary.append(
            {
                'engine': engine,
                'model': model,
                'jobs': jobs,
                'first_push_green_pct': round(100.0 * bucket['first_green'] / per_job),
                'avg_fix_rounds': round(bucket['rounds'] / per_job, 2),
                'review_findings': bucket['findings'],
                'avg_minutes': round(bucket['seconds'] / per_job / 60, 1),
            }
        )
    summary.sort(key=lambda entry: -entry['jobs'])
    return summary


# ---- Watcher ---------------------------------------------------------------------------------------
async def tick() -> int:
    """One pass over every row waiting on GitHub; returns how many rows were looked at."""
    rows = await asyncio.to_thread(st().active)
    for row in rows:
        try:
            await check_row(row)
        except Exception as e:  # noqa: BLE001 - one row must never stop the watcher
            print(f"[github watcher] {row.get('full_name')}: {type(e).__name__}: {e}")
    return len(rows)


def reconcile_on_start() -> None:
    """A restart during a gate leaves `exec=running`; reset it so the next turn or tick decides.

    All running rows, pushed or not: a repo whose first gate never passed has no head_sha yet."""
    store = st()
    for row in store.running():
        if row['exec'] == 'running' and row['ci'] not in ('pending', 'running'):
            store.update(row['sid'], row['full_name'], exec='done' if row['head_sha'] else 'idle')
    # A review that was running when Naota stopped will never finish; its flag would block merging.
    for row in store.active():
        gate = dict(row.get('gate') or {})
        if gate.pop('review_running', None):
            store.update(row['sid'], row['full_name'], gate=gate)


async def _watch_once() -> float:
    """One watcher round; returns how long to sleep before the next."""
    pause = POLL_SLOW_S
    try:
        rows = await asyncio.to_thread(st().active)
        if rows:
            await tick()
            now = time.time()
            if any(now - float(r.get('pushed_at') or 0) < FAST_WINDOW_S for r in rows):
                pause = POLL_FAST_S
    except Exception as e:  # noqa: BLE001
        print(f'[github watcher] {type(e).__name__}: {e}')
    try:
        await retry_due()
    except Exception as e:  # noqa: BLE001
        print(f'[github retry] {type(e).__name__}: {e}')
    return pause


async def run_watcher() -> None:
    try:
        await asyncio.to_thread(reconcile_on_start)
    except Exception:
        pass
    while True:
        await asyncio.sleep(await _watch_once())


# ---- Views -------------------------------------------------------------------------------------------
def _queue_view(sid: str) -> List[Dict[str, Any]]:
    return [{'id': job['id'], 'text': job['text']} for job in st().queue_list(sid)]


def session_state(sid: str) -> Dict[str, Any]:
    rows = st().for_session(sid)
    views = []
    for row in rows:
        name = row['full_name']
        view = _row_view(row)
        view['merging'] = merging(sid, name)
        view['reviewing'] = reviewing(sid, name) or bool(
            (row.get('gate') or {}).get('review_running')
        )
        view['review_open'] = open_findings(row)
        view['review_on'] = repo_review(row)['on']
        views.append(view)
    return {'icon': github_store.icon(rows), 'repos': views, 'queue': _queue_view(sid)}


def queue_next(sid: str, text: str) -> Dict[str, Any]:
    text = str(text or '').strip()
    if not text:
        raise ValueError(_tr('Chưa có nội dung việc kế tiếp.', 'The next job has no text.'))
    if not (st().for_session(sid) or github_repos.session_repos(sid)):
        raise ValueError(
            _tr(
                'Cuộc trò chuyện này chưa gắn repository GitHub nào.',
                'This chat has no GitHub repository attached.',
            )
        )
    job_id = st().queue_add(sid, text[:4000])
    return {'id': job_id, 'queue': _queue_view(sid)}


def cancel_next(sid: str, qid: int) -> Dict[str, Any]:
    cancelled = st().queue_cancel(sid, qid)
    return {'cancelled': cancelled, 'queue': _queue_view(sid)}


# Merges a person started, by chat and repo. Each runs as a task of its own, outside the HTTP
# request: closing the panel, tab or phone app drops the request, and the server used to cancel
# the merge along with it ("press Merge, close it, it should still merge in the background").
_PERSON_MERGES: Dict[str, 'asyncio.Task[Dict[str, Any]]'] = {}


def _person_key(sid: str, full_name: str) -> str:
    return f"{sid}\n{str(full_name or '').lower()}"


def merging(sid: str, full_name: str) -> bool:
    """True while a merge a person started for this chat and repo is still going."""
    return _task_running(_PERSON_MERGES, sid, full_name)


async def merge_by_person(sid: str, full_name: str) -> Dict[str, Any]:
    """A person pressed Merge. The merge runs detached and the caller just waits on it.

    If the request disappears (panel or tab closed, connection lost) the merge carries on and the
    chat still gets the result. Pressing Merge again during a merge joins it rather than starting
    another."""
    key = _person_key(sid, full_name)
    task = _PERSON_MERGES.get(key)
    if task is None or task.done():
        task = asyncio.get_running_loop().create_task(_run_person_merge(sid, full_name))
        _PERSON_MERGES[key] = task
        task.add_done_callback(
            lambda t, k=key: _finish_person_task(
                _PERSON_MERGES, k, t, 'merge', quiet=github_repos.RepoError
            )
        )
    return await asyncio.shield(task)


async def _run_person_merge(sid: str, full_name: str) -> Dict[str, Any]:
    row = st().get(sid, full_name)
    if not row or not row.get('pr_number'):
        raise _no_pr_error()
    if row.get('integ') == 'merged':
        return {'row': _row_view(row)}
    if row.get('ci') not in ('green', 'no_ci'):
        raise github_repos.RepoError(
            _tr('CI chưa xanh trên commit hiện tại.', 'CI is not green on the current commit.')
        )
    pr = await asyncio.to_thread(github_repos.client().pull, full_name, row['pr_number'])
    if pr.get('merged'):
        finished = await on_merged(row, pr)
    else:
        finished = await merge_now(row, pr, by_person=True)
    return {'row': _row_view(finished)}


_VIEW_FIELDS = (
    'full_name',
    'branch',
    'head_sha',
    'pr_number',
    'pr_url',
    'exec',
    'ci',
    'integ',
    'post_merge',
    'stuck_reason',
    'fix_rounds',
    'merge_block',
    'checks_summary',
    'gate',
    'updated_at',
)


def _row_view(r: Dict[str, Any]) -> Dict[str, Any]:
    return {field: r.get(field) for field in _VIEW_FIELDS}


def busy_jobs(brain: str, full_name: str) -> List[str]:
    """Chats still working on a repo; removing it from the brain is refused while any is listed."""
    return [
        f"{row.get('title') or row['sid'][:8]}"
        for row in st().for_repo(brain, full_name)
        if row['exec'] == 'running' or github_store.waits_on_ci(row)
    ]
