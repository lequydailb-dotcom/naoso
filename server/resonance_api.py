"""HTTP routes of Resonance (Cộng hưởng) for the dashboard.

What lives here: the "Naota đang hướng tới" goal card, the owner's feedback and commands on a goal, the
per-assistant Auto switch, reactions and lessons, draft previews and the retired fixed-reviewer routes.

Who may call: only the dashboard owner. `_auth_guard` and `_csrf_guard` in main.py run before any of
these handlers, so every request that gets here is the owner's. The principal is therefore built here
from the resolved brain, never from an id or a path sent in the body.

Status codes the card relies on:
- 404 the goal (or brain, session, assistant) is not in this brain;
- 409 the revision or the product moved on; the current state is sent back so the card can redraw;
- 400 the payload breaks a rule;
- 403 the goal's assistant has Auto off. That only blocks feedback and new goals. Looking at a card and
  pause, cancel, resume or dropping an instruction always work, so the owner can step in at any time.

The Auto switch is per assistant and lives in the store's agent registry (routes `/resonance/agents*`).
The old brain-wide switch (`/resonance/settings`, `Naota/resonance.json`) can still be read and written
but no longer grants anything.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import Request
from fastapi.responses import JSONResponse

import agent_presence
import localefmt
import resonance as R
import resonance_store as RS


@dataclass
class ResonanceApiDeps:
    """What main.py hands the routes. Everything is a callable so the store opens lazily."""

    store: Callable[[], Any]  # opens the GoalStore
    brain_key: Callable[[str], str]  # dashboard brain name -> resolved brain folder
    engine_factory: Callable[..., tuple]  # text-only engine used by Resonance
    session_store: Callable[[], Any]  # chat SessionStore, to read the message a goal comes from
    # Assistants of a brain as [{slug, name, provider}], and the path of one assistant's file
    # (None when the slug is not valid or the file is not there).
    agents_meta: Callable[[str], list] = lambda root: []
    agent_file: Callable[[str, str], Any] = lambda root, slug: None
    # Pushes one event to every open tab (ChatRuntime.publish) so they reload the Auto state.
    broadcast: Optional[Callable[[dict], Any]] = None


_TRUE_WORDS = frozenset({'1', 'true', 'on', 'yes'})

_BRAIN_MISSING = ('Không tìm thấy brain', 'Brain not found')
_GOAL_MISSING = ('Không có mục tiêu này trong brain', 'No such goal in this brain')
_ASSISTANT_MISSING = ('Không có trợ lý này trong brain', 'No such assistant in this brain')
_NONE_REGISTERED = ('Chưa có trợ lý nào đăng ký', 'No registered assistant')
_SESSION_MISSING = ('Không có phiên này trong brain', 'No such session in this brain')
_BAD_MESSAGE_REF = (
    'message_ref phải có dạng msg:<phiên>:<id>',
    'message_ref must be msg:<session>:<id>',
)
_CONFIRM_NOTE = 'chủ dự án xác nhận trợ lý'


def _err(code: int, vi: str, en: str, **extra) -> JSONResponse:
    payload = {'ok': False, 'error': localefmt.chu(vi, en)}
    payload.update(extra)
    return JSONResponse(payload, status_code=code)


def _truthy(value) -> bool:
    return str(value).strip().lower() in _TRUE_WORDS


def _owner_of(root: str):
    return RS.Principal('owner', 'owner', root)


def _brain_scope(deps: ResonanceApiDeps, brain: str):
    """(brain folder, owner principal) for a dashboard brain name, or (None, None) if it is not a folder."""
    folder = deps.brain_key(brain or '')
    if folder and Path(folder).is_dir():
        return folder, _owner_of(folder)
    return None, None


def _split_message_ref(ref) -> Optional[tuple]:
    """`msg:<session>:<id>` -> (session, id as int); anything else -> None."""
    pieces = str(ref or '').split(':')
    if len(pieces) == 3 and pieces[0] == 'msg' and pieces[2].isdigit():
        return pieces[1], int(pieces[2])
    return None


def _engine_probe(deps: ResonanceApiDeps) -> str:
    """Empty string when the background engine could run a text-only Resonance turn now, else why not.

    Only the engine is built (no model call), exactly as a work turn builds it, so Retry stays refused
    until the owner has fixed whatever blocks it."""

    def failure(exc: Exception) -> str:
        return f'{type(exc).__name__}: {exc}'

    try:
        engine, info = deps.engine_factory('probe', 'resonance-probe')
    except Exception as exc:  # noqa: BLE001
        return failure(exc)
    if engine is None:
        return str((info or {}).get('blocked') or 'no engine')
    try:
        ready = engine.is_available()
    except Exception as exc:  # noqa: BLE001
        return failure(exc)
    return '' if ready else 'engine not ready'


async def _announce_agents(deps: ResonanceApiDeps) -> None:
    """Tell every tab that an assistant's Auto state changed. Best effort: a failed push must not
    turn the owner's command into an error."""
    if deps.broadcast is None:
        return
    try:
        await deps.broadcast({'type': 'resonance_agents'})
    except Exception:  # noqa: BLE001
        pass


async def _body(request: Request) -> dict:
    """JSON body, or the form fields; {} when the body cannot be read or is not an object."""
    try:
        if 'application/json' not in request.headers.get('content-type', ''):
            form = await request.form()
            return {name: form.get(name) for name in form.keys()}
        parsed = await request.json()
    except Exception:  # noqa: BLE001
        return {}
    return parsed if isinstance(parsed, dict) else {}


