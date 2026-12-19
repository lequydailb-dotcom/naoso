"""Small GitHub REST client behind GitHub-in-chat (spec github-trong-chat-spec).

It lives in Naota's own server rather than behind an MCP connector because the spec (4.1) wants
every GitHub conversation in our code: status icons and each step after a push are driven by what
GitHub answers, never by what a model claims it did. It is part of the core too (5.1): no Store
pack, no outside MCP.

Ground rules:
- Synchronous and small, standard library plus httpx (already required). Callers run it in a
  worker thread.
- The API base comes from `NAOTA_GITHUB_API` or the `base` argument, so tests talk to a local
  fake and never to api.github.com.
- The token never appears in a log line or an exception. Errors carry the HTTP status and
  GitHub's own `message`, which is what someone needs to fix a token or a permission.
- No FastAPI and no import of main, so it can be tested alone.
"""

from __future__ import annotations

import os
from typing import Any, Callable, Dict, Iterator, List, Optional

import httpx

DEFAULT_BASE = 'https://api.github.com'
TIMEOUT = 20.0
# Repo listing uses pages of 100. Three pages are plenty for anyone working with GitHub by hand;
# beyond 300 repos the search box finds the rest (the list is ordered by latest push).
MAX_REPO_PAGES = 3

_PAGE_SIZE = 100
_API_VERSION = '2022-11-28'
_READY_FOR_REVIEW = (
    'mutation($id: ID!) { markPullRequestReadyForReview(input: {pullRequestId: $id}) '
    '{ clientMutationId } }'
)


class GitHubError(Exception):
    """A GitHub call that failed. Safe to display: status and GitHub's message, never the token."""

    def __init__(self, status: int, message: str):
        text = f'GitHub {status}: {message}' if status else message
        super().__init__(text)
        self.status = status
        self.message = message


def api_base() -> str:
    configured = os.environ.get('NAOTA_GITHUB_API') or DEFAULT_BASE
    return configured.rstrip('/')


def _error_text(response: httpx.Response) -> str:
    """GitHub's explanation of a failed call: `message`, plus the first entry of `errors`."""
    try:
        payload = response.json()
        summary = str(payload.get('message') or '')
        problems = payload.get('errors')
        if not isinstance(problems, list) or not problems:
            return summary
        first = problems[0]
        detail = first.get('message') if isinstance(first, dict) else str(first)
        if not detail:
            return summary
        return f'{summary} ({detail})' if summary else str(detail)
    except Exception:
        return (response.text or '')[:200]


def _as_list(body: Any) -> Optional[list]:
    return body if isinstance(body, list) else None


def _verb(method: str):
    """Build the `get` / `post` / `put` / `patch` shortcut for one HTTP method."""

    def shortcut(self, path: str, **kw):
        return self.request(method, path, **kw)

    shortcut.__name__ = method.lower()
    return shortcut


