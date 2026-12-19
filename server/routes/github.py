"""HTTP routes for GitHub in chat (spec github-trong-chat-spec).

Connection
    GET  /github/status                        state of the built-in connection; the token stays on the server
    POST /github/connect                       token=..., or use_backup=1 to reuse the brain backup token once checked
    POST /github/disconnect                    sign out and forget the stored token
    GET  /github/git                           whether git exists here, and the progress of an install if one runs
    POST /github/git/install                   install git when it is missing ("Connect" calls this first)
    POST /github/oauth/start                   "Sign in with GitHub": a device code for github.com/login/device
    POST /github/oauth/poll                    poll once; when it succeeds the token is saved and status returned
    POST /github/oauth/cancel                  forget a sign-in that is still pending

Repositories
    GET  /github/repos?q=&brain=               repos of the account, flagging those this brain has cloned
    GET  /github/branches?full_name=           branches of a repo with the default first (branch picker)
    GET  /github/local?brain=                  repos cloned into this brain
    POST /github/local/remove                  brain, full_name: delete the local clone only (GitHub is untouched)
    GET  /github/local/checks                  local check commands of a repo (saved ones, or guessed from CI)
    POST /github/local/checks                  brain, full_name, commands (one per line), or reset=1
    POST /github/local/automerge               brain, full_name, on: auto-merge switch per repo (on by default)
    POST /github/local/review                  brain, full_name, on, provider: cross review switch per repo (off by
                                               default) and the reviewer pinned to it ("" = the chat's engine)
    GET  /github/reviewers                     engines able to review right now (text-only, ready), with their model
    GET  /github/local/metrics?full_name=      per engine and model: green on first push, fix rounds, findings
    GET  /github/icons?sids=a,b                one status icon per conversation for the chat list

Per conversation
    POST /github/session/{sid}/merge           full_name: a person merges a PR that is ready
    POST /github/session/{sid}/push            full_name: push once more after a push or PR failed
    POST /github/session/{sid}/review          full_name, provider: a cross review requested by a person
    POST /github/session/{sid}/review/fix      full_name: hand the open findings to the author as a fix round
    POST /github/session/{sid}/review/skip     full_name: drop the open findings, merge once CI is green
    POST /github/session/{sid}/next            text: work to start after this chat's PRs merge; cancel=<id>
    GET  /github/session/{sid}?brain=          repos of a conversation with branch and worktree
    POST /github/session/{sid}/repos           brain, repos (comma separated full names) replaces the list;
                                               brain, add (one full name) attaches one more and keeps the others
    POST /github/session/{sid}/detach          brain, full_name, force: take one repo off this chat. Answers code
                                               "work_at_risk" (risk, count) while unsaved work would be lost
    POST /github/session/{sid}/base            brain, full_name, branch: the branch this chat starts from

git and network work happens in a worker thread, since a clone may take minutes and the event loop
must stay free. github_repos raises errors that are already translated and hold no token, so they go
to the browser as they are. The handler names are pinned by tests/python/route_table.json.
"""

from __future__ import annotations

import contextlib
import importlib
import inspect
from dataclasses import dataclass
from collections.abc import Callable

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

import github_repos


@dataclass
class GitHubDeps:
    brain_root: Callable[[str], str]
    # Running jobs on a repo (filled in by phase G3); a local clone is not removed while this lists any.
    busy_jobs: Callable[[str, str], list[str]] | None = None


_DEPS: GitHubDeps | None = None

_YES_ON = ('1', 'true', 'on')
_YES = ('1', 'true')


def _late(name: str):
    """Modules loaded on first use rather than when the router is built."""
    return importlib.import_module(name)


def _is_set(value, accepted=_YES_ON) -> bool:
    return str(value).strip() in accepted


def _err(msg: str, status: int = 400, code: str = '', data: dict | None = None):
    payload = {'ok': False, 'error': msg}
    if not code:
        return JSONResponse(payload, status_code=status)
    # A coded failure (github_repos.RepoError.code) is one the dashboard resolves on its own, with `data`.
    payload.update(data or {})
    payload['code'] = code
    return JSONResponse(payload, status_code=status)


async def _threaded(fn, *args, **kw):
    """Run a github_repos call in a thread; a dict merges into the reply, anything else goes under "items"."""
    try:
        result = await run_in_threadpool(fn, *args, **kw)
    except github_repos.RepoError as exc:
        return _err(str(exc), code=getattr(exc, 'code', ''), data=getattr(exc, 'data', None))
    if not isinstance(result, dict):
        return {'ok': True, 'items': result}
    return {'ok': True, **result}


async def _by_person(step, *also_catch):
    """A button press handled by github_work: `step()` gives a dict or an awaitable of one.

    RepoError (and any extra error types given) become a plain 400 with the message."""
    try:
        outcome = step()
        if inspect.isawaitable(outcome):
            outcome = await outcome
    except (github_repos.RepoError, *also_catch) as exc:
        return _err(str(exc))
    return {'ok': True, **outcome}


def _after_connect(reply):
    """After a successful connect, retry at once whatever failed earlier for lack of a valid sign-in."""
    if isinstance(reply, dict) and reply.get('connected'):
        _late('github_work').on_connected()
    return reply