def set_enabled(brain_root: str, on: bool) -> None:
    """Write the old brain-wide switch into `<brain>/Naota/resonance.json`.

    Other keys in the file are kept, and the write goes through a temp file plus rename so a crash
    never leaves half a file."""
    target = Path(brain_root) / 'Naota' / 'resonance.json'
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        current = json.loads(target.read_text(encoding='utf-8')) if target.is_file() else {}
    except Exception:  # noqa: BLE001
        current = {}
    settings = current if isinstance(current, dict) else {}
    settings['enabled'] = bool(on)
    staging = target.with_name('.' + target.name + '.tmp')
    text = json.dumps(settings, ensure_ascii=False, indent=2) + '\n'
    staging.write_text(text, encoding='utf-8', newline='\n')
    staging.replace(target)


def _store_exists() -> bool:
    """Read routes must not create the database just to answer "nothing yet"."""
    from config import STATE_DIR

    return Path(STATE_DIR, 'resonance.sqlite3').is_file()


async def _view(store, principal, goal_id, root):
    """The card of one goal, built off the event loop.

    goal_view queries SQLite and hashes files synchronously; run inline, twenty parallel GETs held a
    5 ms timer back by about 0.7 s. to_thread copies the request context, so the language still applies."""
    return await asyncio.to_thread(R.goal_view, store, principal, goal_id, root)


def _auto_off(reason: str) -> JSONResponse:
    return _err(
        403,
        f'Trợ lý chưa bật Auto ({reason})',
        f'The assistant has Auto turned off ({reason})',
        reason=reason,
    )


async def _goal_action(store, owner, goal_id, root, work, refused):
    """Run a feedback or command call for one goal in a worker thread and map its errors.

    Returns (result, None) on success or (None, error response). `refused` is the (vi, en) prefix
    used when the goal rejects the payload."""
    try:
        return await asyncio.to_thread(work), None
    except RS.ScopeError:
        return None, _err(404, *_GOAL_MISSING)
    except RS.ConflictError as exc:
        card = await _view(store, owner, goal_id, root)
        return None, _err(
            409,
            f'Mục tiêu đã đổi, xem lại thẻ: {exc}',
            f'The goal changed, please review the card: {exc}',
            goal=card,
        )
    except R.GoalRejected as exc:
        return None, _err(400, f'{refused[0]}: {exc}', f'{refused[1]}: {exc}')
    except PermissionError as exc:
        return None, _err(403, str(exc), str(exc))


