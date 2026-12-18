"""A fake GitHub for the GitHub-in-chat tests: a local HTTP server plus bare git repos as remotes.

Nothing here reaches github.com. Tests point Naota at it with `NAOTA_GITHUB_API=<server url>`.
Every fake repo's `clone_url` is a bare repo on disk, so clone, fetch and push are real git
operations.

The server implements only the part of the REST API that github_api.py calls: user, repos, pulls
(create, find, review, merge), check runs and statuses per commit, required checks, job logs and
reruns, and the GraphQL mutation that makes a draft PR ready. Tests drive CI by setting check runs
per SHA with `set_checks`."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

GOOD_TOKEN = 'ghp_faketoken_0123456789abcdef'


def git(args, cwd, check=True):
    return subprocess.run(
        ['git'] + list(args),
        cwd=cwd,
        capture_output=True,
        text=True,
        check=check,
        env={**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'LC_ALL': 'C'},
    )


class FakeGitHub:
    def __init__(self, scopes='repo, workflow', login='tester'):
        self.root = Path(tempfile.mkdtemp(prefix='fake-gh-'))
        self.repos = {}
        self.pulls = {}
        self.checks = {}
        self.statuses = {}
        self.required = {}
        self.logs = {}
        self.reruns = []
        self.log_status = {}
        self.rerun_status = None
        self.ready_status = None
        self.calls = []
        self.comments = []
        self.scopes = scopes
        self.login = login
        self.token = GOOD_TOKEN

        self.device = {
            # Device-flow sign-in: the first poll answers authorization_pending, and `slow_down` follows when
            # `slow` is set; `deny` ends with access_denied.
            'pending': 1,
            'slow': False,
            'deny': False,
            'expires_in': 0,
            'refresh_token': '',
            'refreshed_token': '',
            'client_ids': [],
            'polls': 0,
        }
        # Value served by /user/installations.
        self.installs = 1

        # False makes POST /user/repos answer 403, like a "Sign in with GitHub" token that lacks the
        # Administration permission.
        self.can_create = True
        self.lock = threading.Lock()
        handler = self._handler()
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}'

    def close(self):
        self.server.shutdown()
        if getattr(self, 'git_server', None):
            self.git_server.shutdown()

    def add_repo(self, full_name, default_branch='main', files=None, private=False, push=True):
        bare_dir = self.root / (full_name.replace('/', '__') + '.git')
        git(['init', '-q', '--bare', '-b', default_branch, str(bare_dir)], self.root)
        seed_dir = Path(tempfile.mkdtemp(prefix='fake-seed-'))
        git(['init', '-q', '-b', default_branch], seed_dir)
        git(['config', 'user.email', 'seed@test'], seed_dir)
        git(['config', 'user.name', 'Seed'], seed_dir)
        for name, text in (files or {'README.md': 'hello\n'}).items():
            target = seed_dir / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding='utf-8')
        git(['add', '-A'], seed_dir)
        git(['commit', '-q', '-m', 'init'], seed_dir)
        git(['remote', 'add', 'origin', str(bare_dir)], seed_dir)
        git(['push', '-q', 'origin', default_branch], seed_dir)
        self.repos[full_name] = {
            'full_name': full_name,
            'default_branch': default_branch,
            'private': private,
            'clone_url': bare_dir.as_uri(),
            'bare': str(bare_dir),
            'permissions': {'push': push, 'pull': True, 'admin': False},
            'description': '',
        }
        self.pulls.setdefault(full_name, [])
        return bare_dir

    # A repo with no commit yet, as GitHub creates it when auto_init is off.
    def add_empty_repo(self, full_name, private=True, push=True):
        bare_dir = self.root / (full_name.replace('/', '__') + '.git')
        git(['init', '-q', '--bare', '-b', 'main', str(bare_dir)], self.root)
        self.repos[full_name] = {
            'full_name': full_name,
            'default_branch': 'main',
            'private': private,
            'clone_url': bare_dir.as_uri(),
            'bare': str(bare_dir),
            'permissions': {'push': push, 'pull': True, 'admin': True},
            'description': '',
        }
        self.pulls.setdefault(full_name, [])
        return bare_dir

    # Serve the repo the way github.com serves a private one (clone needs credentials); returns the
    # new clone URL.
    def serve_private(self, full_name):
        repo_state = self.repos[full_name]
        git(['config', 'uploadpack.allowFilter', 'true'], repo_state['bare'])
        git(['config', 'uploadpack.allowAnySHA1InWant', 'true'], repo_state['bare'])
        if not getattr(self, 'git_server', None):
            self.git_requests = []
            self.git_server = ThreadingHTTPServer(('127.0.0.1', 0), self._git_handler())
            threading.Thread(target=self.git_server.serve_forever, daemon=True).start()
        repo_state['private'] = True
        repo_state['clone_url'] = (
            f"http://127.0.0.1:{self.git_server.server_address[1]}/{Path(repo_state['bare']).name}"
        )
        return repo_state['clone_url']

    def _git_handler(self):
        outer = self
        want = base64.b64encode(f'x-access-token:{self.token}'.encode()).decode()

        class GitHandler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _serve(self):
                scheme, _, cred = (self.headers.get('Authorization') or '').partition(' ')
                ok = scheme.lower() == 'basic' and cred.strip() == want
                outer.git_requests.append((self.path, ok))
                req_body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
                if not ok:
                    self.send_response(401)
                    self.send_header('WWW-Authenticate', 'Basic realm="fake github"')
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                parsed = urlparse(self.path)
                env = {
                    **os.environ,
                    'GIT_PROJECT_ROOT': str(outer.root),
                    'GIT_HTTP_EXPORT_ALL': '1',
                    'REQUEST_METHOD': self.command,
                    'PATH_INFO': parsed.path,
                    'QUERY_STRING': parsed.query,
                    'CONTENT_TYPE': self.headers.get('Content-Type') or '',
                    'CONTENT_LENGTH': str(len(req_body)),
                    'REMOTE_USER': outer.login,
                    'REMOTE_ADDR': '127.0.0.1',
                }
                for header, var in (
                    ('Content-Encoding', 'HTTP_CONTENT_ENCODING'),
                    ('Git-Protocol', 'GIT_PROTOCOL'),
                ):
                    if self.headers.get(header):
                        env[var] = self.headers[header]
                out = subprocess.run(
                    ['git', 'http-backend'], input=req_body, capture_output=True, env=env
                ).stdout
                head_part, _, payload = out.partition(b'\r\n\r\n')
                run_status, headers = 200, []
                for line in head_part.decode('latin-1').split('\r\n'):
                    key, _, value = line.partition(':')
                    if key.lower() == 'status':
                        run_status = int(value.split()[0])
                    elif key:
                        headers.append((key, value.strip()))
                self.send_response(run_status)
                for key, value in headers:
                    self.send_header(key, value)
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = _serve

        return GitHandler

    # A second branch one commit ahead of the default branch.
    def add_branch(self, full_name, branch, filename='BRANCH.md', text='branch\n'):
        repo_state = self.repos[full_name]
        seed_dir = Path(tempfile.mkdtemp(prefix='fake-branch-'))
        git(['clone', '-q', repo_state['bare'], str(seed_dir)], self.root)
        git(['config', 'user.email', 'other@test'], seed_dir)
        git(['config', 'user.name', 'Other'], seed_dir)
        git(['checkout', '-q', '-b', branch], seed_dir)
        (seed_dir / filename).write_text(text, encoding='utf-8')
        git(['add', '-A'], seed_dir)
        git(['commit', '-q', '-m', f'on {branch}'], seed_dir)
        git(['push', '-q', 'origin', branch], seed_dir)

    def branch_sha(self, full_name, branch):
        r = git(['rev-parse', f'refs/heads/{branch}'], self.repos[full_name]['bare'], check=False)
        return r.stdout.strip() if r.returncode == 0 else ''

    # Simulates someone else landing a commit on the default branch, so the PR base has moved.
    def push_to_default(self, full_name, filename, text):
        repo_state = self.repos[full_name]
        seed_dir = Path(tempfile.mkdtemp(prefix='fake-other-'))
        git(['clone', '-q', repo_state['bare'], str(seed_dir)], self.root)
        git(['config', 'user.email', 'other@test'], seed_dir)
        git(['config', 'user.name', 'Other'], seed_dir)
        (seed_dir / filename).write_text(text, encoding='utf-8')
        git(['add', '-A'], seed_dir)
        git(['commit', '-q', '-m', f'other change {filename}'], seed_dir)
        git(['push', '-q', 'origin', repo_state['default_branch']], seed_dir)

    def set_checks(self, commit_sha, runs):
        out = []
        for i, r in enumerate(runs):
            name, run_status, conclusion = r[0], r[1], r[2]
            job_id = r[3] if len(r) > 3 else 1000 + len(self.checks) * 10 + i
            out.append(
                {
                    'id': job_id,
                    'name': name,
                    'status': run_status,
                    'conclusion': conclusion,
                    'details_url': f'https://github.com/x/actions/runs/1/job/{job_id}',
                    'html_url': f'https://github.com/x/actions/runs/1/job/{job_id}',
                    'app': {'slug': 'github-actions'},
                }
            )
        self.checks[commit_sha] = out

    # Merging is done in the bare repo with real git, so tests see real merge results.
    def _merge(self, full_name, pull, verb):
        repo_state = self.repos[full_name]
        seed_dir = Path(tempfile.mkdtemp(prefix='fake-merge-'))
        git(['clone', '-q', repo_state['bare'], str(seed_dir)], self.root)
        git(['config', 'user.email', 'merge@test'], seed_dir)
        git(['config', 'user.name', 'Merge'], seed_dir)
        base = pull['base']['ref']
        git(['checkout', '-q', base], seed_dir)
        if verb == 'squash':
            r = git(['merge', '--squash', f"origin/{pull['head']['ref']}"], seed_dir, check=False)
            if r.returncode != 0:
                return None
            git(['commit', '-q', '-m', f"{pull['title']} (#{pull['number']})"], seed_dir)
        else:
            r = git(
                [
                    'merge',
                    '--no-ff',
                    '-m',
                    f"Merge #{pull['number']}",
                    f"origin/{pull['head']['ref']}",
                ],
                seed_dir,
                check=False,
            )
            if r.returncode != 0:
                return None
        git(['push', '-q', 'origin', base], seed_dir)
        return git(['rev-parse', 'HEAD'], seed_dir).stdout.strip()

    def _update_branch(self, full_name, pull):
        repo_state = self.repos[full_name]
        seed_dir = Path(tempfile.mkdtemp(prefix='fake-upd-'))
        git(['clone', '-q', repo_state['bare'], str(seed_dir)], self.root)
        git(['config', 'user.email', 'upd@test'], seed_dir)
        git(['config', 'user.name', 'Upd'], seed_dir)
        git(['checkout', '-q', pull['head']['ref']], seed_dir)
        git(['merge', '-q', '--no-edit', f"origin/{pull['base']['ref']}"], seed_dir)
        git(['push', '-q', 'origin', pull['head']['ref']], seed_dir)

    def _pr_view(self, full_name, pull):
        head_sha = (
            self.branch_sha(full_name, pull['head']['ref'])
            if not pull['merged']
            else pull['head']['sha']
        )
        pull['head']['sha'] = head_sha or pull['head']['sha']
        return pull

    # HTTP layer of the fake API.
    def _handler(self):
        stub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, req_body=None, headers=None, text=None):
                data = (
                    text
                    if text is not None
                    else json.dumps(req_body if req_body is not None else {})
                ).encode()
                self.send_response(code)
                self.send_header(
                    'Content-Type', 'text/plain' if text is not None else 'application/json'
                )
                for k, val in (headers or {}).items():
                    self.send_header(k, val)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _auth(self):
                if self.headers.get('Authorization') != f'Bearer {stub.token}':
                    self._send(401, {'message': 'Bad credentials'})
                    return False
                return True

            def _body(self):
                n = int(self.headers.get('Content-Length') or 0)
                raw = self.rfile.read(n) if n else b''
                try:
                    return json.loads(raw or b'{}')
                except ValueError:
                    return {}

            def _route(self, verb):
                parsed = urlparse(self.path)
                url_path, query = (
                    parsed.path,
                    {k: val[0] for k, val in parse_qs(parsed.query).items()},
                )
                with stub.lock:
                    stub.calls.append((verb, url_path))
                if url_path.startswith('/_control/'):
                    req_body = self._body() if verb == 'POST' else {}
                    with stub.lock:
                        if url_path == '/_control/checks':
                            stub.set_checks(
                                req_body['sha'], [tuple(r) for r in req_body.get('runs') or []]
                            )
                            return self._send(200, {'ok': True})
                        if url_path == '/_control/state':
                            return self._send(
                                200,
                                {
                                    'pulls': stub.pulls,
                                    'comments': stub.comments,
                                    'heads': {
                                        repo_full: {
                                            branch_name: stub.branch_sha(repo_full, branch_name)
                                            for branch_name in query.get('branches', 'main').split(
                                                ','
                                            )
                                        }
                                        for repo_full in stub.repos
                                    },
                                },
                            )
                    return self._send(404, {'message': 'no such control'})
                if url_path in ('/login/device/code', '/login/oauth/access_token'):
                    n = int(self.headers.get('Content-Length') or 0)
                    form_data = {
                        k: val[0]
                        for k, val in parse_qs((self.rfile.read(n) if n else b'').decode()).items()
                    }
                    with stub.lock:
                        return self._device(url_path, form_data)
                if not self._auth():
                    return
                req_body = self._body() if verb in ('POST', 'PUT', 'PATCH') else {}
                with stub.lock:
                    return self._dispatch(verb, url_path, query, req_body)

            def _device(self, url_path, form_data):
                dev_state = stub.device
                dev_state['client_ids'].append(form_data.get('client_id'))
                if url_path == '/login/device/code':
                    return self._send(
                        200,
                        {
                            'device_code': 'dev-123',
                            'user_code': 'ABCD-1234',
                            'interval': 1,
                            'expires_in': 900,
                            'verification_uri': 'https://github.com/login/device',
                        },
                    )
                if form_data.get('grant_type') == 'refresh_token':
                    if (
                        form_data.get('refresh_token') == dev_state['refresh_token']
                        and dev_state['refreshed_token']
                    ):
                        return self._send(
                            200,
                            {
                                'access_token': dev_state['refreshed_token'],
                                'expires_in': 28800,
                                'refresh_token': 'ghr_next',
                            },
                        )
                    return self._send(200, {'error': 'bad_refresh_token'})
                if form_data.get('device_code') != 'dev-123':
                    return self._send(200, {'error': 'incorrect_device_code'})
                dev_state['polls'] += 1
                if dev_state['pending'] > 0:
                    dev_state['pending'] -= 1
                    if dev_state['slow']:
                        dev_state['slow'] = False
                        return self._send(200, {'error': 'slow_down', 'interval': 2})
                    return self._send(200, {'error': 'authorization_pending'})
                if dev_state['deny']:
                    return self._send(200, {'error': 'access_denied'})
                out = {'access_token': stub.token, 'token_type': 'bearer', 'scope': ''}
                if dev_state['expires_in']:
                    out.update(
                        expires_in=dev_state['expires_in'], refresh_token=dev_state['refresh_token']
                    )
                return self._send(200, out)

            def _dispatch(self, verb, url_path, query, req_body):
                if url_path == '/user/installations':
                    return self._send(200, {'total_count': stub.installs, 'installations': []})
                if url_path == '/user':
                    h = {'X-OAuth-Scopes': stub.scopes} if stub.scopes is not None else {}
                    return self._send(200, {'login': stub.login, 'id': 4242}, headers=h)
                if url_path == '/user/repos' and verb == 'POST':
                    if not stub.can_create:
                        return self._send(
                            403, {'message': 'Resource not accessible by integration'}
                        )
                    repo_full = f"{stub.login}/{req_body.get('name') or ''}"
                    if repo_full in stub.repos:
                        return self._send(
                            422,
                            {
                                'message': 'Repository creation failed.',
                                'errors': [{'message': 'name already exists on this account'}],
                            },
                        )
                    stub.add_empty_repo(repo_full, private=bool(req_body.get('private')))
                    return self._send(201, stub.repos[repo_full])
                if url_path == '/user/repos':
                    page = int(query.get('page') or 1)
                    repo_list = list(stub.repos.values()) if page == 1 else []
                    return self._send(200, repo_list)
                if url_path == '/graphql':
                    if 'markPullRequestReadyForReview' in str(req_body.get('query') or ''):
                        if stub.ready_status:
                            return self._send(
                                stub.ready_status,
                                {'message': 'Resource not accessible by integration'},
                            )
                        node = (req_body.get('variables') or {}).get('id')
                        for target in (
                            target
                            for prs in stub.pulls.values()
                            for target in prs
                            if target['node_id'] == node
                        ):
                            target['draft'] = False
                    return self._send(200, {'data': {}})
                route_match = re.match(r'^/repos/([^/]+/[^/]+)(/.*)?$', url_path)
                if not route_match:
                    return self._send(404, {'message': 'Not Found'})
                repo_full, tail = route_match.group(1), route_match.group(2) or ''
                if repo_full not in stub.repos:
                    return self._send(404, {'message': 'Not Found'})
                repo_state = stub.repos[repo_full]
                if tail == '' and verb == 'GET':
                    return self._send(200, repo_state)
                if tail == '/pulls' and verb == 'GET':
                    head_part = query.get('head', '')
                    ref = head_part.split(':', 1)[-1]
                    repo_list = [
                        stub._pr_view(repo_full, target)
                        for target in stub.pulls[repo_full]
                        if not ref or target['head']['ref'] == ref
                    ]
                    return self._send(200, repo_list)
                if tail == '/pulls' and verb == 'POST':
                    if not stub.branch_sha(repo_full, req_body.get('head', '')):
                        return self._send(
                            422,
                            {'message': 'Validation Failed', 'errors': [{'message': 'No commits'}]},
                        )
                    for target in stub.pulls[repo_full]:
                        if target['head']['ref'] == req_body['head'] and target['state'] == 'open':
                            return self._send(
                                422,
                                {
                                    'message': 'Validation Failed',
                                    'errors': [{'message': 'A pull request already exists'}],
                                },
                            )
                    n = sum(len(val) for val in stub.pulls.values()) + 1
                    pull = {
                        'number': n,
                        'node_id': f'PR_{n}',
                        'state': 'open',
                        'merged': False,
                        'draft': bool(req_body.get('draft')),
                        'title': req_body.get('title'),
                        'body': req_body.get('body'),
                        'html_url': f'https://github.com/{repo_full}/pull/{n}',
                        'mergeable': True,
                        'mergeable_state': 'clean',
                        'head': {
                            'ref': req_body['head'],
                            'sha': stub.branch_sha(repo_full, req_body['head']),
                        },
                        'base': {'ref': req_body.get('base') or repo_state['default_branch']},
                        'merge_commit_sha': None,
                    }
                    stub.pulls[repo_full].append(pull)
                    return self._send(201, pull)
                mc = re.match(r'^/issues/(\d+)/comments$', tail)
                if mc and verb == 'POST':
                    stub.comments.append((repo_full, int(mc.group(1)), req_body.get('body')))
                    return self._send(201, {'id': len(stub.comments)})
                mu = re.match(r'^/pulls/(\d+)/update-branch$', tail)
                if mu and verb == 'PUT':
                    pull = next(
                        (
                            target
                            for target in stub.pulls[repo_full]
                            if target['number'] == int(mu.group(1))
                        ),
                        None,
                    )
                    if not pull:
                        return self._send(404, {'message': 'Not Found'})
                    stub._update_branch(repo_full, pull)
                    pull['mergeable_state'] = 'clean'
                    return self._send(202, {'message': 'Updating pull request branch.'})
                m2 = re.match(r'^/pulls/(\d+)(/merge)?$', tail)
                if m2:
                    pull = next(
                        (
                            target
                            for target in stub.pulls[repo_full]
                            if target['number'] == int(m2.group(1))
                        ),
                        None,
                    )
                    if not pull:
                        return self._send(404, {'message': 'Not Found'})
                    if not m2.group(2) and verb == 'GET':
                        return self._send(200, stub._pr_view(repo_full, pull))
                    if m2.group(2) and verb == 'PUT':
                        if pull['merged']:
                            return self._send(405, {'message': 'Pull Request is not mergeable'})
                        if pull.get('draft'):
                            return self._send(405, {'message': 'Pull Request is still a draft'})
                        cur = stub.branch_sha(repo_full, pull['head']['ref'])
                        if req_body.get('sha') and req_body['sha'] != cur:
                            return self._send(409, {'message': 'Head branch was modified'})
                        merge_kind = req_body.get('merge_method') or 'merge'
                        if merge_kind in stub.repos[repo_full].get('disallowed_methods', []):
                            return self._send(
                                405,
                                {
                                    'message': f'{merge_kind.capitalize()} merges are not allowed on this repository.'
                                },
                            )
                        commit_sha = stub._merge(repo_full, pull, merge_kind)
                        if not commit_sha:
                            pull['mergeable'] = False
                            return self._send(405, {'message': 'Merge conflict'})
                        pull['head']['sha'] = cur
                        pull.update(merged=True, state='closed', merge_commit_sha=commit_sha)
                        return self._send(200, {'merged': True, 'sha': commit_sha})
                m3 = re.match(r'^/commits/([0-9a-f]+)/(check-runs|status)$', tail)
                if m3:
                    commit_sha = m3.group(1)
                    if m3.group(2) == 'check-runs':
                        runs = stub.checks.get(commit_sha, [])
                        return self._send(
                            200,
                            {
                                'total_count': len(runs),
                                'check_runs': runs if int(query.get('page') or 1) == 1 else [],
                            },
                        )
                    st = stub.statuses.get(commit_sha, [])
                    return self._send(200, {'state': 'pending', 'statuses': st})
                if tail == '/branches' and verb == 'GET':
                    refs = git(
                        ['for-each-ref', '--format=%(refname:short)', 'refs/heads'],
                        stub.repos[repo_full]['bare'],
                    ).stdout.split()
                    page = int(query.get('page') or 1)
                    return self._send(
                        200,
                        [
                            {
                                'name': branch_name,
                                'commit': {'sha': stub.branch_sha(repo_full, branch_name)},
                            }
                            for branch_name in refs
                        ]
                        if page == 1
                        else [],
                    )
                mb = re.match(r'^/branches/([^/]+)$', tail)
                if mb and verb == 'GET':
                    commit_sha = stub.branch_sha(repo_full, mb.group(1))
                    if not commit_sha:
                        return self._send(404, {'message': 'Branch not found'})
                    return self._send(200, {'name': mb.group(1), 'commit': {'sha': commit_sha}})
                m4 = re.match(r'^/branches/([^/]+)/protection/required_status_checks$', tail)
                if m4:
                    req = stub.required.get((repo_full, m4.group(1)), 'absent')
                    if req == 'absent':
                        return self._send(404, {'message': 'Branch not protected'})
                    if req is None:
                        return self._send(403, {'message': 'Resource not accessible'})
                    return self._send(200, {'contexts': req})
                m5 = re.match(r'^/actions/jobs/(\d+)/(logs|rerun)$', tail)
                if m5:
                    job_id = int(m5.group(1))
                    if m5.group(2) == 'logs':
                        if job_id in stub.log_status:
                            return self._send(
                                stub.log_status[job_id], {'message': 'Resource not accessible'}
                            )
                        return self._send(200, text=stub.logs.get(job_id, 'log line\n'))
                    if stub.rerun_status:
                        return self._send(
                            stub.rerun_status, {'message': 'Resource not accessible by integration'}
                        )
                    stub.reruns.append(job_id)
                    return self._send(201, {})
                return self._send(404, {'message': 'Not Found'})

            def do_GET(self):
                self._route('GET')

            def do_POST(self):
                self._route('POST')

            def do_PUT(self):
                self._route('PUT')

            def do_PATCH(self):
                self._route('PATCH')

        return H