def _account_name(request: Request) -> str:
    token_id = str(getattr(request.state, 'api_token_id', '') or '')
    if token_id:
        return f'api token {token_id}'
    # No API token: the caller passed the sign-in, so it is the single owner account.
    with contextlib.suppress(Exception):
        auth = _late('config').read_settings().get('auth') or {}
        return str(auth.get('username') or '')
    return ''


def _caller(request: Request) -> dict:
    """Caller details for the security log: real IP, device and the Naota account (or API token id)."""
    ip, ua = _late('security_log').request_meta(request)
    return {'ip': ip, 'ua': ua, 'user': _account_name(request)}


def _brain_path(brain: str) -> str:
    if _DEPS is None:
        return brain
    return _DEPS.brain_root(brain)


def _busy(brain: str, full_name: str) -> list:
    if _DEPS is not None and _DEPS.busy_jobs:
        return _DEPS.busy_jobs(brain, full_name)
    return []


def _check_commands(text) -> list:
    """Split the textarea into [{"run": command}]; a line ending in a backslash carries on to the next."""
    commands, pending = [], []
    for line in str(text or '').splitlines():
        pending.append(line)
        if line.rstrip().endswith('\\'):
            continue
        joined = '\n'.join(pending).strip()
        pending = []
        if joined:
            commands.append({'run': joined})
    rest = '\n'.join(pending).strip()
    if rest:
        commands.append({'run': rest})
    return commands


def _split_names(text, sep: str = ',') -> list:
    return [part.strip() for part in str(text or '').split(sep) if part.strip()]