def register(app, deps: ResonanceApiDeps):
    """Goal card routes: old brain switch, open goals, one goal, feedback, commands, goal requests."""

    def scoped(brain: str):
        """Viewing and stepping in (pause, cancel, resume, drop an instruction) do not need Auto on:
        switching Auto off must never stop the owner from halting a goal. Running on is still gated
        in advance/_gate, and feedback or a new goal still need the assistant switched on."""
        root, owner = _brain_scope(deps, brain)
        if root is None:
            return None, None, _err(404, *_BRAIN_MISSING)
        return root, owner, None

    @app.get('/resonance/settings')
    async def resonance_settings(brain: str = 'brain'):
        """Old brain switch, only for its label. `legacy: true` says it grants nothing any more."""
        root, _ = _brain_scope(deps, brain)
        if root is None:
            return _err(404, *_BRAIN_MISSING)
        return {'ok': True, 'enabled': R.enabled_for(root), 'legacy': True}

    @app.post('/resonance/settings')
    async def resonance_settings_set(request: Request, brain: str = 'brain'):
        root, _ = _brain_scope(deps, brain)
        if root is None:
            return _err(404, *_BRAIN_MISSING)
        payload = await _body(request)
        set_enabled(root, _truthy(payload.get('enabled', '')))
        return {'ok': True, 'enabled': R.enabled_for(root)}

    @app.get('/resonance/goals')
    async def resonance_goals(
        brain: str = 'brain',
        session_id: Optional[str] = None,
        agent_key: Optional[str] = None,
        unassigned: int = 0,
    ):
        """Open goals, at most 20. `agent_key` limits them to one assistant (its goals panel);
        `unassigned=1` lists the ones waiting for an assistant."""
        root, owner, problem = scoped(brain)
        if problem:
            return problem
        store = deps.store()

        def cards():
            open_goals = store.list_open(
                owner,
                session_id=session_id,
                agent_key=agent_key or None,
                unassigned=bool(unassigned),
            )
            return [R.goal_view(store, owner, goal.id, root) for goal in open_goals[:20]]

        return {'ok': True, 'goals': await asyncio.to_thread(cards)}

    @app.get('/goals/{goal_id}')
    async def goal_get(goal_id: str, brain: str = 'brain'):
        root, owner, problem = scoped(brain)
        if problem:
            return problem
        card = await _view(deps.store(), owner, goal_id, root)
        if card is None:
            return _err(404, *_GOAL_MISSING)
        return {'ok': True, 'goal': card}

    @app.post('/goals/{goal_id}/feedback')
    async def goal_feedback(goal_id: str, request: Request, brain: str = 'brain'):
        root, owner, problem = scoped(brain)
        if problem:
            return problem
        if not _store_exists():
            return _auto_off('unassigned')
        payload = await _body(request)
        store = deps.store()
        goal = store.get(owner, goal_id)
        if goal is None:
            return _err(404, *_GOAL_MISSING)
        # Feedback feeds the goal's next run, so the owning assistant must have Auto on.
        blocked_by = R.agent_gate(store, root, goal.agent_key)[1]
        if blocked_by:
            return _auto_off(blocked_by)
        kind = str(payload.get('kind') or '')
        outcome, failure = await _goal_action(
            store,
            owner,
            goal_id,
            root,
            lambda: R.apply_feedback(store, owner, goal_id, kind, payload, root),
            ('Chưa ghi được', 'Not recorded'),
        )
        if failure is not None:
            return failure
        return {'ok': True, **outcome, 'goal': await _view(store, owner, goal_id, root)}

    @app.post('/goals/{goal_id}/commands')
    async def goal_command(goal_id: str, request: Request, brain: str = 'brain'):
        root, owner, problem = scoped(brain)
        if problem:
            return problem
        payload = await _body(request)
        store = deps.store()
        command = str(payload.get('command') or '')
        outcome, failure = await _goal_action(
            store,
            owner,
            goal_id,
            root,
            lambda: R.apply_command(
                store, owner, goal_id, command, payload, root, lambda: _engine_probe(deps)
            ),
            ('Chưa làm được', 'Not done'),
        )
        if failure is not None:
            return failure
        return {**outcome, 'goal': await _view(store, owner, goal_id, root)}

    @app.post('/goal-requests')
    async def goal_request(request: Request, brain: str = 'brain'):
        """The owner asks Naota to pursue a message already sent (`message_ref` = msg:<session>:<id>).

        It must be the USER's message, in a session of this brain. One message makes at most one goal;
        with no proposal from the brain, the goal former spends ONE text-only call."""
        root, _owner, problem = scoped(brain)
        if problem:
            return problem
        if not _store_exists():
            return _auto_off('unassigned')
        payload = await _body(request)
        ref = str(payload.get('message_ref') or '')
        parsed = _split_message_ref(ref)
        if parsed is None:
            return _err(400, *_BAD_MESSAGE_REF)
        session_id, message_id = parsed
        sessions = deps.session_store()
        session = sessions.get_session(session_id) or {}
        if not session or deps.brain_key(session.get('brain') or '') != root:
            return _err(404, *_SESSION_MISSING)
        source = None
        for message in sessions.get_messages(session_id):
            if int(message.get('id') or 0) == message_id:
                source = message
                break
        if source is None or source.get('role') != 'user':
            return _err(
                400,
                'Chỉ lập mục tiêu từ tin của người dùng',
                'A goal can only come from a user message',
            )
        # The session must belong to an assistant, and the key PINNED to that session (resolved the
        # same way run_turn does) must be switched on. An old session is never re-resolved by the
        # slug it has today: a deleted assistant's session does not inherit a new one of that name.
        channel = str(session.get('channel') or '')
        prefix = 'agent:'
        if not channel.startswith(prefix) or len(channel) <= len(prefix):
            return _auto_off('unassigned')
        store = deps.store()
        pinned = store.session_agent(
            root, session_id, channel[len(prefix) :], session.get('created_at') or 0
        )
        if pinned is None:
            return _auto_off('needs_new_session')
        assistant_key = pinned['agent_key']
        blocked_by = R.agent_gate(store, root, assistant_key)[1]
        if blocked_by:
            return _auto_off(blocked_by)
        import nghe_sua

        user_text = nghe_sua.split_ui_context(str(source.get('content') or ''))[1]
        request_info = {
            'principal': RS.Principal('agent', assistant_key, root),
            'brain_root': root,
            'session_id': session_id,
            'message_id': message_id,
            'user_text': user_text,
            'constraints': [],
            'agent_key': assistant_key,
            'agent_version': pinned['config_version'],
        }
        former = R.GoalDeps(engine_factory=deps.engine_factory, budget=R.CallBudget(1), store=store)
        try:
            goal = await R.form_goal(ref, request_info, former)
        except R.GoalRejected as exc:
            return _err(400, f'Chưa lập được mục tiêu: {exc}', f'Could not set the goal: {exc}')
        except RS.AgentStateError as exc:
            return _auto_off(str(exc))
        if goal.agent_key != assistant_key:
            return _err(
                409,
                'Tin này đã gắn với mục tiêu của trợ lý khác',
                'This message already belongs to another goal',
            )
        return {'ok': True, 'goal': await _view(store, _owner_of(root), goal.id, root)}


def _blank_agent_row(meta: dict) -> dict:
    """An assistant as listed before the store exists: nothing registered, nothing open."""
    return {
        'slug': meta['slug'],
        'name': meta.get('name') or meta['slug'],
        'support': R.engine_support(meta.get('provider') or ''),
        'registered': False,
        'agent_key': None,
        'enabled': False,
        'status': 'unregistered',
        'config_version': None,
        'goals_open': 0,
        'reviewer': None,
        'pack': '',
        'pack_name': '',
    }


def _pack_fields(pack_by_slug: dict, slug: str) -> dict:
    """Which Store pack put this assistant's file in place, untouched since ('' = the user's own).

    The Partners page groups assistants waiting for confirmation by pack, so a whole pack can be
    confirmed at once."""
    pack_id = pack_by_slug.get(slug) or ''
    return {'pack': pack_id, 'pack_name': agent_presence.pack_name(pack_id) if pack_id else ''}


