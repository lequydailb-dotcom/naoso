"""Link the brain backup to the GitHub account Naota already holds (asked for on 20/11/2026).

Once the Connections page shows @login, the backup card should not ask for a pasted URL and a
hand-made token any more. This module gives the card five things:

- `effective_token(section)` / `token_source(section)`: which token a sync really runs on. A backup
  marked `use_github`, or one with a URL but no token of its own, borrows the connection's token
  (an app sign-in token never expires). A token pasted by hand keeps priority otherwise, so a manual
  setup goes on working as before.
- `repos()`: private repos the connection may push to, in GitHub's order (latest push first).
  Public repos are left out on purpose: a brain carries notes, memories and figures.
- `link(full_name)`: save that repo as the backup target and turn automatic sync on. The address
  is taken from GitHub's `clone_url`, which keeps Enterprise hosts and the test fake working.
- `create(name)`: open a new private repo. An app sign-in lacks the Administration permission and
  gets 403, so the reply then carries `manual`: a prefilled github.com/new link plus, for app
  sign-ins, the page that grants Naota access. Nobody has to make a token by hand.
- `unlink()`: stop syncing without touching anything on GitHub.

Only the standard library and github_api; it never imports main or FastAPI, so tests load it alone.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List
from urllib.parse import quote

import localefmt
from github_api import GitHub, GitHubError

DEFAULT_NAME = 'naota-brain-backup'
_REPO_DESCRIPTION = 'Naota brain backup'
_VALID_REPO_NAME = re.compile(r'^[A-Za-z0-9._-]{1,100}$')


class BackupLinkError(Exception):
    """Message safe to show the person as it is: already translated, never holds a token."""


def _say(vietnamese: str, english: str) -> str:
    return localefmt.chu(vietnamese, english)


def _settings_module():
    # Imported late: config pulls in a lot and the test sets NAOTA_STATE_DIR first.
    import config

    return config


def _connection():
    # The GitHub connection module, loaded on first use like config.
    import github_repos as connection

    return connection


def _pasted_token(section: Dict[str, Any]) -> str:
    return str(section.get('token') or '').strip()


def _connection_token() -> str:
    try:
        return _connection().token() or ''
    except Exception:
        return ''


def _pasted_wins(section: Dict[str, Any]) -> bool:
    return bool(_pasted_token(section)) and not section.get('use_github')


def effective_token(section: Dict[str, Any]) -> str:
    """The token a sync of this `backup` section would use; empty when nothing is available."""
    section = section or {}
    if _pasted_wins(section):
        return _pasted_token(section)
    return _connection_token() or _pasted_token(section)


def token_source(section: Dict[str, Any]) -> str:
    """Name the origin of that token: "github", "token" (pasted) or "" when there is none."""
    section = section or {}
    if _pasted_wins(section):
        return 'token'
    if _connection_token():
        return 'github'
    return 'token' if _pasted_token(section) else ''


def ready(section: Dict[str, Any]) -> bool:
    """True when a sync can start: the section names a repo and some token exists."""
    section = section or {}
    has_repo = bool(str(section.get('repo_url') or '').strip())
    return has_repo and bool(effective_token(section))


def _api() -> GitHub:
    connection = _connection()
    try:
        return connection.client()
    except connection.RepoError as exc:
        raise BackupLinkError(str(exc))


def _writable(repo: Dict[str, Any]) -> bool:
    # GitHub omits `permissions` for some tokens; treat a missing entry as writable.
    return bool((repo.get('permissions') or {}).get('push', True))


def _picker_entry(repo: Dict[str, Any]) -> Dict[str, Any]:
    return dict(
        full_name=str(repo.get('full_name') or ''),
        private=bool(repo.get('private')),
        pushed_at=repo.get('pushed_at') or '',
        default_branch=repo.get('default_branch') or '',
        description=(repo.get('description') or '')[:140],
        can_push=_writable(repo),
    )


def repos() -> List[Dict[str, Any]]:
    """Private, writable repos of the connected account, kept in the order GitHub sends them."""
    try:
        listing = _api().repos()
    except GitHubError as exc:
        raise BackupLinkError(
            _say(
                f'Không lấy được danh sách repository: {exc}', f'Could not list repositories: {exc}'
            )
        )
    picked = []
    for repo in listing:
        if not isinstance(repo, dict) or not repo.get('private'):
            continue
        entry = _picker_entry(repo)
        if entry['full_name'] and entry['can_push']:
            picked.append(entry)
    return picked


def _remote_url(repo: Dict[str, Any]) -> str:
    clone = str(repo.get('clone_url') or '').strip()
    if not clone:
        return 'https://github.com/' + str(repo.get('full_name') or '')
    if clone.startswith('https://') and clone.endswith('.git'):
        return clone[: -len('.git')]
    return clone


def _store_link(repo: Dict[str, Any]) -> Dict[str, Any]:
    url = _remote_url(repo)
    branch = str(repo.get('default_branch') or '').strip() or 'main'
    section = dict(repo_url=url, use_github=True, enabled=True, branch=branch)
    _settings_module().update_settings({'backup': section})
    return dict(full_name=str(repo.get('full_name') or ''), repo_url=url, branch=branch)


def link(full_name: str) -> Dict[str, Any]:
    """Make `owner/name` (a private repo the account can write to) the backup and turn auto sync on."""
    wanted = str(full_name or '').strip().strip('/')
    if wanted.count('/') != 1:
        raise BackupLinkError(_say('Tên repository không hợp lệ.', 'Invalid repository name.'))
    try:
        repo = _api().repo(wanted)
    except GitHubError as exc:
        if exc.status != 404:
            raise BackupLinkError(
                _say(f'Không đọc được repository: {exc}', f'Could not read the repository: {exc}')
            )
        raise BackupLinkError(
            _say(
                f'Naota không thấy repository {wanted}. Kiểm tra tên, hoặc cho Naota quyền vào repo đó.',
                f'Naota cannot see the repository {wanted}. Check the name, or give Naota access to it.',
            )
        )
    if not repo.get('private'):
        raise BackupLinkError(
            _say(
                'Repository này đang công khai. Brain có ghi chú và số liệu riêng, chỉ dùng repository riêng tư.',
                'This repository is public. A brain holds private notes and numbers: use a private repository.',
            )
        )
    if not _writable(repo):
        raise BackupLinkError(
            _say(
                'Tài khoản này không có quyền ghi vào repository đó.',
                'This account cannot write to that repository.',
            )
        )
    return _store_link(repo)


def manual_steps(name: str = DEFAULT_NAME) -> Dict[str, Any]:
    """Hand-made fallback: a github.com/new form already filled in, plus the access page for app sign-ins."""
    status = _connection().status()
    query = '&'.join(
        (f'name={quote(name)}', 'visibility=private', 'description=' + quote(_REPO_DESCRIPTION))
    )
    from_app = status.get('source') == 'app'
    return dict(
        manual=True,
        new_url='https://github.com/new?' + query,
        name=name,
        install_url=status.get('install_url') if from_app else '',
    )


def _name_taken(name: str) -> Dict[str, Any]:
    # 422 means the account already owns that name, usually the repo another machine created.
    # Link it when it qualifies; otherwise explain instead of guessing.
    login = str(_connection().status().get('login') or '')
    if not login:
        raise BackupLinkError(
            _say(
                f'Tài khoản đã có repository tên {name}. Chọn nó trong danh sách.',
                f'The account already has a repository named {name}. Pick it from the list.',
            )
        )
    try:
        linked = link(f'{login}/{name}')
    except BackupLinkError as why:
        raise BackupLinkError(
            _say(
                f'Tài khoản đã có repository tên {name}. {why}',
                f'The account already has a repository named {name}. {why}',
            )
        )
    linked['existing'] = True
    return linked


def create(name: str = DEFAULT_NAME) -> Dict[str, Any]:
    """Open a private repo and link it; answer with `manual` steps when GitHub will not create it."""
    repo_name = str(name or '').strip() or DEFAULT_NAME
    if repo_name in ('.', '..') or not _VALID_REPO_NAME.match(repo_name):
        raise BackupLinkError(
            _say(
                'Tên repository chỉ gồm chữ, số, dấu chấm, gạch nối và gạch dưới.',
                'A repository name can only hold letters, digits, dots, hyphens and underscores.',
            )
        )
    api = _api()
    body = dict(name=repo_name, private=True, auto_init=False, description=_REPO_DESCRIPTION)
    try:
        made = api.post('/user/repos', json=body)
    except GitHubError as exc:
        if exc.status == 422:
            return _name_taken(repo_name)
        if exc.status in (401, 403, 404):
            return manual_steps(repo_name)
        raise BackupLinkError(
            _say(
                f'GitHub không tạo được repository: {exc}',
                f'GitHub could not create the repository: {exc}',
            )
        )
    if isinstance(made, dict) and made.get('full_name'):
        linked = _store_link(made)
        linked['created'] = True
        return linked
    return manual_steps(repo_name)


def unlink() -> Dict[str, Any]:
    """Forget the repo and switch auto sync off; the repo on GitHub and any pasted token stay as they are."""
    off = dict(repo_url='', use_github=False, enabled=False)
    _settings_module().update_settings({'backup': off})
    return dict(unlinked=True)