class GitHub:
    """A token and a base URL. Cheap to create, so make a fresh one for each operation."""

    def __init__(self, token: str, base: Optional[str] = None, timeout: float = TIMEOUT):
        self.token = (token or '').strip()
        self.base = (base or api_base()).rstrip('/')
        self.timeout = timeout

    # Transport.
    def _headers(self, accept: Optional[str] = None) -> Dict[str, str]:
        headers = {
            'Accept': accept or 'application/vnd.github+json',
            'X-GitHub-Api-Version': _API_VERSION,
            'User-Agent': 'naota',
        }
        token = self.token
        if token:
            headers['Authorization'] = 'Bearer ' + token
        return headers

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict] = None,
        json: Any = None,
        accept: Optional[str] = None,
        raw: bool = False,
    ):
        target = path if path.startswith('http') else self.base + path
        headers = self._headers(accept)
        try:
            with httpx.Client(timeout=self.timeout, follow_redirects=True) as session:
                reply = session.request(method, target, params=params, json=json, headers=headers)
        except httpx.HTTPError as exc:
            reason = f'cannot reach GitHub ({type(exc).__name__})'
            raise GitHubError(0, reason) from None
        if reply.status_code >= 400:
            raise GitHubError(reply.status_code, _error_text(reply) or reply.reason_phrase)
        if raw:
            return reply
        if reply.status_code == 204 or not reply.content:
            return None
        try:
            return reply.json()
        except ValueError:
            return reply.text

    get = _verb('GET')
    post = _verb('POST')
    put = _verb('PUT')
    patch = _verb('PATCH')

    def _batches(
        self,
        path: str,
        pages: int,
        rows: Callable[[Any], Optional[list]] = _as_list,
        extra: Optional[dict] = None,
    ) -> Iterator[list]:
        """Yield page after page of `path`; stop at a short page or when `rows` gives None."""
        for page in range(1, pages + 1):
            query = {'per_page': _PAGE_SIZE, 'page': page}
            query.update(extra or {})
            batch = rows(self.get(path, params=query))
            if batch is None:
                return
            yield batch
            if len(batch) < _PAGE_SIZE:
                return

    # The account and its repositories.
    def user(self) -> Dict[str, Any]:
        """The account behind the token, with the classic-token scopes when GitHub sends them."""
        reply = self.request('GET', '/user', raw=True)
        account = reply.json()
        header = reply.headers.get('x-oauth-scopes')
        if header is None:
            account['_scopes'] = None
        else:
            account['_scopes'] = [part.strip() for part in header.split(',') if part.strip()]
        return account

    def repos(self) -> List[Dict[str, Any]]:
        listing = dict(sort='pushed', affiliation='owner,collaborator,organization_member')
        found: List[Dict[str, Any]] = []
        for batch in self._batches('/user/repos', MAX_REPO_PAGES, extra=listing):
            found.extend(batch)
        return found

    def repo(self, full_name: str) -> Dict[str, Any]:
        return self.get('/repos/' + full_name)

    # Pull requests.
    def find_pull(self, full_name: str, head_branch: str) -> Optional[Dict[str, Any]]:
        owner, _, _ = full_name.partition('/')
        query = {'head': owner + ':' + head_branch, 'state': 'all', 'per_page': 10}
        candidates = _as_list(self.get(f'/repos/{full_name}/pulls', params=query)) or []
        matching = (
            pull for pull in candidates if (pull.get('head') or {}).get('ref') == head_branch
        )
        return next(matching, None)

    def create_pull(
        self,
        full_name: str,
        head: str,
        base: str,
        title: str,
        body: str,
        draft: bool = False,
    ) -> Dict[str, Any]:
        fields = dict(head=head, base=base, title=title, body=body, draft=draft)
        return self.post(f'/repos/{full_name}/pulls', json=fields)

    def _pull_path(self, full_name: str, number: int, tail: str = '') -> str:
        return f'/repos/{full_name}/pulls/{int(number)}{tail}'

    def pull(self, full_name: str, number: int) -> Dict[str, Any]:
        return self.get(self._pull_path(full_name, number))

    def mark_ready(self, full_name: str, pull_node_id: str) -> None:
        """Turn a draft into ready for review; only GraphQL can do that, REST has no endpoint."""
        self.post('/graphql', json={'query': _READY_FOR_REVIEW, 'variables': {'id': pull_node_id}})

    def merge_pull(self, full_name: str, number: int, sha: str, method: str) -> Dict[str, Any]:
        choice = {'sha': sha, 'merge_method': method}
        return self.put(self._pull_path(full_name, number, '/merge'), json=choice)

    def update_branch(self, full_name: str, number: int, expected_head: str) -> None:
        """Bring the base branch into the PR branch, for protection rules that want it current."""
        target = self._pull_path(full_name, number, '/update-branch')
        self.put(target, json={'expected_head_sha': expected_head})

    def comment(self, full_name: str, number: int, body: str) -> None:
        thread = f'/repos/{full_name}/issues/{int(number)}/comments'
        self.post(thread, json=dict(body=body))

    # Checks, statuses, branches and Actions jobs.
    def check_runs(self, full_name: str, sha: str) -> List[Dict[str, Any]]:
        def runs_of(body: Any) -> list:
            return (body or {}).get('check_runs') or []

        found: List[Dict[str, Any]] = []
        for batch in self._batches(f'/repos/{full_name}/commits/{sha}/check-runs', 3, runs_of):
            found.extend(batch)
        return found

    def statuses(self, full_name: str, sha: str) -> List[Dict[str, Any]]:
        combined = self.get(f'/repos/{full_name}/commits/{sha}/status') or {}
        return list(combined.get('statuses') or [])

    def required_checks(self, full_name: str, branch: str) -> Optional[List[str]]:
        """Required check names on a branch; None when the token may not read branch protection."""
        path = f'/repos/{full_name}/branches/{branch}/protection/required_status_checks'
        try:
            rules = self.get(path) or {}
        except GitHubError as exc:
            # 404 means no protection, so nothing is formally required; 403 and others: unknown.
            return [] if exc.status == 404 else None
        names = list(rules.get('contexts') or [])
        for entry in rules.get('checks') or []:
            name = entry.get('context') if isinstance(entry, dict) else None
            if name and name not in names:
                names.append(name)
        return names

    def branches(self, full_name: str) -> List[str]:
        """Branch names in GitHub's order, paged, at most 1000."""
        names: List[str] = []
        for batch in self._batches(f'/repos/{full_name}/branches', 10):
            for entry in batch:
                if isinstance(entry, dict) and entry.get('name'):
                    names.append(str(entry.get('name')))
        return names

    def branch_sha(self, full_name: str, branch: str) -> str:
        """Latest commit of a branch, or "" when the branch does not exist."""
        try:
            info = self.get(f'/repos/{full_name}/branches/{branch}') or {}
        except GitHubError as exc:
            if exc.status != 404:
                raise
            return ''
        head = info.get('commit') or {}
        return str(head.get('sha') or '')

    def job_log(self, full_name: str, job_id: int, strict: bool = False) -> str:
        """Plain-text log of one Actions job, "" when GitHub has none. With `strict` the
        GitHubError is raised instead, so a caller can tell a token without Actions access (403)
        from a job that never ran (404/410)."""
        path = f'/repos/{full_name}/actions/jobs/{int(job_id)}/logs'
        try:
            reply = self.request('GET', path, raw=True)
        except GitHubError:
            if strict:
                raise
            return ''
        return reply.text or ''

    def rerun_job(self, full_name: str, job_id: int) -> None:
        job = f'/repos/{full_name}/actions/jobs/{int(job_id)}'
        self.post(job + '/rerun')