def _reviewer_fields(store, root: str, registered: Optional[dict]) -> Optional[dict]:
    """The reviewer currently paired with this working assistant, by durable key, or None.

    Never guessed from tags or slugs."""
    if registered is None or not hasattr(store, 'team_pair'):
        return None
    pair = store.team_pair(root, registered['agent_key'])
    if not pair or not pair.get('enabled'):
        return None
    reviewer_key = pair['reviewer_agent_key']
    reviewer = store.agent_by_key(root, reviewer_key) or {}
    return {
        'agent_key': reviewer_key,
        'slug': reviewer.get('slug') or '',
        'status': reviewer.get('status') or '',
        'enabled': bool(reviewer.get('enabled')),
        'pair_version': pair.get('config_version'),
    }


def _agent_fields(store, root: str, meta: dict) -> dict:
    registered = store.agent(root, meta['slug'])
    known = registered or {}
    open_count = 0
    if registered:
        mine = store.list_open(_owner_of(root), agent_key=registered['agent_key'])
        open_count = len(mine)
    return {
        'slug': meta['slug'],
        'name': meta.get('name') or meta['slug'],
        'support': R.engine_support(meta.get('provider') or ''),
        'registered': registered is not None,
        'agent_key': known.get('agent_key'),
        'enabled': bool(known.get('enabled')),
        'status': known.get('status') or 'unregistered',
        'config_version': known.get('config_version'),
        'goals_open': open_count,
        'reviewer': _reviewer_fields(store, root, registered),
    }