def _build_router() -> APIRouter:
    api = APIRouter()

    @api.get('/github/status')
    async def gh_status():
        # status() can call api.github.com (installs, 20 s timeout), so it runs off the loop.
        state = await run_in_threadpool(github_repos.status)
        return {'ok': True, **state}

    @api.get('/github/git')
    async def gh_git():
        state = await run_in_threadpool(_late('git_setup').state)
        return {'ok': True, **state}

    @api.post('/github/git/install')
    async def gh_git_install():
        """Cloning needs git: the card checks for it before connecting and installs it if absent.

        The install has its own thread and takes minutes; the dashboard keeps polling GET /github/git."""
        started = await run_in_threadpool(_late('git_setup').start)
        return {'ok': True, **started}

    @api.post('/github/connect')
    async def gh_connect(request: Request, token: str = Form(''), use_backup: str = Form('')):
        who = _caller(request)
        backup = _is_set(use_backup)
        call = (github_repos.connect_backup, who) if backup else (github_repos.connect, token, who)
        return _after_connect(await _threaded(*call))

    @api.post('/github/oauth/start')
    async def gh_oauth_start():
        oauth = _late('github_oauth')
        try:
            code = await run_in_threadpool(oauth.start)
        except oauth.OAuthError as exc:
            return _err(str(exc))
        return {'ok': True, **code}

    @api.post('/github/oauth/poll')
    async def gh_oauth_poll(request: Request):
        """Once GitHub says done, the token is verified and stored encrypted here; only status goes back."""
        polled = await run_in_threadpool(_late('github_oauth').poll)
        state = polled.get('status')
        if state != 'done':
            return {'ok': state != 'error', **polled}
        reply = await _threaded(github_repos.connect_app, polled['token'], _caller(request))
        if isinstance(reply, dict):
            reply['status'] = 'connected'
        return _after_connect(reply)

    @api.post('/github/oauth/cancel')
    async def gh_oauth_cancel():
        _late('github_oauth').cancel()
        return {'ok': True}

    @api.post('/github/disconnect')
    async def gh_disconnect(request: Request):
        return await _threaded(github_repos.disconnect, _caller(request))

    @api.get('/github/repos')
    async def gh_repos(q: str = Query(''), brain: str = Query('')):
        return await _threaded(github_repos.remote_repos, q, brain)

    @api.get('/github/local')
    async def gh_local(brain: str = Query('')):
        return await _threaded(github_repos.local_view, brain)

    @api.post('/github/local/remove')
    async def gh_local_remove(brain: str = Form(''), full_name: str = Form(...)):
        running = _busy(brain, full_name)
        return await _threaded(github_repos.remove_from_brain, brain, full_name, running)

    @api.get('/github/local/checks')
    async def gh_checks(brain: str = Query(''), full_name: str = Query(...)):
        return await _threaded(github_repos.get_checks, brain, full_name)

    @api.post('/github/local/checks')
    async def gh_checks_set(
        brain: str = Form(''),
        full_name: str = Form(...),
        commands: str = Form(''),
        reset: str = Form(''),
    ):
        """`commands` holds one command per line (a trailing backslash joins the next line).

        `reset=1` returns to the commands Naota derives from the repo's CI."""
        wanted = None if _is_set(reset, _YES) else _check_commands(commands)
        return await _threaded(github_repos.set_checks, brain, full_name, wanted)

    @api.post('/github/local/automerge')
    async def gh_automerge(brain: str = Form(''), full_name: str = Form(...), on: str = Form('1')):
        return await _threaded(github_repos.set_auto_merge, brain, full_name, _is_set(on))

    @api.post('/github/local/review')
    async def gh_review_setting(
        brain: str = Form(''),
        full_name: str = Form(...),
        on: str = Form('0'),
        provider: str = Form(''),
    ):
        return await _threaded(github_repos.set_review, brain, full_name, _is_set(on), provider)

    @api.get('/github/reviewers')
    async def gh_reviewers():
        work = _late('github_work')
        return await _threaded(lambda: {'items': work.reviewer_options()})

    @api.get('/github/local/metrics')
    async def gh_metrics(full_name: str = Query('')):
        """Jobs merged, share green at first push, fix rounds and findings, per engine and model (spec 13.2)."""
        work = _late('github_work')
        return await _threaded(lambda: {'rows': work.metrics_summary(full_name)})

    @api.get('/github/icons')
    async def gh_icons(sids: str = Query('')):
        """One icon per conversation for the chat list (spec 12.1); chats without GitHub work are left out."""

        def collect():
            store_mod = _late('github_store')
            per_session = store_mod.store().sessions(_split_names(sids))
            return {'icons': {sid: store_mod.icon(rows) for sid, rows in per_session.items()}}

        return await _threaded(collect)

    @api.post('/github/session/{sid}/merge')
    async def gh_merge(sid: str, full_name: str = Form(...)):
        """Merge pressed by a person (auto-merge off, no CI, or a change Naota will not merge alone).

        The merge is its own task, so it completes even if this request goes away (panel or tab closed)."""
        work = _late('github_work')
        return await _by_person(lambda: work.merge_by_person(sid, full_name))

    @api.post('/github/session/{sid}/push')
    async def gh_push(sid: str, full_name: str = Form(...)):
        """The "Push again" button after a failed push. Naota retries by itself too; this is the shortcut."""
        work = _late('github_work')

        async def again():
            shipped = await work.retry_ship(sid, full_name, by_person=True)
            return {'row': work._row_view(shipped)}

        return await _by_person(again)

    @api.post('/github/session/{sid}/review')
    async def gh_review_now(sid: str, full_name: str = Form(...), provider: str = Form('')):
        """Start a review in the background and answer at once; findings arrive in the chat later."""
        work = _late('github_work')
        return await _by_person(lambda: work.review_now(sid, full_name, provider))

    @api.post('/github/session/{sid}/review/fix')
    async def gh_review_fix(sid: str, full_name: str = Form(...)):
        work = _late('github_work')
        return await _by_person(lambda: work.review_fix(sid, full_name))

    @api.post('/github/session/{sid}/review/skip')
    async def gh_review_skip(sid: str, full_name: str = Form(...)):
        work = _late('github_work')
        return await _by_person(lambda: work.review_skip(sid, full_name))

    @api.post('/github/session/{sid}/next')
    async def gh_next(sid: str, text: str = Form(''), cancel: str = Form('')):
        """Queue work for after this chat's PRs merge, or drop a queued item with `cancel`=<id>."""
        work = _late('github_work')

        def act():
            queued_id = str(cancel).strip()
            if not queued_id:
                return work.queue_next(sid, text)
            return work.cancel_next(sid, int(queued_id))

        return await _by_person(act, ValueError)

    @api.get('/github/session/{sid}')
    async def gh_session(sid: str, brain: str = Query('')):
        def describe():
            view = github_repos.session_view(sid, brain)
            live = _late('github_work').session_state(sid)
            view['icon'] = live['icon']
            view['work'] = live['repos']
            return view

        return await _threaded(describe)

    @api.post('/github/session/{sid}/repos')
    async def gh_session_repos(
        sid: str, brain: str = Form(''), repos: str = Form(''), add: str = Form('')
    ):
        """`add` attaches one more full name beside the chat's current repos (the picker's "+").

        Without `add`, `repos` is the complete list and anything missing from it is detached."""
        extra = str(add or '').strip()
        if extra:
            return await _threaded(github_repos.add, sid, brain, _brain_path(brain), extra)
        return await _threaded(
            github_repos.attach, sid, brain, _brain_path(brain), _split_names(repos)
        )

    @api.get('/github/branches')
    async def gh_branches(full_name: str = Query(...)):
        return await _threaded(github_repos.branches, full_name)

    @api.post('/github/session/{sid}/base')
    async def gh_session_base(
        sid: str, brain: str = Form(''), full_name: str = Form(...), branch: str = Form(...)
    ):
        return await _threaded(github_repos.set_base, sid, brain, full_name, branch)

    @api.post('/github/session/{sid}/detach')
    async def gh_session_detach(
        sid: str, brain: str = Form(''), full_name: str = Form(...), force: str = Form('')
    ):
        forced = _is_set(force, _YES)
        return await _threaded(github_repos.detach, sid, full_name, brain, forced)

    return api


def register(app, deps: GitHubDeps) -> APIRouter:
    """Mount the routes. main.py calls this just after the Coding routes; route_table.json pins the order."""
    global _DEPS
    _DEPS = deps
    built = _build_router()
    app.include_router(built)
    return built
