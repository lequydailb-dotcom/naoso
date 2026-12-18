"""GitHub inside Naota: the single account link, the per-brain clones, and the repos a chat works in.

Four jobs (spec github-trong-chat-spec, phase G1):

1. Account link (spec 5.1). It is part of the core, so the Connections page always lists it: no Store pack, no
   MCP. One link per install rather than per brain, because the brain-backup token it may borrow is per install
   too and nobody has asked for a second account per brain (the spec said per brain and was corrected). The link
   holds a token of its own (encrypted by config through `secrets_store`), a "Sign in with GitHub" token, or a
   pointer at `settings.backup.token` once that token checked out, so nobody has to paste the same token twice.
2. Clone registry. Every clone sits under `STATE_DIR/repos/<brain>/<owner>/<repo>` (spec 4.3) and never inside
   the brain folder: the brain is backed up to GitHub and indexed, so code kept there would ride along into the
   backup and swamp search.
3. Chat attachment (spec 6). A chat gets its own worktree of each repo on branch `naota/<session>`, so two chats
   never write the same files. coding_store owns the list of folders a chat works in; this module only adds repos.
4. Letting go (spec 5.3). Detaching drops a repo from one chat and keeps the clone; removing deletes the clone and
   its worktrees on this machine only, GitHub is never asked to delete anything. Both refuse when work would be lost.

The token never appears in argv or in a remote URL. Naota's own git calls (`auth=True`) carry it as an HTTP header
through `GIT_CONFIG_*` environment variables while the clone's `origin` stays a plain https URL, so a model with a
shell in the worktree finds nothing on disk to push with (spec 4.1: Naota pushes, the model does not).

Why those calls are fenced off (decided 12/11/2026). A worktree shares `.git` with its clone and the model has a
shell there, so hooks and repo-level config may have been written by the model or by anything it ran (an
`npm install` that sets `core.hooksPath`, husky style, is the ordinary case). git passes its whole environment,
token included, to every program it starts, and sends an unscoped header to every URL. `auth_env` therefore treats
the repo's hooks and its own config (`.git/config`, `config.worktree` and whatever they include) as hostile:
  - hooks are looked up in an empty folder Naota owns (`NO_HOOKS_DIR`), so none of the repo's runs;
  - the header is bound to one URL: the origin GitHub's API reported, as stored in Naota's registry and never as
    read from the clone, so an `origin` pointed somewhere else gets no token;
  - settings that launch a program are switched off for the call (`ISOLATION`), repo-level filter drivers fall back
    to the machine's value or to nothing, and only the origin's own protocol is allowed (no `ext::`, no helper the
    repo picked);
  - repo settings that steer the connection and cannot be overridden (`url.*.insteadOf`, `http.proxy`,
    `include.path`, an altered `remote.origin.url`...) make the call refuse, naming them.
Trusted: the machine's git config (system and global), PATH and the environment of the Naota process.
Out of scope: a program running as Naota's OS user that goes after the token on purpose; it can read STATE_DIR
(settings and `.secret_key`) or the environment of a running git. The fence stops the token leaking THROUGH git, it
is not a sandbox for the model. git has no supported way to keep a secret inside a repo it distrusts, so the lists
below are the routes known today and prove nothing more; the sturdier design would run the token calls from a git
dir of Naota's own that no worktree can write to.

Standard library plus httpx (through github_api); no FastAPI, no import of main.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import brain_ident
import coding_store
import git_setup
import localefmt
import winproc
from config import STATE_DIR
from github_api import GitHub, GitHubError

REPOS_DIR = STATE_DIR / 'repos'
STORE_PATH = STATE_DIR / 'github.json'
GIT_TIMEOUT = 60
CLONE_TIMEOUT = 600
SOURCE = 'github'
REPO_CACHE_S = 60.0
INSTALL_CACHE_S = 30.0

# Re-entrant: renewing a sign-in token holds it and may call token() again.
_registry_guard = threading.RLock()
# One lock per clone folder, so two chats attaching the same repo at the same moment never run two
# `git worktree add` inside it together.
_clone_guards: Dict[str, threading.Lock] = {}

# The account's repo list hardly changes; a minute of caching keeps the picker's search box off the API.
_remote_listing: Dict[str, Any] = {'at': 0.0, 'token': '', 'items': []}
# How many accounts the Naota app is installed on, seen from the signed-in person. Zero means signed in without
# having granted any repo yet, the step people skip. Kept briefly: the Connections page asks on every visit.
_INSTALL_CACHE: Dict[str, Any] = {'at': 0.0, 'n': -1}


class RepoError(Exception):
    """An error whose text is already localized and safe to show.

    `code` marks a case the dashboard handles itself rather than only printing it ("work_at_risk": it offers to
    detach anyway) and `data` holds what that needs. routes/github.py sends both next to `error`.
    """

    def __init__(self, msg: str = '', code: str = '', data: Optional[Dict[str, Any]] = None):
        super().__init__(msg)
        self.code = code
        self.data = dict(data or {})


def _say(vi: str, en: str) -> str:
    return localefmt.chu(vi, en)


def _clock() -> float:
    return time.time()


def _git_missing() -> str:
    return _say('Máy này chưa cài git.', 'git is not installed on this machine.')


def _not_connected() -> str:
    return _say('Chưa kết nối GitHub.', 'GitHub is not connected.')


# ------------------------------------------------------------------------------------------------
# The account link (settings section `github`)
# ------------------------------------------------------------------------------------------------
def _cfg():
    # Imported late on purpose: tests aim config at a temporary state folder first.
    import config

    return config


def _blank_link() -> Dict[str, Any]:
    return {
        'source': '',
        'token': '',
        'refresh_token': '',
        'expires_at': 0,
        'login': '',
        'user_id': 0,
        'missing': [],
        'connected_at': 0,
    }


def _read_conn() -> Dict[str, Any]:
    section = _cfg().read_settings().get('github')
    return dict(section or {})


def _write_conn(conn: Dict[str, Any]) -> None:
    """Overwrite the whole `github` settings section. config encrypts `github.token` at rest (it is listed in
    `_SECRET_PATHS`), so the token is handed over in clear here and no crypto is done by hand."""
    merged = _blank_link()
    merged.update(conn or {})
    _cfg().update_settings({'github': merged})


_SOURCE_WORDS = {'own': 'token', 'app': 'sign-in', 'backup': 'backup token'}


def _describe_link(conn: Dict[str, Any]) -> str:
    who = str(conn.get('login') or '').strip() or '?'
    kind = str(conn.get('source') or '')
    return '@%s (%s)' % (who, _SOURCE_WORDS.get(kind, kind or '?'))


def _log_conn_change(
    before: Dict[str, Any], after: Dict[str, Any], who: Optional[Dict[str, str]]
) -> None:
    """Write one security-log line when the link is made, moved to another account, or dropped.

    Prompted by the owner's 2026-11-22 incident: someone took over the Naota account, GitHub turned up signed out,
    and nothing said who did it. `who` is the request's {ip, ua, user} from routes/github.py; a call from code has
    none and is logged as "internal". Linking the same account again or renewing its token is no change and logs
    nothing. The token itself never reaches the log."""
    was_linked = bool(before.get('source'))
    now_linked = bool(after.get('source'))
    if not was_linked and not now_linked:
        return
    if was_linked and now_linked:
        if all(before.get(field) == after.get(field) for field in ('login', 'source')):
            return
        event = 'github_changed'
        detail = '%s, was %s' % (_describe_link(after), _describe_link(before))
    elif now_linked:
        event, detail = 'github_connected', _describe_link(after)
    else:
        event, detail = 'github_disconnected', _describe_link(before)
    requester = who or {}
    try:
        import security_log

        security_log.record(
            event,
            ip=requester.get('ip', ''),
            ua=requester.get('ua', ''),
            user=requester.get('user', ''),
            detail=detail,
            source='' if requester else 'internal',
        )
    except Exception as exc:  # noqa: BLE001 - a logging failure must not undo what the person asked for
        print(f'[github] security log: {type(exc).__name__}: {exc}', file=sys.stderr)


def backup_token() -> str:
    backup = _cfg().read_settings().get('backup') or {}
    return str(backup.get('token') or '').strip()


def token() -> str:
    """The token Naota sends to GitHub; empty when there is no link."""
    link = _read_conn()
    kind = link.get('source')
    if kind == 'backup':
        return backup_token()
    if kind == 'app':
        return _signin_token(link)
    if kind == 'own':
        return str(link.get('token') or '').strip()
    return ''


def _oauth():
    import github_oauth

    return github_oauth


def _signin_token(conn: Dict[str, Any]) -> str:
    """Token from "Sign in with GitHub". Naota's app issues tokens without expiry; should one carry an expiry anyway
    (the app setting was changed), it is renewed a minute early, and a refused renewal reads as signed out."""
    held = str(conn.get('token') or '').strip()
    try:
        expires = float(conn.get('expires_at') or 0)
    except (TypeError, ValueError):
        expires = 0.0
    if not expires or _clock() < expires - 60:
        return held
    oauth = _oauth()
    with _registry_guard:
        latest = _read_conn()
        if latest.get('source') != 'app':
            return token()
        latest_token = str(latest.get('token') or '')
        if latest_token != held:
            # Another thread renewed it while this one waited for the lock.
            return latest_token.strip()
        renewed = oauth.refresh(str(latest.get('refresh_token') or ''))
        if not renewed:
            return ''
        latest.update(
            token=renewed['access_token'],
            refresh_token=renewed['refresh_token'] or latest.get('refresh_token'),
            expires_at=renewed['expires_at'],
        )
        _write_conn(latest)
        return renewed['access_token']


def user_id() -> int:
    """Numeric GitHub id of the linked account (used in the noreply commit address); 0 when unknown."""
    try:
        return int(_read_conn().get('user_id') or 0)
    except (TypeError, ValueError):
        return 0


# Token kinds that never carry classic OAuth scopes: GitHub App user (ghu_), installation (ghs_) and refresh
# (ghr_) tokens, and fine-grained personal tokens. Anything else (ghp_, gho_, old 40-hex) counts as classic.
_SCOPELESS_PREFIXES = ('ghu_', 'ghs_', 'ghr_', 'github_pat_')


def _is_classic(tok: str) -> bool:
    return not (tok or '').startswith(_SCOPELESS_PREFIXES)


def _check_token(tok: str, app: bool = False) -> Dict[str, Any]:
    """Ask GitHub whose token this is. Returns {login, id, missing, classic}; raises RepoError when it fails.

    `app` flags a "Sign in with GitHub" token. Such tokens have no OAuth scopes (access comes from the app's
    permissions and the repos picked at install), yet GitHub still answers with an EMPTY X-OAuth-Scopes header, which
    used to read as "missing repo, workflow" after every good sign-in. So only classic tokens get the scope check;
    for the others the scopes are unknown rather than missing, and access is checked per repo.
    """
    if not tok:
        raise RepoError(_say('Chưa có token.', 'No token given.'))
    try:
        account = GitHub(tok).user()
    except GitHubError as exc:
        if exc.status == 401:
            raise RepoError(
                _say(
                    'GitHub không nhận token này (sai hoặc đã hết hạn).',
                    'GitHub rejected this token (wrong or expired).',
                )
            )
        raise RepoError(
            _say(f'Không kiểm tra được token: {exc}', f'Could not check the token: {exc}')
        )
    granted = account.get('_scopes') if (not app and _is_classic(tok)) else None
    if granted is None:
        missing: List[str] = []
    else:
        missing = [scope for scope in ('repo', 'workflow') if scope not in granted]
    return {
        'login': account.get('login') or '',
        'id': int(account.get('id') or 0),
        'missing': missing,
        'classic': granted is not None,
    }


def _account_fields(info: Dict[str, Any]) -> Dict[str, Any]:
    return {
        'login': info['login'],
        'user_id': info['id'],
        'missing': info['missing'],
        'connected_at': _clock(),
    }


def _store_link(link: Dict[str, Any], who: Optional[Dict[str, str]]) -> None:
    """Save a link change the person asked for, and log it when the account changed."""
    previous = _read_conn()
    _write_conn(link)
    _log_conn_change(previous, link, who)


def _drop_caches(installs: bool = False) -> None:
    _remote_listing.update(at=0.0, items=[])
    if installs:
        _INSTALL_CACHE.update(at=0.0, n=-1)


def connect(tok: str, who: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    tok = (tok or '').strip()
    account = _check_token(tok)
    _store_link({'source': 'own', 'token': tok, **_account_fields(account)}, who)
    _drop_caches()
    return status()


def connect_app(fields: Dict[str, Any], who: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Keep the token "Sign in with GitHub" just handed over (github_oauth.poll), checked like a pasted one."""
    fields = fields or {}
    tok = str(fields.get('access_token') or '').strip()
    account = _check_token(tok, app=True)
    link = {
        'source': 'app',
        'token': tok,
        'refresh_token': str(fields.get('refresh_token') or ''),
        'expires_at': float(fields.get('expires_at') or 0),
    }
    link.update(_account_fields(account))
    _store_link(link, who)
    _drop_caches(installs=True)
    return status()