def register_agents(app, deps: ResonanceApiDeps):
    """Per-assistant routes: list, Auto switch, confirm a returning assistant, assign a goal.

    main.py calls this AFTER its last route, so the order of the older routes in
    tests/python/route_table.json does not move."""

    def session_state(store, root: str, slug: str, session_id: str, pin: bool = True):
        """Can the open session use the assistant's current key? Answered with the same resolver as
        run_turn (`session_agent`), so it holds for the next turn. An old session is never moved to a
        new key here."""
        if not session_id:
            return None
        row = deps.session_store().get_session(session_id) or {}
        same_brain = bool(row) and deps.brain_key(row.get('brain') or '') == root
        if not same_brain or row.get('channel') != f'agent:{slug}':
            return 'not_this_agent'
        current = store.agent(root, slug)
        resolved = store.session_agent(root, session_id, slug, row.get('created_at') or 0, pin=pin)
        if resolved is None or current is None:
            return 'needs_new_session'
        return 'ready' if resolved['agent_key'] == current['agent_key'] else 'needs_new_session'

    # A plain `def` on purpose: this read opens SQLite several times per assistant and reads every
    # assistant file. As `async def` it ran on the event loop, and on the owner's VPS the whole
    # Partners page (static files too) queued behind it. FastAPI runs a `def` route in a thread.
    @app.get('/resonance/agents')
    def resonance_agents(brain: str = 'brain', slug: str = '', session_id: str = ''):
        """The brain's assistants with their Auto state. Reading never creates the store: before it
        exists every assistant is simply unregistered.

        With `slug` and `session_id` (the session open on the Partners page) the answer also carries
        `session` (ready, needs_new_session or not_this_agent), asked with run_turn's rules WITHOUT
        pinning anything. The page reads it on every open, session switch and reload."""
        root, owner = _brain_scope(deps, brain)
        if root is None:
            return _err(404, *_BRAIN_MISSING)
        metas = deps.agents_meta(root) or []
        wants_session = bool(slug and session_id)
        if not _store_exists():
            return {
                'ok': True,
                'agents': [_blank_agent_row(meta) for meta in metas],
                'orphans': [],
                'unassigned': 0,
                'legacy_brain_switch': R.enabled_for(root),
                'session': 'needs_new_session' if wants_session else None,
            }
        store = deps.store()
        on_disk = {meta['slug'] for meta in metas}
        # One pass settles presence: a key still `active` whose file is gone becomes `missing` as soon
        # as the host sees it, and a `missing` one is restored without asking when nothing needs a
        # decision. The same pass records which Store pack each file came from.
        pack_by_slug = agent_presence.pack_map(root)
        agent_presence.sync(store, root, on_disk, pack_by_slug)
        listed = []
        for meta in metas:
            row = _agent_fields(store, root, meta)
            row.update(_pack_fields(pack_by_slug, meta['slug']))
            listed.append(row)
        # Keys still alive whose file was deleted or renamed by hand: shown apart, with their stuck
        # goals, so the owner notices them.
        orphans = []
        for known in store.agents(root):
            if known['slug'] in on_disk:
                continue
            orphans.append(
                {
                    'slug': known['slug'],
                    'agent_key': known['agent_key'],
                    'status': known['status'],
                    'enabled': known['enabled'],
                    'goals_open': len(store.list_open(owner, agent_key=known['agent_key'])),
                }
            )
        state = session_state(store, root, slug, session_id, pin=False) if wants_session else None
        return {
            'ok': True,
            'agents': listed,
            'orphans': orphans,
            'unassigned': len(store.list_open(owner, unassigned=True)),
            'legacy_brain_switch': R.enabled_for(root),
            'session': state,
        }

    @app.post('/resonance/agents/toggle')
    async def resonance_agent_toggle(request: Request, brain: str = 'brain'):
        """The owner switches Auto on or off for ONE assistant. No tool can reach this route: it only
        sits behind the dashboard's auth and CSRF layer.

        Switching on needs the assistant's file to exist; the first switch-on issues its key. With the
        open session's `session_id`, `session` says ready, or needs_new_session when that session
        cannot use the current key (the host opens a new one)."""
        root, owner = _brain_scope(deps, brain)
        if root is None:
            return _err(404, *_BRAIN_MISSING)
        payload = await _body(request)
        slug = str(payload.get('slug') or '').strip()
        turning_on = _truthy(payload.get('enabled', ''))
        if not slug:
            return _err(400, 'Thiếu trợ lý', 'Missing assistant')
        if not turning_on and slug.lower() == 'naota-core':
            # The system assistant always runs with Auto on.
            return _err(
                403,
                'Naota Core luôn bật Auto, không tắt được',
                'Auto is always on for Naota Core and cannot be switched off',
            )
        if turning_on and deps.agent_file(root, slug) is None:
            # The file is gone: a key still marked active is settled as missing right away.
            store = deps.store() if _store_exists() else None
            current = store.agent(root, slug) if store else None
            if current is not None and current['status'] == 'active':
                store.agent_mark_missing(root, current['agent_key'])
            return _err(
                404, 'Không có file trợ lý này trong brain', 'No such assistant file in this brain'
            )
        if not turning_on and not _store_exists():
            await _announce_agents(deps)
            return {'ok': True, 'agent': None, 'session': None}
        store = deps.store()
        try:
            changed = store.agent_set_enabled(owner, slug, turning_on)
        except RS.AgentStateError as exc:
            return _err(
                409,
                f'Trợ lý cần chủ dự án xác nhận trước: {exc}',
                f'The assistant needs confirmation first: {exc}',
                agent=store.agent(root, slug),
            )
        if turning_on and changed is not None:
            store.wake_agent_goals(root, changed['agent_key'])
        await _announce_agents(deps)
        state = None
        if turning_on:
            open_session = str(payload.get('session_id') or '')
            state = session_state(store, root, slug, open_session)
        return {'ok': True, 'agent': changed, 'session': state}

    @app.post('/resonance/agents/confirm')
    async def resonance_agent_confirm(request: Request, brain: str = 'brain'):
        """A `missing` assistant whose file came back. `same=true` keeps its key (it is the same
        assistant); `same=false` issues a new key, switched off, and the old goals and sessions stay
        with the old key. The file has to be there."""
        root, owner = _brain_scope(deps, brain)
        if root is None:
            return _err(404, *_BRAIN_MISSING)
        if not _store_exists():
            return _err(404, *_NONE_REGISTERED)
        payload = await _body(request)
        store = deps.store()
        pack_id = str(payload.get('pack') or '').strip()
        if pack_id:
            return await confirm_whole_pack(store, root, owner, pack_id)
        current = store.agent_by_key(root, str(payload.get('agent_key') or ''))
        if current is None:
            return _err(404, *_ASSISTANT_MISSING)
        if deps.agent_file(root, current['slug']) is None:
            return _err(
                409,
                'File trợ lý chưa có lại trong brain',
                'The assistant file is not back in this brain',
            )
        keep_identity = _truthy(payload.get('same', ''))
        try:
            confirmed = store.agent_confirm(owner, current['agent_key'], keep_identity)
        except RS.AgentStateError as exc:
            return _err(409, str(exc), str(exc), agent=current)
        if keep_identity and confirmed['enabled']:
            store.wake_agent_goals(root, confirmed['agent_key'], _CONFIRM_NOTE)
        await _announce_agents(deps)
        return {'ok': True, 'agent': confirmed}

    async def confirm_whole_pack(store, root: str, owner, pack_id: str):
        """`pack` in the confirm body: one click says "same assistant" for EVERY waiting assistant
        of one Store pack. The set is decided here, never by the client: `missing` keys whose file
        is back and is still that pack's own untouched file. Always "same", because a new identity
        is a per-assistant choice made on that assistant's own panel."""

        def confirm_all():
            pack_by_slug = agent_presence.pack_map(root)
            confirmed = []
            for known in store.agents(root):
                waiting = known['status'] == 'missing'
                from_pack = pack_by_slug.get(known['slug']) == pack_id
                if not (waiting and from_pack) or deps.agent_file(root, known['slug']) is None:
                    continue
                try:
                    back = store.agent_confirm(owner, known['agent_key'], True)
                except RS.AgentStateError:
                    continue
                if back['enabled']:
                    store.wake_agent_goals(root, back['agent_key'], _CONFIRM_NOTE)
                confirmed.append(back)
            return confirmed

        confirmed = await asyncio.to_thread(confirm_all)
        await _announce_agents(deps)
        return {'ok': True, 'agents': confirmed, 'confirmed': len(confirmed)}

    @app.post('/goals/{goal_id}/assign')
    async def goal_assign(goal_id: str, request: Request, brain: str = 'brain'):
        """Hand an unassigned goal, ONCE, to an active assistant of the same brain. Compare-and-set
        on expected_revision."""
        root, owner = _brain_scope(deps, brain)
        if root is None:
            return _err(404, *_BRAIN_MISSING)
        payload = await _body(request)
        try:
            revision = int(payload.get('expected_revision'))
        except (TypeError, ValueError):
            return _err(400, 'Cần expected_revision', 'expected_revision is required')
        store = deps.store()
        target_key = str(payload.get('agent_key') or '')
        try:
            store.assign_goal(owner, goal_id, target_key, revision)
        except RS.ScopeError:
            return _err(404, *_GOAL_MISSING)
        except RS.ConflictError as exc:
            return _err(
                409,
                f'Mục tiêu đã đổi: {exc}',
                f'The goal changed: {exc}',
                goal=await _view(store, owner, goal_id, root),
            )
        except RS.AgentStateError as exc:
            return _err(400, str(exc), str(exc))
        return {'ok': True, 'goal': await _view(store, owner, goal_id, root)}


def _digest(text) -> str:
    return hashlib.sha256(str(text or '').encode('utf-8')).hexdigest()


def register_learning(app, deps: ResonanceApiDeps):
    """Learning routes: the owner's reaction on a notice the host wrote, and an assistant's lessons.

    Registered after main.py's last route, like register_agents. Owner only, through the dashboard's
    auth and CSRF layer; no tool reaches them. A reaction never calls `advance`, never moves the
    schedule and never calls a model."""
    import resonance_learning as L

    def receipt_checker(sessions):
        """A reaction counts only while the notice it points at still reads the same."""

        def still_there(session_id: str, message_id: int, content_sha: str) -> bool:
            receipt = sessions.report_receipt_by_message(session_id, int(message_id))
            return receipt is not None and _digest(receipt.get('content')) == content_sha

        return still_there

    def not_a_notice() -> JSONResponse:
        return _err(
            400,
            'Chỉ phản hồi được trên tin báo của trợ lý',
            'Feedback is only for assistant notices',
        )

    def message_ref_from(args: dict) -> str:
        """The `message_ref` (msg:<session>:<id>) if sent; otherwise it is looked up from what the
        card block of the notice carries: open session, report key and goal, via the host's receipt
        (no receipt, no notice). The chat page may send an empty session; then the report key and the
        goal are enough."""
        given = str(args.get('message_ref') or '')
        if given:
            return given
        session_id = str(args.get('session_id') or '')
        report_key = str(args.get('report') or '')
        goal_id = str(args.get('goal_id') or '')
        if not report_key or not goal_id:
            return ''
        sessions = deps.session_store()
        if session_id:
            receipt = sessions.report_receipt(session_id, report_key, goal_id)
            return f'msg:{session_id}:{receipt["id"] if receipt else 0}'
        # The page drawing the notice (the Partners page above all) may not know the open session.
        # A report key belongs to one message only, so a single receipt for key and goal is used;
        # brain, role and card block are still checked afterwards.
        matches = sessions.report_receipts_for(report_key, goal_id)
        if len(matches) != 1:
            return ''
        return f'msg:{matches[0]["session_id"]}:{matches[0]["message_id"]}'

    def reaction_source(store, root: str, ref: str):
        """Build what a reaction points at from the host's report receipt.
        Returns (source, None) or (None, error response)."""
        parsed = _split_message_ref(ref)
        if parsed is None:
            return None, _err(400, *_BAD_MESSAGE_REF)
        session_id, message_id = parsed
        sessions = deps.session_store()
        session = sessions.get_session(session_id) or {}
        if not session or deps.brain_key(session.get('brain') or '') != root:
            return None, _err(404, *_SESSION_MISSING)
        receipt = sessions.report_receipt_by_message(session_id, message_id)
        report_key = str((receipt or {}).get('report_key') or '')
        outbox_tag, _, outbox_num = report_key.partition(':')
        if (
            receipt is None
            or receipt.get('role') != 'assistant'
            or outbox_tag != 'outbox'
            or not outbox_num.isdigit()
        ):
            return None, not_a_notice()
        cited = any(
            block.get('report') == report_key and block.get('goal_id') == receipt.get('goal_id')
            for block in R.parse_goal_blocks(receipt.get('content') or '')
        )
        if not cited:
            return None, not_a_notice()
        outbox = store.outbox_row(int(outbox_num))
        if outbox is None or outbox['goal_id'] != receipt.get('goal_id'):
            return None, not_a_notice()
        if outbox['brain_id'] != root:
            return None, _err(404, 'Không có tin này trong brain', 'No such message in this brain')
        sent = outbox.get('payload') or {}
        shown = (sent.get('presentation') or {}).get('detail') or 'full'
        return {
            'session_id': session_id,
            'message_id': message_id,
            'report_key': report_key,
            'goal_id': outbox['goal_id'],
            'revision': int(sent.get('revision') or 0),
            'notice_kind': outbox['kind'],
            'presentation': str(shown),
            'content_sha': _digest(receipt.get('content')),
        }, None

    @app.get('/resonance/reactions')
    async def resonance_reaction_get(
        brain: str = 'brain',
        message_ref: str = '',
        session_id: str = '',
        report: str = '',
        goal_id: str = '',
    ):
        """The owner's current reaction on one notice, so the buttons show the right state."""
        root, owner = _brain_scope(deps, brain)
        if root is None:
            return _err(404, *_BRAIN_MISSING)
        lookup = {
            'message_ref': message_ref,
            'session_id': session_id,
            'report': report,
            'goal_id': goal_id,
        }

        def read():
            if not _store_exists():
                return {'ok': True, 'reaction': None}
            store = deps.store()
            source, problem = reaction_source(store, root, message_ref_from(lookup))
            if problem:
                return problem
            current = store.reaction_of(owner, source['session_id'], source['message_id'])
            return {'ok': True, 'reaction': current, 'notice_kind': source['notice_kind']}

        return await asyncio.to_thread(read)

    @app.post('/resonance/reactions')
    async def resonance_reaction(request: Request, brain: str = 'brain'):
        """The owner likes or dislikes (with a reason) ONE notice the host wrote. The value is set
        to what the request says; `nonce` stops a resend from writing twice."""
        root, owner = _brain_scope(deps, brain)
        if root is None:
            return _err(404, *_BRAIN_MISSING)
        if not _store_exists():
            return _err(404, *_NONE_REGISTERED)
        payload = await _body(request)

        def write():
            store = deps.store()
            source, problem = reaction_source(store, root, message_ref_from(payload))
            if problem:
                return problem
            try:
                saved = store.record_reaction(
                    owner,
                    source,
                    str(payload.get('value') or ''),
                    str(payload.get('reason') or ''),
                    str(payload.get('nonce') or ''),
                    alive=receipt_checker(deps.session_store()),
                )
            except RS.ScopeError:
                return _err(404, *_GOAL_MISSING)
            except RS.AgentStateError as exc:
                return _err(
                    409,
                    f'Trợ lý của tin này không còn: {exc}',
                    f'The assistant of this notice is gone: {exc}',
                )
            except R.GoalRejected as exc:
                return _err(400, f'Chưa ghi được: {exc}', f'Not recorded: {exc}')
            except PermissionError as exc:
                return _err(403, str(exc), str(exc))
            return {'ok': True, **saved}

        return await asyncio.to_thread(write)

    def lesson_preview(store, owner, lesson: dict) -> Optional[dict]:
        """For a presentation-lane proposal: the old and new wording of the SAME notice, rendered
        from fixed templates (no model call)."""
        if lesson.get('lane') != 'presentation':
            return None
        if lesson.get('key') != 'notice_detail':
            return {'kind': 'ping', 'from': lesson.get('from_value'), 'to': lesson.get('to_value')}
        evidence = (lesson.get('evidence') or {}).get('reactions') or []
        for ref in evidence:
            try:
                reaction_id = int(str(ref).split(':', 1)[1].split('@', 1)[0])
            except (IndexError, ValueError):
                continue
            reaction = store.reaction_row(owner, reaction_id)
            if not reaction:
                continue
            outbox = store.outbox_row(int(str(reaction['report_key']).split(':', 1)[1]))
            goal = store.get(owner, reaction['goal_id'])
            if outbox is None or goal is None:
                continue
            kind, sent = outbox['kind'], outbox['payload']
            before = {'detail': lesson.get('from_value') or 'full'}
            after = {'detail': lesson.get('to_value') or 'full'}
            return {
                'kind': 'detail',
                'notice_kind': kind,
                'old': R.notice_text(goal, kind, sent, before),
                'new': R.notice_text(goal, kind, sent, after),
            }
        return None

    def presentation_of(store, root: str, agent_key: str) -> dict:
        merged = dict(L.default_presentation())
        merged.update(store.presentation(root, agent_key))
        return merged

    @app.get('/resonance/lessons')
    async def resonance_lessons(brain: str = 'brain', agent_key: str = ''):
        """One assistant's lessons: proposals (with a preview), active ones, a short history and the
        last 30 days of feedback."""
        root, owner = _brain_scope(deps, brain)
        if root is None:
            return _err(404, *_BRAIN_MISSING)

        def read():
            if not agent_key or not _store_exists():
                return {
                    'ok': True,
                    'lessons': [],
                    'stats': {},
                    'presentation': L.default_presentation(),
                }
            store = deps.store()
            if store.agent_by_key(root, agent_key) is None:
                return _err(404, *_ASSISTANT_MISSING)
            found = store.agent_lessons(
                owner, agent_key, alive=receipt_checker(deps.session_store())
            )
            for lesson in found['lessons']:
                if lesson['status'] == 'proposed':
                    lesson['preview'] = lesson_preview(store, owner, lesson)
                if lesson['lane'] == 'method':
                    # Translated labels for the method and the goal's understanding, so the
                    # Lessons section never shows a raw code.
                    goal = store.get(owner, lesson['goal_id'])
                    lesson['to_label'] = R._t(*R._method_label(lesson['to_value']))
                    lesson['goal_label'] = (goal.understanding if goal else '') or ''
            return {'ok': True, **found, 'presentation': presentation_of(store, root, agent_key)}

        return await asyncio.to_thread(read)

    @app.post('/resonance/lessons/{lesson_id}/decision')
    async def resonance_lesson_decision(lesson_id: str, request: Request, brain: str = 'brain'):
        """The owner applies (presentation lane), skips or withdraws a lesson. A state clash or a
        changed underlying setting answers 409 with the lesson as it is now, so the page can redraw
        (Skip becomes Withdraw once the trial was applied, for instance)."""
        root, owner = _brain_scope(deps, brain)
        if root is None:
            return _err(404, *_BRAIN_MISSING)
        if not _store_exists():
            return _err(404, 'Không có bài học này', 'No such lesson')
        payload = await _body(request)

        def decide():
            store = deps.store()
            seen_at = payload.get('expected_updated_at')
            try:
                # Applying re-checks the deadline and how many evidence notices are still alive
                # inside the same transaction.
                outcome = store.lesson_decide(
                    owner,
                    lesson_id,
                    str(payload.get('action') or ''),
                    str(payload.get('expected_status') or '') or None,
                    None if seen_at in (None, '') else float(seen_at),
                    alive=receipt_checker(deps.session_store()),
                )
            except RS.ScopeError:
                return _err(404, 'Không có bài học này trong brain', 'No such lesson in this brain')
            except R.GoalRejected as exc:
                return _err(400, str(exc), str(exc))
            except PermissionError as exc:
                return _err(403, str(exc), str(exc))
            except (TypeError, ValueError):
                return _err(400, 'expected_updated_at không hợp lệ', 'Invalid expected_updated_at')
            if not outcome.get('ok'):
                return _err(
                    409,
                    'Bài học đã đổi, xem lại',
                    'The lesson changed, please review',
                    lesson=outcome.get('lesson'),
                    conflict=outcome.get('conflict'),
                )
            lesson = outcome['lesson']
            return {
                'ok': True,
                'lesson': lesson,
                'presentation': presentation_of(store, root, lesson['agent_key']),
            }

        return await asyncio.to_thread(decide)