def _installs(tok: str) -> int:
    moment = _clock()
    cached_at = _INSTALL_CACHE['at']
    if cached_at and moment - cached_at < INSTALL_CACHE_S:
        return int(_INSTALL_CACHE['n'])
    try:
        reply = GitHub(tok).get('/user/installations', params={'per_page': 1})
    except GitHubError:
        # Unknown: better silent than nagging. Cached as well, so a GitHub outage or a dead network does not add
        # a fresh request, with its timeout, to every visit of the Connections page.
        count = -1
    else:
        count = int(reply.get('total_count') or 0) if isinstance(reply, dict) else 0
    _INSTALL_CACHE.update(at=moment, n=count)
    return count


def connect_backup(who: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    borrowed = backup_token()
    if not borrowed:
        raise RepoError(
            _say(
                'Chưa có token sao lưu brain để dùng chung.',
                'There is no brain-backup token to reuse.',
            )
        )
    account = _check_token(borrowed)
    _store_link({'source': 'backup', **_account_fields(account)}, who)
    _drop_caches()
    return status()


def disconnect(who: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    _store_link({}, who)
    _drop_caches(installs=True)
    return status()


def status() -> Dict[str, Any]:
    link = _read_conn()
    secret = token()
    kind = link.get('source') or ''
    return {
        'connected': bool(secret),
        'login': link.get('login') or '',
        'source': kind,
        # Scopes a classic token lacks (reading still works), so the person knows what to add. An app sign-in has
        # no scopes at all, and a leftover flag saved by an older version is ignored for it.
        'missing': [] if kind == 'app' else list(link.get('missing') or []),
        'backup_token': bool(backup_token()),
        # git_setup looks again, so a git installed after start-up counts (a running process keeps its old PATH).
        'has_git': git_setup.available(),
        # For "Sign in with GitHub": where repos are granted, and on how many accounts the app sits (-1 unknown).
        'install_url': _oauth().install_url(),
        'app_signin': _oauth().available(),
        'installs': _installs(secret) if secret and kind == 'app' else -1,
    }


def client() -> GitHub:
    secret = token()
    if secret:
        return GitHub(secret)
    raise RepoError(
        _say(
            'Chưa kết nối GitHub. Vào trang Kết nối để kết nối.',
            'GitHub is not connected. Connect it on the Connections page.',
        )
    )


# ------------------------------------------------------------------------------------------------
# Running git (the token travels in the environment, never in argv)
# ------------------------------------------------------------------------------------------------
def git_env() -> Dict[str, str]:
    """Environment for a git call that holds no credential."""
    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'LC_ALL': 'C'}
    env.pop('GIT_ASKPASS', None)
    return env


# Fencing of the token-bearing calls (see the module docstring for the threat model).
# Hooks are looked up in this empty folder while the token is in the environment. A folder rather than the null
# device, because it behaves the same on Linux, macOS and Windows.
NO_HOOKS_DIR = STATE_DIR / 'git-no-hooks'
# Applied to every authenticated call. git reads environment config last, so each pair wins over the repo's value.
ISOLATION = (
    # a repo may name a program here, and checkout or worktree add would launch it
    ('core.fsmonitor', 'false'),
    # what git starts to ask for a password after a 401
    ('core.askPass', ''),
    # an empty value cancels every helper configured before it, for the same reason
    ('credential.helper', ''),
    # no background upkeep: it outlives the call with the same environment, and `gc.recentObjectsHook` would be
    # one more program of the repo's choosing
    ('gc.auto', '0'),
    ('maintenance.auto', 'false'),
    # signing a push would launch `gpg.program`
    ('push.gpgSign', 'false'),
    # A submodule the chat set up is a second repo with config nobody vetted. git enters it on fetch by default,
    # and on checkout or push when asked to; Naota itself never handles submodules.
    ('fetch.recurseSubmodules', 'false'),
    ('submodule.recurse', 'false'),
    ('push.recurseSubmodules', 'no'),
)
# Filter-driver settings run by checkout to transform file contents. A repo-level value is replaced by the machine's
# own (where Git LFS is installed) or by these neutral values, so the repo cannot swap the driver for the call.
_NEUTRAL_DRIVER_VALUES = {'smudge': '', 'clean': '', 'process': '', 'required': 'false'}
# The http.* keys a repo may keep because none moves the connection or changes what it trusts. Every other one
# (proxy, sslVerify, sslCAInfo, curloptResolve, cookieFile, and any key a future git adds) refuses the call.
_SAFE_HTTP_KEYS = frozenset(
    {
        'postbuffer',
        'lowspeedlimit',
        'lowspeedtime',
        'version',
        'maxrequests',
        'minsessions',
        'useragent',
    }
)
_ORIGIN_ROUTE_KEYS = frozenset(
    {'pushurl', 'proxy', 'proxyauthmethod', 'vcs', 'uploadpack', 'receivepack'}
)
_CORE_LAUNCH_KEYS = frozenset({'sshcommand', 'gitproxy', 'alternaterefscommand'})
_TRUSTED_SCOPES = frozenset({'system', 'global', 'command'})


def _parse_key(key: str) -> tuple:
    """Split a config key as git prints it into (section, subsection, variable). The subsection may contain dots
    and keeps its case; section and variable come back lower-cased."""
    head, _, tail = str(key or '').partition('.')
    middle, _, name = tail.rpartition('.')
    return head.lower(), middle, name.lower()


def _effective_config(cwd: str) -> List[tuple]:
    """All git config entries in force in `cwd`, in git's order, as (scope, key, value). Runs without the token."""
    command = ['git', 'config', '--list', '--show-scope', '-z']
    try:
        proc = subprocess.run(
            command,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=GIT_TIMEOUT,
            env=git_env(),
            creationflags=winproc.no_window(),
        )
    except FileNotFoundError:
        raise RepoError(_git_missing())
    except subprocess.TimeoutExpired:
        proc = None
    if proc is None or proc.returncode != 0:
        # Config that cannot be read proves nothing safe, so the token is not used.
        tail = ((proc.stderr if proc else '') or '').strip().splitlines()
        reason = tail[-1] if tail else '?'
        raise RepoError(
            _say(
                'Không đọc được cấu hình git của repository nên Naota không dùng token ở đây: '
                + reason,
                "Could not read this repository's git config, so Naota will not use the token here: "
                + reason,
            )
        )
    fields = (proc.stdout or '').split('\0')
    entries = []
    for scope, item in zip(fields[::2], fields[1::2]):
        key, _, value = item.partition('\n')
        entries.append((scope, key, value))
    return entries


def _transport_of(url: str) -> str:
    """Which git transport `url` uses: its scheme, `ssh` for scp style (git@host:path), `file` for a path."""
    if '://' in url:
        return url.split('://', 1)[0].lower()
    first_segment = url.split('/', 1)[0]
    scp_style = ':' in first_segment and not re.match(r'^[A-Za-z]:', url)
    return 'ssh' if scp_style else 'file'


def _redirects_connection(section: str, sub: str, var: str) -> bool:
    """True for a repo-level setting that could send the token elsewhere and that no override can beat."""
    if section in ('include', 'includeif', 'url'):
        return True
    if section == 'http':
        return var not in _SAFE_HTTP_KEYS
    if section == 'remote':
        return sub == 'origin' and var in _ORIGIN_ROUTE_KEYS
    if section == 'core':
        return var in _CORE_LAUNCH_KEYS
    if section == 'lfs':
        return var == 'standalonetransferagent' or sub.lower().startswith(
            ('customtransfer.', 'extension.')
        )
    return False


def _neutralizing_overrides(entries: List[tuple], origin: str) -> List[tuple]:
    """Pairs that cancel this repo's own config for one authenticated call. Raises RepoError naming the settings
    when the repo-level config holds one that could move the token and cannot be overridden."""
    machine_values: Dict[str, str] = {}
    repo_entries = []
    for scope, setting, value in entries:
        if scope in _TRUSTED_SCOPES:
            machine_values[setting] = value
        else:
            # local, worktree, or any scope a later git version introduces
            repo_entries.append((setting, value))
    blocked: List[str] = []
    pinned: List[tuple] = []
    for setting, _value in repo_entries:
        section, sub, var = _parse_key(setting)
        if _redirects_connection(section, sub, var):
            blocked.append(setting)
            continue
        if setting == 'diff.external' or (section == 'filter' and var in _NEUTRAL_DRIVER_VALUES):
            fallback = _NEUTRAL_DRIVER_VALUES.get(var, '')
            pinned.append((setting, machine_values.get(setting, fallback)))
    # `origin` must still be exactly the remote GitHub's API named. A clone in progress has no repo entries.
    origin_urls = [value for setting, value in repo_entries if setting == 'remote.origin.url']
    if repo_entries and origin_urls != [origin]:
        blocked.append('remote.origin.url')
    if not blocked:
        return pinned
    names = ', '.join(sorted(set(blocked)))
    raise RepoError(
        _say(
            f'Naota không dùng token GitHub trong repository này: cấu hình git của bản clone ({names}) '
            'có thể đưa token đi nơi khác. Gỡ các dòng đó (git config --unset-all <tên>), hoặc gỡ '
            'repository khỏi brain rồi thêm lại.',
            "Naota will not use the GitHub token in this repository: the clone's git config "
            f'({names}) could send the token somewhere else. Remove those settings (git config '
            '--unset-all <name>), or remove the repository from the brain and add it again.',
        )
    )


def _permitted_transports(entries: List[tuple], origin: str) -> str:
    """The origin's protocol, plus the one a machine-wide `insteadOf` rewrites it to (people who reach GitHub over
    SSH configure that globally). Nothing more: no `ext::`, no remote helper, no local path."""
    found = [_transport_of(origin)]
    for scope, setting, value in entries:
        if scope not in _TRUSTED_SCOPES or not value or not origin.startswith(value):
            continue
        section, sub, var = _parse_key(setting)
        if section != 'url' or var not in ('insteadof', 'pushinsteadof'):
            continue
        rewritten = _transport_of(sub)
        if rewritten in ('https', 'http', 'ssh', 'git'):
            found.append(rewritten)
    return ':'.join(dict.fromkeys(found))


def _empty_hooks_dir() -> str:
    """The hooks folder used during an authenticated call, emptied first should anything have been put there."""
    folder = NO_HOOKS_DIR
    if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
        folder.unlink()
    folder.mkdir(parents=True, exist_ok=True)
    for entry in list(folder.iterdir()):
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            entry.unlink()
    if next(folder.iterdir(), None) is not None:
        raise RepoError(
            _say(
                f'Không dọn trống được {folder}, Naota không dùng token khi thư mục đó còn file.',
                f'Could not empty {folder}; Naota will not use the token while files remain there.',
            )
        )
    return folder.as_posix()


def _canonical(path: Any) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def trusted_origin(cwd: str) -> str:
    """Origin URL, as GitHub's API gave it and Naota's registry kept it, of the clone that `cwd` sits in; "" when
    `cwd` is in none of Naota's clones. The clone's own config is never asked: a model can rewrite that."""
    try:
        proc = git(['rev-parse', '--git-common-dir'], cwd, check=False)
    except (RepoError, OSError):
        return ''
    common = (proc.stdout or '').strip()
    if proc.returncode != 0 or not common:
        return ''
    # A clone and every worktree of it share <clone>/.git as common dir, so its parent is the clone.
    clone_root = _canonical((Path(cwd) / common).parent)
    match = next(
        (
            rec
            for rec in _read_registry()['repos']
            if rec.get('path') and _canonical(rec['path']) == clone_root
        ),
        None,
    )
    return str(match.get('clone_url') or '') if match else ''


def _basic_credential(tok: str) -> str:
    return base64.b64encode(f'x-access-token:{tok}'.encode()).decode()


def auth_env(
    cwd: str, origin: str, tok: Optional[str] = None, in_repo: bool = True
) -> Dict[str, str]:
    """Environment of a git call that carries the token, only towards `origin`, fenced off from the repo in `cwd`.

    `origin` is where the token may go; it must come from GitHub's API (the registry), never from the clone.
    Raises RepoError when the repo's config could still divert the token (see `_neutralizing_overrides`).
    `in_repo=False` serves `git clone`, which creates a repo and reads none, not even one that happens to contain
    `cwd` (a default install keeps STATE_DIR inside the Naota checkout), so only the machine's config counts.
    """
    call_env = git_env()
    secret = token() if tok is None else tok
    if not secret:
        return call_env
    if not origin:
        raise RepoError(
            _say(
                f'Naota chỉ dùng token GitHub trong repository do chính nó clone, {cwd} không phải '
                'repository như vậy.',
                f'Naota only uses the GitHub token inside a repository it cloned itself; {cwd} is not one.',
            )
        )
    entries = _effective_config(cwd)
    if not in_repo:
        entries = [entry for entry in entries if entry[0] in _TRUSTED_SCOPES]
    settings = [('core.hooksPath', _empty_hooks_dir()), *ISOLATION]
    settings += _neutralizing_overrides(entries, origin)
    if origin.lower().startswith(('https://', 'http://')):
        header = 'AUTHORIZATION: basic ' + _basic_credential(secret)
        settings.append((f'http.{origin}.extraheader', header))
    first = int(call_env.get('GIT_CONFIG_COUNT') or 0)
    for offset, (key, value) in enumerate(settings):
        call_env[f'GIT_CONFIG_KEY_{first + offset}'] = key
        call_env[f'GIT_CONFIG_VALUE_{first + offset}'] = value
    call_env['GIT_CONFIG_COUNT'] = str(first + len(settings))
    # Overrides any protocol.*.allow the repo declares.
    call_env['GIT_ALLOW_PROTOCOL'] = _permitted_transports(entries, origin)
    call_env.pop('SSH_ASKPASS', None)
    return call_env


def _redact(text: str) -> str:
    clean = str(text or '')
    secret = token()
    if not secret:
        return clean
    for leak in (secret, _basic_credential(secret)):
        clean = clean.replace(leak, '***')
    return clean


def git(
    args: List[str],
    cwd: str,
    *,
    timeout: int = GIT_TIMEOUT,
    auth: bool = False,
    check: bool = True,
    origin: str = '',
) -> subprocess.CompletedProcess:
    """Run git in `cwd`. With `auth=True` the token goes into the call's environment, for the clone's registered
    origin only and fenced off from the repo's hooks and config (`auth_env`); when that fence cannot be built it
    raises RepoError, `check=False` included. `origin` names the URL where the registry cannot yet (a new clone)."""
    secret = token() if auth else ''
    if secret:
        # `git clone` has no repo yet, so the caller names the origin instead of the registry.
        cloning = list(args[:1]) == ['clone']
        target = origin or ('' if cloning else trusted_origin(cwd))
        env = auth_env(cwd, target, secret, in_repo=not cloning)
    else:
        env = git_env()
    try:
        proc = subprocess.run(
            ['git', *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=timeout,
            env=env,
            creationflags=winproc.no_window(),
        )
    except FileNotFoundError:
        raise RepoError(_git_missing())
    except subprocess.TimeoutExpired:
        raise RepoError(
            _say(
                f'Lệnh git chạy quá {timeout} giây, đã dừng: git {args[0]}',
                f'git {args[0]} ran over {timeout} seconds and was stopped.',
            )
        )
    if proc.returncode != 0 and check:
        output = _redact((proc.stderr or proc.stdout or '').strip()).splitlines()
        reason = output[-1] if output else _say('không rõ lý do', 'unknown reason')
        raise RepoError(_say(f'git {args[0]} hỏng: {reason}', f'git {args[0]} failed: {reason}'))
    return proc


# Keyword arguments for every Naota git call that writes another commit's files to disk (worktree add, checkout).
# Clones are partial (`--filter=blob:none`): fetches bring commits and trees but no file contents, so checking out
# a commit that arrived later makes git quietly download the missing blobs from origin in the middle of the
# command. That download needs the token like any fetch, and its size depends on the repo, not on GIT_TIMEOUT.
# Without the token a private repo failed with "could not fetch <sha> from promisor remote" as soon as its base
# branch had moved (owner, 12/11/2026). Checkout is also where post-checkout hooks and filter drivers run, and
# `auth_env` keeps both away from a call that holds the token.
CHECKOUT: Dict[str, Any] = {'auth': True, 'timeout': 300}


def git_out(args: List[str], cwd: str, **kw) -> str:
    return (git(args, cwd, **kw).stdout or '').strip()


def identity() -> Dict[str, str]:
    """Name and email Naota commits with: the linked GitHub account and its noreply address."""
    login = str(_read_conn().get('login') or '') or 'naota'
    numeric_id = user_id()
    mailbox = f'{numeric_id}+{login}' if numeric_id else login
    return {'name': login, 'email': f'{mailbox}@users.noreply.github.com'}


def ensure_identity(cwd: str) -> None:
    """Give the clone of `cwd` a commit identity when it has none, namely the one Naota commits with.

    Naota's own commits name the author through the environment, so the clone never needed `user.name`. But the
    chat's engine runs git in the worktree as well (`git merge` while fixing a conflict, `git stash`, its own
    commits), and there git falls back on the machine: with no global identity, as in a container or on a fresh
    server, it stops at "empty ident name" or "unable to auto-detect email address". Values already set are kept.
    Best effort: nothing here may stop the caller.
    """
    try:
        me = identity()
        for field in ('name', 'email'):
            setting = 'user.' + field
            if not git_out(['config', '--local', '--get', setting], cwd, check=False):
                git(['config', '--local', setting, me[field]], cwd, check=False)
    except (RepoError, OSError):
        pass


def is_dirty(path: str) -> bool:
    try:
        return bool(git_out(['status', '--porcelain'], path))
    except RepoError:
        # Unknown state counts as dirty: refusing a delete is the harmless mistake.
        return True


def unpushed_count(path: str) -> int:
    """Commits on HEAD that no branch of origin contains. 1 when it cannot be read (the cautious answer)."""
    try:
        return int(git_out(['rev-list', '--count', 'HEAD', '--not', '--remotes=origin'], path) or 0)
    except (RepoError, ValueError):
        return 1


# ------------------------------------------------------------------------------------------------
# Registry file (STORE_PATH)
# ------------------------------------------------------------------------------------------------
def _fresh_registry() -> dict:
    return {'version': 1, 'repos': [], 'bases': {}}


def _read_registry() -> dict:
    try:
        data = json.loads(STORE_PATH.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return _fresh_registry()
    except Exception:
        # Set the unreadable file aside instead of letting the next save erase it.
        try:
            STORE_PATH.rename(STORE_PATH.with_suffix('.json.broken'))
        except Exception:
            pass
        return _fresh_registry()
    if isinstance(data, dict) and isinstance(data.get('repos'), list):
        return data
    return _fresh_registry()


def _write_registry(data: dict) -> None:
    STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
    staging = STORE_PATH.with_suffix('.json.tmp')
    staging.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    staging.replace(STORE_PATH)


_FULL_NAME_SHAPE = re.compile(r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$')


def norm_full_name(full_name: str) -> str:
    """`owner/repo` tidied (outer slashes and a `.git` ending dropped); RepoError when it is not a plain name."""
    cleaned = str(full_name or '').strip().strip('/').removesuffix('.git')
    if '..' in cleaned or not _FULL_NAME_SHAPE.match(cleaned):
        raise RepoError(
            _say(
                f'Tên repository không hợp lệ: {full_name}', f'Invalid repository name: {full_name}'
            )
        )
    return cleaned


def _brain_folder_name(brain_root: str) -> str:
    base = Path(str(brain_root or 'brain')).name or 'brain'
    return re.sub(r'[^A-Za-z0-9_.-]', '_', base)[:60] or 'brain'


def clone_path(brain_root: str, full_name: str) -> Path:
    owner, repo = norm_full_name(full_name).split('/', 1)
    return REPOS_DIR / _brain_folder_name(brain_root) / owner / repo


def _belongs_to(saved_brain: Any, brain: str) -> bool:
    """Whether a record saved under `saved_brain` is `brain`, however either side spells it. A chat turn names the
    default brain "brain" while the dashboard saved_brain its folder ("/brains/Brain Default"); a plain string compare
    hid the record, so the gate ran CI's commands instead of the saved ones and the GitHub card came up empty.
    brain_ident never merges an unknown folder into the default brain."""
    return saved_brain == brain or brain_ident.same_brain(saved_brain, brain)


def list_local(brain: str = '') -> List[Dict[str, Any]]:
    records = _read_registry()['repos']
    return [dict(rec) for rec in records if not brain or _belongs_to(rec.get('brain'), brain)]


def find(brain: str, full_name: str) -> Optional[Dict[str, Any]]:
    wanted = norm_full_name(full_name).lower()
    matches = [
        rec
        for rec in _read_registry()['repos']
        if str(rec.get('full_name') or '').lower() == wanted
    ]
    # Exact brain spelling wins: an older install may keep one record per spelling of the same brain.
    chosen = next((rec for rec in matches if rec.get('brain') == brain), None)
    if chosen is None:
        chosen = next((rec for rec in matches if _belongs_to(rec.get('brain'), brain)), None)
    return dict(chosen) if chosen is not None else None


def _require_record(brain: str, full_name: str) -> Dict[str, Any]:
    found = find(brain, full_name)
    if found:
        return found
    raise RepoError(
        _say(
            f'Brain này không có repository {full_name}.',
            f'This brain has no repository {full_name}.',
        )
    )


def _put(rec: Dict[str, Any]) -> None:
    with _registry_guard:
        data = _read_registry()
        others = [old for old in data['repos'] if old.get('id') != rec['id']]
        data['repos'] = others + [rec]
        _write_registry(data)


def _forget_record(record_id: str) -> None:
    with _registry_guard:
        data = _read_registry()
        data['repos'] = [old for old in data['repos'] if old.get('id') != record_id]
        _write_registry(data)


def _drop_chat_entry(section: str, sid: str) -> None:
    """Delete one chat's entry from a per-chat section of the registry (`bases` or `seeded`)."""
    with _registry_guard:
        data = _read_registry()
        if (data.get(section) or {}).pop(str(sid), None) is not None:
            _write_registry(data)


# Base branch per chat. A chat's branch starts from the repo's default branch unless the person chose another one
# ("Change branch" on the repo chip). That choice is stored here per chat and repo, and the PR targets it.
def session_base(sid: str, full_name: str) -> str:
    per_chat = (_read_registry().get('bases') or {}).get(str(sid or ''), {}) or {}
    return str(per_chat.get(str(full_name or '').lower()) or '')


def _set_session_base(sid: str, full_name: str, base: str) -> None:
    chat_key = str(sid)
    repo_key = str(full_name).lower()
    with _registry_guard:
        data = _read_registry()
        all_bases = data.setdefault('bases', {})
        picks = all_bases.setdefault(chat_key, {})
        if base:
            picks[repo_key] = base
        else:
            picks.pop(repo_key, None)
        if not picks:
            all_bases.pop(chat_key, None)
        _write_registry(data)


_BRANCH_CHARS = re.compile(r'^[A-Za-z0-9._/-]+$')


def _branch_name_ok(name: str) -> bool:
    if not name or len(name) > 200:
        return False
    if name.startswith(('-', '/')) or name.endswith(('/', '.', '.lock')):
        return False
    if '..' in name or '//' in name:
        return False
    return bool(_BRANCH_CHARS.match(name))


def norm_branch(name: str) -> str:
    """A branch name safe to pass to git: no leading dash, no `..`, no `.lock` ending, only [A-Za-z0-9._/-]."""
    candidate = str(name or '').strip()
    if not _branch_name_ok(candidate):
        raise RepoError(_say(f'Tên nhánh không hợp lệ: {name}', f'Invalid branch name: {name}'))
    return candidate


def branches(full_name: str) -> Dict[str, Any]:
    """Branches for the branch picker: the default one first, the others sorted by name."""
    repo_name = norm_full_name(full_name)
    secret = token()
    if not secret:
        raise RepoError(_not_connected())
    api = GitHub(secret)
    try:
        default = str((api.repo(repo_name) or {}).get('default_branch') or 'main')
        # Chat branches (naota/...) are push targets, never a starting point.
        others = {
            name
            for name in api.branches(repo_name)
            if not name.startswith('naota/') and name != default
        }
    except GitHubError as exc:
        raise RepoError(
            _say(f'Không lấy được danh sách nhánh: {exc}', f'Could not list branches: {exc}')
        )
    return {'default': default, 'items': [default, *sorted(others, key=str.lower)]}


def _clone_guard(path: str) -> threading.Lock:
    with _registry_guard:
        guard = _clone_guards.get(path)
        if guard is None:
            guard = threading.Lock()
            _clone_guards[path] = guard
        return guard


# ------------------------------------------------------------------------------------------------
# Repos on the GitHub account
# ------------------------------------------------------------------------------------------------
def _can_push(meta: Dict[str, Any]) -> bool:
    return bool((meta.get('permissions') or {}).get('push', True))


def remote_repos(q: str = '', brain: str = '') -> List[Dict[str, Any]]:
    secret = token()
    if not secret:
        raise RepoError(_not_connected())
    moment = _clock()
    if _remote_listing['token'] != secret or moment - _remote_listing['at'] > REPO_CACHE_S:
        try:
            listing = GitHub(secret).repos()
        except GitHubError as exc:
            raise RepoError(
                _say(
                    f'Không lấy được danh sách repository: {exc}',
                    f'Could not list repositories: {exc}',
                )
            )
        _remote_listing.update(at=moment, token=secret, items=listing)
    cloned_here = {str(rec.get('full_name') or '').lower() for rec in list_local(brain)}
    needle = str(q or '').strip().lower()
    rows = []
    for item in _remote_listing['items']:
        name = str(item.get('full_name') or '')
        if needle and needle not in name.lower():
            continue
        rows.append(
            {
                'full_name': name,
                'private': bool(item.get('private')),
                'default_branch': item.get('default_branch') or '',
                'pushed_at': item.get('pushed_at') or '',
                'description': (item.get('description') or '')[:140],
                'can_push': _can_push(item),
                'cloned': name.lower() in cloned_here,
            }
        )
    return rows


# ------------------------------------------------------------------------------------------------
# Cloning
# ------------------------------------------------------------------------------------------------
# Naota's preferred order of merge methods; the repo's own settings decide which are allowed (spec 11.1).
_MERGE_PREFERENCE = (
    ('squash', 'allow_squash_merge'),
    ('merge', 'allow_merge_commit'),
    ('rebase', 'allow_rebase_merge'),
)


def _merge_methods(meta: Dict[str, Any]) -> List[str]:
    permitted = [method for method, flag in _MERGE_PREFERENCE if meta.get(flag, True)]
    return permitted or [method for method, _flag in _MERGE_PREFERENCE]


def _clone_or_fetch(clone_dir: Path, clone_url: str) -> None:
    if clone_dir.is_dir() and (clone_dir / '.git').exists():
        # Put `origin` back to what GitHub just reported before any token moves: auth_env refuses a clone whose
        # origin drifted or was rewritten from a chat's shell.
        git(['remote', 'set-url', 'origin', clone_url], str(clone_dir), check=False)
        git(
            ['fetch', '--prune', 'origin'],
            str(clone_dir),
            auth=True,
            timeout=CLONE_TIMEOUT,
            origin=clone_url,
        )
        return
    if clone_dir.exists():
        # Leftovers of a clone that crashed half way; never the person's work.
        shutil.rmtree(clone_dir, ignore_errors=True)
    clone_dir.parent.mkdir(parents=True, exist_ok=True)
    git(
        ['clone', '--filter=blob:none', '--no-tags', clone_url, str(clone_dir)],
        str(clone_dir.parent),
        auth=True,
        timeout=CLONE_TIMEOUT,
        origin=clone_url,
    )


def ensure_clone(brain: str, brain_root: str, full_name: str) -> Dict[str, Any]:
    """Make sure this brain holds a clone of the repo (clone the first time, fetch afterwards). Returns its record."""
    repo_name = norm_full_name(full_name)
    api = client()
    try:
        meta = api.repo(repo_name)
    except GitHubError as exc:
        if exc.status == 404:
            raise RepoError(
                _say(
                    f'Không thấy repository {repo_name}, hoặc token chưa được cấp quyền vào repository này.',
                    f'Repository {repo_name} not found, or the token has no access to it.',
                )
            )
        raise RepoError(
            _say(
                f'Không đọc được repository {repo_name}: {exc}',
                f'Could not read repository {repo_name}: {exc}',
            )
        )
    repo_name = meta.get('full_name') or repo_name
    clone_url = meta.get('clone_url') or f'https://github.com/{repo_name}.git'
    clone_dir = clone_path(brain_root, repo_name)
    with _clone_guard(str(clone_dir)):
        record = find(brain, repo_name)
        _clone_or_fetch(clone_dir, clone_url)
        if not record:
            record = {'id': uuid.uuid4().hex[:12], 'brain': brain, 'added_at': _clock()}
        record.update(
            full_name=repo_name,
            path=str(clone_dir),
            default_branch=meta.get('default_branch') or 'main',
            clone_url=clone_url,
            private=bool(meta.get('private')),
            can_push=_can_push(meta),
            merge_methods=_merge_methods(meta),
            fetched_at=_clock(),
        )
        folder = coding_store.them_thu_muc(
            str(clone_dir),
            brain=brain,
            ten=repo_name.split('/', 1)[1],
            nguon=SOURCE,
            repo=repo_name,
        )
        record['folder_id'] = folder['id']
        _put(record)
    return dict(record)


# ------------------------------------------------------------------------------------------------
# Attaching repos to a chat
# ------------------------------------------------------------------------------------------------
def _short_sid(sid: str) -> str:
    return coding_store._sid_ngan(sid)


def session_branch(sid: str) -> str:
    return f'naota/{_short_sid(sid)}'


def _worktree_path(rec: Dict[str, Any], sid: str) -> Path:
    return coding_store.WORKTREE_DIR / f'gh-{rec["id"]}-{_short_sid(sid)}'


def _github_folders(sid: str) -> List[Dict[str, Any]]:
    """The chat's bound folders that are GitHub repos (hand-picked folders left out)."""
    return [
        folder for folder in coding_store.thu_muc_cua_phien(sid) if folder.get('nguon') == SOURCE
    ]


def _names_on_chat(sid: str) -> set:
    return {str(folder.get('repo') or '').lower() for folder in _github_folders(sid)}


def _unbind_folder(sid: str, folder_id: str) -> None:
    remaining = [f['id'] for f in coding_store.thu_muc_cua_phien(sid) if f['id'] != folder_id]
    coding_store.dat_rang_buoc(sid, thu_muc_ids=remaining)


def _require_sid(sid: str) -> str:
    cleaned = str(sid or '').strip()
    if not cleaned:
        raise RepoError(_say('Thiếu mã cuộc trò chuyện.', 'Missing conversation id.'))
    return cleaned


def _distinct_names(names: List[str], skip_invalid: bool = False) -> List[str]:
    """Normalized repo names in their first order, each once whatever its case."""
    picked: List[str] = []
    seen = set()
    for raw in names:
        try:
            name = norm_full_name(raw)
        except RepoError:
            if skip_invalid:
                continue
            raise
        if name.lower() not in seen:
            seen.add(name.lower())
            picked.append(name)
    return picked


def _fetch_branch(cwd: str, name: str) -> None:
    refspec = f'+refs/heads/{name}:refs/remotes/origin/{name}'
    git(['fetch', 'origin', refspec], cwd, auth=True, timeout=300)


def _add_worktree(
    rec: Dict[str, Any], sid: str, clone: str, target: Path, branch: str, branch_exists: bool
) -> None:
    default = rec.get('default_branch') or 'main'
    base_name = session_base(sid, rec.get('full_name') or '') or default
    if branch_exists:
        command = ['worktree', 'add', str(target), branch]
    else:
        if base_name != default:
            # A base other than the default may never have been fetched; bring that one branch.
            _fetch_branch(clone, base_name)
        command = ['worktree', 'add', '-b', branch, str(target), f'origin/{base_name}']
    git(command, clone, **CHECKOUT)
    # Remember the base; the branch itself gets an upstream on its first push.
    git(['config', f'branch.{branch}.naotaBase', base_name], clone, check=False)


def ensure_worktree(sid: str, rec: Dict[str, Any]) -> Dict[str, str]:
    """The chat's own worktree of the repo, on `naota/<session>`, made from the base own_branch on origin if missing."""
    # The engine also runs git in there (merge, stash), which needs a committer.
    ensure_identity(rec['path'])
    current = coding_store.worktree_thu_muc(sid, rec['folder_id'])
    if current and Path(current).is_dir():
        return {'worktree': current, 'branch': coding_store.nhanh_hien_tai(current)}
    target = _worktree_path(rec, sid)
    own_branch = session_branch(sid)
    clone = rec['path']
    with _clone_guard(clone):
        coding_store.WORKTREE_DIR.mkdir(parents=True, exist_ok=True)
        git(['worktree', 'prune'], clone, check=False)
        probe = git(
            ['rev-parse', '--verify', '--quiet', f'refs/heads/{own_branch}'], clone, check=False
        )
        if target.exists() and not (target / '.git').exists():
            shutil.rmtree(target, ignore_errors=True)
        if not target.exists():
            _add_worktree(rec, sid, clone, target, own_branch, probe.returncode == 0)
    coding_store.dat_worktree_thu_muc(sid, rec['folder_id'], str(target))
    return {'worktree': str(target), 'branch': own_branch}


def attach(sid: str, brain: str, brain_root: str, full_names: List[str]) -> Dict[str, Any]:
    """Make the chat's GitHub repos exactly `full_names`: clone what is missing, one worktree per repo.

    The chat's other folders stay where they are (a pinned folder remains the main one). Repos left out of the
    list are detached, and that refuses while their worktree holds unsaved work.
    """
    sid = _require_sid(sid)
    records = [ensure_clone(brain, brain_root, name) for name in _distinct_names(full_names or [])]
    bound = coding_store.thu_muc_cua_phien(sid)
    wanted_ids = [record['folder_id'] for record in records]
    other_ids = [folder['id'] for folder in bound if folder.get('nguon') != SOURCE]
    for folder in bound:
        if folder.get('nguon') == SOURCE and folder['id'] not in wanted_ids:
            detach(sid, folder.get('repo') or '', brain)
    coding_store.dat_rang_buoc(sid, thu_muc_ids=other_ids + wanted_ids)
    for record in records:
        ensure_worktree(sid, record)
    return session_view(sid, brain)


def _bind_repo(sid: str, brain: str, brain_root: str, full_name: str) -> Dict[str, Any]:
    """Add ONE repo after the chat's current folders, with its worktree, and touch nothing else.

    A folder bound without a worktree would leave the engine working in the shared clone, so when making the
    worktree fails the binding is taken back before the error goes up."""
    record = ensure_clone(brain, brain_root, full_name)
    before = [folder['id'] for folder in coding_store.thu_muc_cua_phien(sid)]
    newly_bound = record['folder_id'] not in before
    try:
        if newly_bound:
            coding_store.dat_rang_buoc(sid, thu_muc_ids=[*before, record['folder_id']])
        ensure_worktree(sid, record)
    except Exception:
        if newly_bound:
            try:
                coding_store.dat_rang_buoc(sid, thu_muc_ids=before)
            except Exception:  # noqa: BLE001
                pass
        raise
    return record


def add(sid: str, brain: str, brain_root: str, full_name: str) -> Dict[str, Any]:
    """Attach one repo to a chat and leave its other repos alone (the picker's "+", 2026-11-21).

    The picker used to resend the whole list (`attach`) on every tick. A single repo that could not come off
    (unsaved work) then failed the whole request, the repo just ticked was lost with it, and the chat "jumped back".
    Adding and removing are separate requests now: this one and `detach`."""
    sid = _require_sid(sid)
    name = norm_full_name(full_name)
    if name.lower() not in _names_on_chat(sid):
        _bind_repo(sid, brain, brain_root, name)
    return session_view(sid, brain)


# Repos a chat inherits from its project or its assistant (2026-11-15). The owner asked that projects, agents and
# teams can list repos too, to start code projects easily. A project (sessions.project_repos) or an assistant
# (`assets.repos` in its file) names repos, and each of its chats receives them on its next turn, on the chat's own
# branch like a repo picked in the composer. Every repo is offered ONCE per chat (`seeded` in the registry): one the
# person detached stays detached, while a repo added to the project later still reaches the older chats.
def prepare(brain: str, brain_root: str, full_names: List[str]) -> List[str]:
    """Check and clone the repos a project or assistant is about to list, so an inheriting chat later only needs a
    worktree. Returns the names as GitHub spells them; the first failure raises a localized RepoError."""
    spelled: List[str] = []
    for raw in full_names or []:
        name = norm_full_name(raw)
        if any(name.lower() == known.lower() for known in spelled):
            continue
        spelled.append(ensure_clone(brain, brain_root, name)['full_name'])
    return spelled


def seeded(sid: str) -> List[str]:
    """Inherited repos (lower case) this chat has already been given or already had."""
    given = (_read_registry().get('seeded') or {}).get(str(sid or ''), [])
    if not isinstance(given, list):
        return []
    return [str(name) for name in given]


def _mark_seeded(sid: str, repo_names: List[str]) -> None:
    if not repo_names:
        return
    with _registry_guard:
        data = _read_registry()
        given = data.setdefault('seeded', {}).setdefault(str(sid), [])
        for name in repo_names:
            lowered = name.lower()
            if lowered not in given:
                given.append(lowered)
        _write_registry(data)


def seed_session(sid: str, brain: str, brain_root: str, full_names: List[str]) -> Dict[str, Any]:
    """Attach the inherited repos this chat has not been offered yet. Never detaches and never moves the chat's
    main folder: a new repo goes after what the chat has (a chat with nothing gets it as its main folder).

    A repo that fails (GitHub unlinked, no access) is not marked, so the next turn tries it again.
    Returns {"attached": [names], "failed": [{"full_name", "error"}]}.
    """
    sid = str(sid or '').strip()
    result: Dict[str, Any] = {'attached': [], 'failed': []}
    if not sid or not full_names:
        return result
    already = set(seeded(sid))
    pending = [
        n for n in _distinct_names(full_names, skip_invalid=True) if n.lower() not in already
    ]
    if not pending:
        return result
    on_chat = _names_on_chat(sid)
    offered: List[str] = []
    for name in pending:
        if name.lower() in on_chat:
            # Already chosen in the composer: nothing to attach, only note that it was offered.
            offered.append(name)
            continue
        try:
            record = _bind_repo(sid, brain, brain_root, name)
        except Exception as exc:  # noqa: BLE001 - one bad repo must not stop the turn or the others
            result['failed'].append({'full_name': name, 'error': str(exc) or type(exc).__name__})
            continue
        result['attached'].append(record.get('full_name') or name)
        offered.append(name)
    _mark_seeded(sid, offered)
    return result


def _record_of_folder(brain: str, folder: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    name = folder.get('repo') or ''
    if not name:
        return None
    try:
        hit = find(brain, name)
    except RepoError:
        return None
    if hit:
        return hit
    return next((rec for rec in list_local() if rec.get('folder_id') == folder.get('id')), None)


def _loss_on_delete(folder: str) -> tuple:
    """What deleting `folder` would throw away: ("dirty", 0) for uncommitted edits, ("unpushed", n) for commits
    GitHub lacks, ("", 0) when nothing would be lost."""
    if not Path(folder).is_dir():
        return '', 0
    if is_dirty(folder):
        return 'dirty', 0
    ahead = unpushed_count(folder)
    return ('unpushed', ahead) if ahead else ('', 0)


def _describe_loss(kind: str, count: int) -> str:
    if kind == 'dirty':
        return _say('còn sửa đổi chưa commit', 'has uncommitted changes')
    if kind == 'unpushed':
        return _say(
            f'còn {count} commit chưa đẩy lên GitHub', f'has {count} commit(s) not pushed to GitHub'
        )
    return ''


def _loss_reason(path: str) -> str:
    """Why deleting `path` would lose work; empty when it would not."""
    kind, count = _loss_on_delete(path)
    return _describe_loss(kind, count)


def _delete_worktree(clone_dir: str, worktree: str) -> None:
    if Path(clone_dir).is_dir():
        git(['worktree', 'remove', '--force', worktree], clone_dir, check=False)
        git(['worktree', 'prune'], clone_dir, check=False)
    if Path(worktree).exists():
        shutil.rmtree(worktree, ignore_errors=True)


def detach(sid: str, full_name: str, brain: str = '', force: bool = False) -> Dict[str, Any]:
    """Take a repo off ONE chat. The clone stays in the brain; the chat's worktree goes when that loses nothing."""
    repo_name = norm_full_name(full_name)
    wanted = repo_name.lower()
    folder = next(
        (f for f in _github_folders(sid) if str(f.get('repo') or '').lower() == wanted), None
    )
    if folder is None:
        return {'ok': True, 'detached': False}
    worktree = coding_store.worktree_thu_muc(sid, folder['id'])
    if worktree and not force:
        risk_kind, count = _loss_on_delete(worktree)
        if risk_kind:
            why = _describe_loss(risk_kind, count)
            # With the code the picker can ask "detach anyway?" on that row (force) instead of a dead end.
            raise RepoError(
                _say(
                    f'Chưa bỏ được {repo_name} khỏi cuộc trò chuyện: nhánh của cuộc này {why} (tại {worktree}).',
                    f"Cannot detach {repo_name}: this chat's branch {why} (at {worktree}).",
                ),
                code='work_at_risk',
                data={'full_name': repo_name, 'risk': risk_kind, 'count': count},
            )
    if worktree:
        _delete_worktree(folder['duong_dan'], worktree)
    coding_store.dat_worktree_thu_muc(sid, folder['id'], '')
    _unbind_folder(sid, folder['id'])
    return {'ok': True, 'detached': True}


def _retry_writable(remover, target, _exc):
    """Windows leaves git object files read-only: make the file writable and try once more."""
    try:
        os.chmod(target, 0o700)
        remover(target)
    except Exception:
        pass


def _delete_clone_dir(path: Path) -> None:
    target = path.resolve()
    # Deleting is confined to STATE_DIR/repos, so a hand-edited registry cannot aim rmtree anywhere else.
    if REPOS_DIR.resolve() in target.parents and target.exists():
        shutil.rmtree(target, ignore_errors=False, onerror=_retry_writable)


def remove_from_brain(
    brain: str, full_name: str, busy: Optional[List[str]] = None
) -> Dict[str, Any]:
    """Delete the local clone and all its worktrees; GitHub is never called (spec 5.3).

    Refuses, naming each place, while a job runs on it (`busy`) or while the clone or any worktree has
    uncommitted edits or commits GitHub lacks.
    """
    rec = _require_record(brain, full_name)
    problems = [_say(f'đang có việc chạy: {job}', f'a job is running: {job}') for job in busy or []]
    clone_loss = _loss_reason(rec['path'])
    if clone_loss:
        problems.append(f'{rec["path"]}: {clone_loss}')
    chats = coding_store.sessions_using(rec.get('folder_id') or '')
    for chat in chats:
        worktree = coding_store.worktree_thu_muc(chat, rec['folder_id'])
        loss = _loss_reason(worktree) if worktree else ''
        if loss:
            problems.append(f'{worktree}: {loss}')
    if problems:
        lead = _say('Chưa gỡ được, để khỏi mất việc: ', 'Not removed, to avoid losing work: ')
        raise RepoError(lead + '; '.join(problems))
    for chat in chats:
        worktree = coding_store.worktree_thu_muc(chat, rec['folder_id'])
        if worktree:
            _delete_worktree(rec['path'], worktree)
            coding_store.dat_worktree_thu_muc(chat, rec['folder_id'], '')
        _unbind_folder(chat, rec['folder_id'])
    _delete_clone_dir(Path(rec['path']))
    if rec.get('folder_id'):
        coding_store.bo_thu_muc(rec['folder_id'])
    _forget_record(rec['id'])
    return {'ok': True, 'removed': rec['full_name'], 'github_untouched': True}


# ------------------------------------------------------------------------------------------------
# Views for the dashboard and the prompt
# ------------------------------------------------------------------------------------------------
def session_repos(sid: str, brain: str = '') -> List[Dict[str, Any]]:
    """The chat's GitHub repos, each with this chat's worktree and branch."""
    rows = []
    for folder in _github_folders(sid):
        rec = _record_of_folder(brain, folder) or {}
        worktree = coding_store.worktree_thu_muc(sid, folder['id'])
        name = folder.get('repo') or rec.get('full_name') or ''
        default = rec.get('default_branch') or ''
        on_disk = bool(worktree) and Path(worktree).is_dir()
        rows.append(
            {
                'full_name': name,
                'folder_id': folder['id'],
                'clone': folder['duong_dan'],
                'worktree': worktree,
                'branch': coding_store.nhanh_hien_tai(worktree) if on_disk else '',
                'default_branch': default,
                'repo_id': rec.get('id') or '',
                'base_branch': session_base(sid, name) or default or 'main',
                'can_push': rec.get('can_push', True),
            }
        )
    return rows


def _restart_branch(
    sid: str, repo_name: str, repo: Dict[str, Any], worktree: str, base: str
) -> None:
    """Point the chat's branch at `base`, but only while the branch holds nothing of its own."""
    current_base = repo['base_branch']
    if is_dirty(worktree):
        raise RepoError(
            _say(
                f'{repo_name}: còn sửa đổi chưa lưu trong cuộc này, xong việc đó rồi đổi nhánh.',
                f'{repo_name}: this chat still has unsaved edits; finish that work before changing branch.',
            )
        )
    try:
        extra_commits = int(
            git_out(['rev-list', '--count', f'origin/{current_base}..HEAD'], worktree) or 0
        )
    except (RepoError, ValueError):
        extra_commits = 1
    if extra_commits:
        raise RepoError(
            _say(
                f'{repo_name}: nhánh của cuộc này đang có việc chưa merge vào {current_base}. '
                'Xong việc đó (hoặc mở cuộc trò chuyện mới) rồi đổi nhánh.',
                f"{repo_name}: this chat's branch has work not merged into {current_base} yet. "
                'Finish it (or start a new chat) before changing branch.',
            )
        )
    _fetch_branch(worktree, base)
    branch = coding_store.nhanh_hien_tai(worktree) or session_branch(sid)
    git(['checkout', '-q', '-B', branch, f'origin/{base}'], worktree, **CHECKOUT)
    git(['config', f'branch.{branch}.naotaBase', base], worktree, check=False)


def set_base(sid: str, brain: str, full_name: str, base: str) -> Dict[str, Any]:
    """Move this chat's work in one bound onto another new_base branch (spec 6, "Change branch" on the bound chip).

    Allowed only while the chat's branch is still empty: no unsaved edit and no commit missing from the current
    new_base (an open PR always has one). The branch then restarts from the new new_base and the next PR targets it.
    """
    repo_name = norm_full_name(full_name)
    new_base = norm_branch(base)
    bound = next(
        (r for r in session_repos(sid, brain) if r['full_name'].lower() == repo_name.lower()), None
    )
    if not bound:
        raise RepoError(
            _say(
                f'{repo_name} chưa gắn vào cuộc trò chuyện này.',
                f'{repo_name} is not attached to this chat.',
            )
        )
    if new_base == bound['base_branch']:
        return session_view(sid, brain)
    if new_base not in branches(repo_name)['items']:
        raise RepoError(
            _say(
                f'Không thấy nhánh {new_base} trên GitHub.',
                f'Branch {new_base} does not exist on GitHub.',
            )
        )
    worktree = bound.get('worktree') or ''
    if worktree and Path(worktree).is_dir():
        _restart_branch(sid, repo_name, bound, worktree, new_base)
    default = bound.get('default_branch') or 'main'
    _set_session_base(sid, repo_name, '' if new_base == default else new_base)
    return session_view(sid, brain)


def session_view(sid: str, brain: str = '') -> Dict[str, Any]:
    return {'ok': True, 'repos': session_repos(sid, brain)}


def local_view(brain: str) -> List[Dict[str, Any]]:
    rows = []
    for rec in list_local(brain):
        chats = coding_store.sessions_using(rec.get('folder_id') or '')
        rows.append(
            {
                'full_name': rec['full_name'],
                'path': rec['path'],
                'exists': Path(rec['path']).is_dir(),
                'default_branch': rec.get('default_branch') or '',
                'chats': len(chats),
                'auto_merge': auto_merge_on(rec),
                'review': review_settings(rec),
                'fetched_at': rec.get('fetched_at') or 0,
            }
        )
    return rows


def prompt_block(sid: str, brain: str = '') -> str:
    """Prompt lines naming the chat's GitHub attached and where to edit them; "" when none is attached.

    The wording stays Vietnamese like the other coding blocks (docs/quy-uoc-dev.md: prompts are not translated).
    """
    try:
        attached = [entry for entry in session_repos(sid, brain) if entry.get('worktree')]
    except Exception:
        return ''
    if not attached:
        return ''
    lines = ['', '# === REPO GITHUB CỦA CUỘC TRÒ CHUYỆN NÀY ===']
    for entry in attached:
        branch = entry['branch'] or session_branch(sid)
        origin_branch = entry.get('base_branch') or entry['default_branch'] or 'main'
        lines.append(
            f'- {entry["full_name"]}: sửa trong {entry["worktree"]} (nhánh {branch}, tách từ {origin_branch})'
        )
    lines.append(
        'Chỉ sửa trong các thư mục trên, KHÔNG sửa bản clone gốc. KHÔNG tự `git push`, '
        'không tự merge, không đổi remote: việc đẩy lên GitHub do Naota làm.'
    )
    lines.append(
        'Trước khi kết thúc lượt có sửa code: tự chạy test và lint của repo. Sửa lỗi thì '
        'viết hoặc chạy một test TÁI HIỆN lỗi trước (đỏ), sửa, rồi chạy lại đúng test đó cho '
        'xanh. KHÔNG bỏ qua, xoá hay nới test, không sửa workflow CI để cho xanh. Sau mỗi lượt '
        'Naota tự chạy bộ kiểm tra của repo; xanh thì Naota tự commit, đẩy lên nhánh của cuộc '
        'này, mở PR và theo dõi CI. CI đỏ thì Naota mở một lượt sửa kèm log, tối đa 3 vòng. CI '
        'xanh thì Naota tự merge nếu repo bật tự merge (mặc định bật).'
    )
    lines.extend(_ship_status_lines(sid, attached))
    # Spec 7.1: the repo's own rules reach every engine, not only those that read CLAUDE.md themselves.
    # Spec 13.1: plus learned Naota wrote down for the repo after real failures (stored in the brain).
    try:
        import github_gate
        import github_work

        for entry in attached:
            learned = github_work.read_lessons(brain, entry['full_name'])
            if learned:
                lines.append(
                    f'Bài học đã ghi cho repo {entry["full_name"]} (từ lỗi thật trước đây):'
                )
                lines.extend(f'- {lesson}' for lesson in learned)
            rules = github_gate.repo_rules(entry['worktree'])
            if rules['files']:
                where = ', '.join(rules['files'])
                lines.append(f'Luật của repo {entry["full_name"]} (đọc đủ ở: {where}):')
                lines.append(rules['text'])
    except Exception:
        pass
    return '\n'.join(lines) + '\n'


def _ship_status_lines(sid: str, repos: List[Dict[str, Any]]) -> List[str]:
    """What GitHub actually holds for this chat right now, from github_work's store and not from earlier replies.

    Without this the model guessed: told to "push it" after a failed push, it claimed it was not allowed to and
    offered to edit code just to set off a push."""
    try:
        import github_work

        notes = []
        for entry in repos:
            state = github_work.st().get(sid, entry['full_name']) or {}
            if not state:
                continue
            name = entry['full_name']
            if github_work.ship_failed(state):
                notes.append(
                    f'Trạng thái {name}: code đã commit trên máy nhưng CHƯA lên GitHub. Lý do: '
                    f'{state.get("stuck_reason") or "?"} Không cần sửa code hay làm lại gì để đẩy: '
                    'Naota tự đẩy lại ngay sau lượt này, định kỳ vài phút một lần, và ngay khi '
                    'GitHub được kết nối lại; nút Đẩy lại ở bảng GitHub của cuộc này cũng được.'
                )
            elif state.get('pr_number'):
                stuck = ''
                if state.get('exec') == 'stuck' and state.get('stuck_reason'):
                    stuck = f', đang kẹt: {state["stuck_reason"]}'
                notes.append(
                    f'Trạng thái {name}: nhánh {state.get("branch")}, PR #{state["pr_number"]} '
                    f'{state.get("pr_url") or ""}, CI {state.get("ci")}, PR {state.get("integ")}{stuck}.'
                )
        if notes:
            notes.append(
                'Người dùng bảo đẩy lên hay merge thì nói đúng trạng thái trên và việc Naota sẽ '
                'làm tiếp; KHÔNG nói là mình không được làm, KHÔNG bảo họ tự chạy git, KHÔNG đề '
                'nghị sửa code chỉ để kích hoạt việc đẩy.'
            )
        return notes
    except Exception:
        return []


def forget_session(sid: str) -> Dict[str, Any]:
    """A chat was deleted: remove its worktrees that hold nothing unsaved; keep the others and report them.

    A worktree with work left in it stays on disk deliberately, since deleting a chat must never delete code.
    Either way the branch remains in the clone, so the work can still be reached from the repo.
    """
    kept_paths: List[str] = []
    for folder in _github_folders(sid):
        worktree = coding_store.worktree_thu_muc(sid, folder['id'])
        if not worktree:
            continue
        if _loss_reason(worktree):
            kept_paths.append(worktree)
            continue
        _delete_worktree(folder['duong_dan'], worktree)
        coding_store.dat_worktree_thu_muc(sid, folder['id'], '')
    _drop_chat_entry('seeded', sid)
    if not kept_paths:
        coding_store.xoa_rang_buoc(sid)
        _drop_chat_entry('bases', sid)
    return {'kept': kept_paths}


def _clean_checks(checks: List[Dict[str, str]]) -> List[Dict[str, str]]:
    cleaned = []
    for item in checks:
        item = item or {}
        command = str(item.get('run') or '').strip()
        if not command:
            continue
        label = str(item.get('name') or command.splitlines()[0])[:80]
        cleaned.append({'name': label, 'run': command[:2000]})
    return cleaned[:30]


def set_checks(
    brain: str, full_name: str, checks: Optional[List[Dict[str, str]]]
) -> Dict[str, Any]:
    """Store the repo's local check commands; None returns to the suggested ones."""
    rec = _require_record(brain, full_name)
    if checks is None:
        rec.pop('checks', None)
    else:
        rec['checks'] = _clean_checks(checks)
    _put(rec)
    return get_checks(brain, full_name)


def get_checks(brain: str, full_name: str) -> Dict[str, Any]:
    rec = _require_record(brain, full_name)
    import github_gate

    suggested = github_gate.suggest_checks(rec['path']) if Path(rec['path']).is_dir() else []
    saved = rec.get('checks')
    custom = isinstance(saved, list)
    return {
        'full_name': rec['full_name'],
        'custom': custom,
        'checks': saved if custom else suggested,
        'suggested': suggested,
    }


def auto_merge_on(rec: Dict[str, Any]) -> bool:
    """Spec 11.1: a green CI merges by itself unless the repo's switch is off. On by default."""
    return rec.get('auto_merge', True) is not False


def set_auto_merge(brain: str, full_name: str, on: bool) -> Dict[str, Any]:
    rec = _require_record(brain, full_name)
    rec['auto_merge'] = bool(on)
    _put(rec)
    return {'full_name': rec['full_name'], 'auto_merge': bool(on)}


def review_settings(rec: Dict[str, Any]) -> Dict[str, Any]:
    """Cross review for one repo ("the person decides, not Naota"). Off by default; when on, Naota reviews each
    green commit before merging, with `provider` when one is pinned, otherwise with the background model."""
    stored = rec.get('review')
    if not isinstance(stored, dict):
        stored = {}
    return {'on': stored.get('on') is True, 'provider': str(stored.get('provider') or '')}


def set_review(brain: str, full_name: str, on: bool, provider: str = '') -> Dict[str, Any]:
    rec = _require_record(brain, full_name)
    rec['review'] = {'on': bool(on), 'provider': str(provider or '').strip()[:64]}
    _put(rec)
    return {'full_name': rec['full_name'], 'review': review_settings(rec)}