def register_a4(app, deps: ResonanceApiDeps):
    """Draft preview route. Registered after every older route; the route table only grows at the end."""

    @app.get('/goals/{goal_id}/drafts/{submission_id}')
    async def goal_draft(goal_id: str, submission_id: str, brain: str = 'brain'):
        """Read-only preview of ONE submission of a goal (a draft waiting for the owner's go-ahead).
        The bytes come from the draft file the host wrote inside the goal's work area and must match
        the sha in the ledger; no other file is ever read."""
        root, owner = _brain_scope(deps, brain)
        if root is None:
            return _err(404, *_BRAIN_MISSING)
        store = deps.store()

        def load():
            goal = store.get(owner, goal_id)
            entry = store.submission(owner, submission_id)
            if goal is None or entry is None or entry['goal_id'] != goal_id:
                return None
            draft = Path(str(entry.get('draft_ref') or ''))
            try:
                draft.resolve().relative_to(Path(goal.output_root).resolve())
                raw = draft.read_bytes()
            except Exception:  # noqa: BLE001
                return None
            if R._sha(raw) != entry['sha256']:
                return None
            return {
                'submission_id': entry['id'],
                'sha256': entry['sha256'],
                'status': entry['status'],
                'content': raw.decode('utf-8', errors='replace'),
            }

        preview = await asyncio.to_thread(load)
        if preview is None:
            return _err(404, 'Không có bản nháp này', 'No such draft')
        return {'ok': True, **preview}


def register_a5(app, deps: ResonanceApiDeps):
    """Working-pair and review routes. Registered after every older route (table only grows at the end)."""

    @app.post('/resonance/agents/reviewer')
    async def resonance_agent_reviewer(request: Request, brain: str = 'brain'):
        """Fixed reviewers for new goals are gone. The route stays so a dashboard still cached in a
        browser gets a clear answer instead of an odd error: clearing the choice succeeds and does
        nothing, picking someone answers 410. A check is now a separate job given to a suitable
        assistant on the Jobs tab."""
        root, _owner = _brain_scope(deps, brain)
        if root is None:
            return _err(404, *_BRAIN_MISSING)
        payload = await _body(request)
        if not str(payload.get('reviewer_slug') or '').strip():
            return {'ok': True, 'pair': None, 'removed': True}
        return _err(
            410,
            'Naota đã bỏ người review cố định. Cần kiểm chứng thì giao một việc riêng cho trợ lý phù hợp '
            'ở tab Công việc.',
            'Fixed reviewers were removed. To get a check, assign a separate job to a suitable assistant on '
            'the Jobs tab.',
            removed=True,
        )

    @app.post('/goals/{goal_id}/reviewer/enable')
    async def goal_reviewer_enable(goal_id: str, request: Request, brain: str = 'brain'):
        """The card's "turn the reviewer back on" button. It sends the DURABLE key of the reviewer the
        card shows; the store checks, in one transaction, that the goal is still pinned to that key and
        the key is active before switching it on. A stale card (reviewer retired, a new assistant with
        the same slug, team dropped) gets 409 with the fresh state and nobody is switched on. The
        assistant page's own switch still goes through `/resonance/agents/toggle`."""
        root, owner = _brain_scope(deps, brain)
        if root is None:
            return _err(404, *_BRAIN_MISSING)
        if not _store_exists():
            return _err(404, 'Không có mục tiêu này', 'No such goal')
        payload = await _body(request)
        reviewer_key = str(payload.get('agent_key') or '').strip()
        store = deps.store()
        current = None
        if reviewer_key:
            current = await asyncio.to_thread(store.agent_by_key, root, reviewer_key)
        file_gone = (
            current is not None
            and current['status'] == 'active'
            and deps.agent_file(root, current['slug']) is None
        )
        if file_gone:
            await asyncio.to_thread(store.agent_mark_missing, root, reviewer_key)
            return _err(
                409,
                'File của người review không còn trong brain',
                'The reviewer file is missing from this brain',
                goal=await _view(store, owner, goal_id, root),
            )
        try:
            enabled = await asyncio.to_thread(
                store.team_reviewer_enable, owner, goal_id, reviewer_key
            )
        except RS.ScopeError:
            return _err(404, 'Không có mục tiêu này', 'No such goal')
        except RS.ConflictError as exc:
            return _err(
                409,
                f'Người review trên thẻ không còn là người review của mục tiêu ({exc})',
                f"The reviewer on this card is no longer the goal's reviewer ({exc})",
                goal=await _view(store, owner, goal_id, root),
            )
        await asyncio.to_thread(store.wake_agent_goals, root, enabled['agent_key'])
        return {'ok': True, 'agent': enabled, 'goal': await _view(store, owner, goal_id, root)}
