"""The concrete dependencies of the owner trial service; building them captures and queries nothing.

Only explicit write operations go through this factory. Routes that read cold historical metadata
must use read_existing and its scoped readers and leave these sources unwarmed. HTTP
authorization, dispatch and lifespan registration are wired elsewhere.
"""

from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path
from types import ModuleType

import evidence_store
import improvement_assets
import improvement_blobs
import improvement_store as IM
import improvement_trial_dashboard as dashboard
import improvement_trial_file_sources as file_sources
import improvement_trial_host as trial_host
import improvement_trial_plugins as trial_plugins
import improvement_trial_selection as engine_selection
import improvement_trial_sql_context as sql_context
import resonance_store

_SERVER = Path(__file__).resolve().parent
_SELECTION_FIELDS = {'source_ref', 'timezone', 'data_period', 'cutoff', 'schema'}
_SKILL = re.compile(r'skills/([a-z0-9][a-z0-9_-]{0,127})/SKILL\.md\Z')
_MAX_SELECTIONS = 1000
# What a lookup on a swapped or half-torn-down source can raise.
_LOOKUP_FAILURES = (AttributeError, TypeError, OSError)
_TRIAL_SCHEMA = 3
_MAX_TARGETS = 20
_TRIAL_OWNERSHIPS = ('user_protected', 'user_managed')
# Fields of an observed target that come from the freshly captured source, not the stored row.
_CAPTURED_FIELDS = (
    'kind',
    'canonical_ref',
    'identity',
    'source_hash',
    'protected_hash',
    'ownership',
)


class _RetainedDashboard:
    """Collect only while the captured sources are still the ordinary ones.

    The per-store SQL locks protect the reads themselves. These checks refuse a singleton or
    member that was swapped before or during collection, instead of quietly switching to a new
    authority.
    """

    def __init__(self, collector, check) -> None:
        self._collector = collector
        self._check = check

    def _guarded(self, call, *args, **options):
        self._check()
        outcome = call(*args, **options)
        self._check()
        return outcome

    def __call__(self, *args) -> dict:
        return self._guarded(self._collector, *args)

    def revalidate(self, *args, frozen_capture) -> dict:
        return self._guarded(self._collector.revalidate, *args, frozen_capture=frozen_capture)

    def recipe_capture(self, *args, frozen_capture) -> dict:
        return self._guarded(self._collector.recipe_capture, *args, frozen_capture=frozen_capture)


def _valid_selection(selection, seen) -> bool:
    return (
        type(selection) is dict
        and set(selection) == _SELECTION_FIELDS
        and type(selection['source_ref']) is str
        and selection['source_ref'] not in seen
    )


def _selection_policies(selections) -> dict:
    """source_ref -> the fixture policy the owner chose for it, requiring the current version."""
    if type(selections) is not list or not 1 <= len(selections) <= _MAX_SELECTIONS:
        raise ValueError('invalid_trial_source_selections')
    by_ref = {}
    for entry in selections:
        if not _valid_selection(entry, by_ref):
            raise ValueError('invalid_trial_source_selections')
        policy = {key: entry[key] for key in _SELECTION_FIELDS - {'source_ref'}}
        policy['freshness_policy'] = 'require_current_version'
        by_ref[entry['source_ref']] = policy
    return by_ref


def _fixtures(selections) -> file_sources.BrainFileFixtures:
    if selections is None:
        return file_sources.BrainFileFixtures()
    return file_sources.BrainFileFixtures(_selection_policies(selections))


def _is_server_module(module, name: str) -> bool:
    """`module` is the one loaded under `name` from this server folder."""
    return (
        type(module) is ModuleType
        and sys.modules.get(name) is module
        and Path(module.__file__).resolve() == _SERVER / (name + '.py')
    )


def _stores_in_place(main, assets, state: Path) -> bool:
    """The improvement store, its blobs and the settings file all live under `state`."""
    return (
        Path(assets.store.path) == state / 'resonance.sqlite3'
        and assets.blobs.root == state / 'improvement'
        and main.cfgmod.SETTINGS_PATH == state / 'settings.json'
    )


def _valid_target_ids(identifiers) -> bool:
    return (
        type(identifiers) is list
        and 1 <= len(identifiers) <= _MAX_TARGETS
        and all(type(identifier) is str for identifier in identifiers)
        and len(set(identifiers)) == len(identifiers)
    )


def _skill_name(row):
    """The skill slug of a live, user-owned skill target row, or None when it is not one."""
    if row is None:
        return None
    match = _SKILL.fullmatch(row['canonical_ref'])
    usable = row['status'] == 'live' and row['kind'] == 'skill' and match is not None
    if not usable or row['ownership'] not in _TRIAL_OWNERSHIPS:
        return None
    return match.group(1)


def dashboard_host(main, assets, *, source_selections=None) -> trial_host.HostContextStore:
    """Put together the real, already initialized production sources and host-only callbacks.

    Nothing runs here: no store constructor, mutable CLI finder, config reader, live prompt
    builder, native authentication or query. Sources are only observed when the caller
    explicitly creates or guards a context through the host this returns.
    """
    concrete = (
        _is_server_module(main, 'main')
        and type(assets) is IM.ImprovementStore
        and type(assets.store) is resonance_store.GoalStore
        and type(assets.blobs) is improvement_blobs.RevisionBlobs
    )
    if not concrete:
        raise TypeError('concrete_trial_service_dependencies_required')
    for name, module in (
        ('sessions', main.sessions),
        ('config', main.cfgmod),
        ('workflow_runs', sys.modules.get('workflow_runs')),
    ):
        if not _is_server_module(module, name):
            raise TypeError('concrete_trial_service_dependencies_required')
    state_dir = Path(main.cfgmod.STATE_DIR)
    if not (state_dir.is_absolute() and _stores_in_place(main, assets, state_dir)):
        raise ValueError('trial_service_store_mismatch')
    runs_module = sys.modules.get('workflow_runs')
    cli = sys.modules.get('claude_cli')
    sdk = sys.modules.get('claude_sdk_engine')
    packs = sys.modules.get('packs')
    sessions_module = main.sessions
    session_store = getattr(sessions_module, '_store', None)
    runs_store = getattr(runs_module, '_STORE', None)
    alive = (
        session_store is not None
        and type(session_store) is sessions_module.SessionStore
        and runs_store is not None
        and type(runs_store) is runs_module.WorkflowRunStore
        and all(type(module) is ModuleType for module in (cli, sdk, packs))
    )
    if not alive:
        raise ValueError('trial_service_source_lifetime_unavailable')
    session_path = Path(session_store.db_path)
    runs_path = Path(runs_store.path)
    sources = {
        session_path: sql_context.ExistingSQLiteSource(
            session_path, session_store._conn, session_store._lock
        ),
        runs_path: sql_context.ExistingSQLiteSource(runs_path, runs_store._db, runs_store._lock),
    }
    sql = sql_context.SQLiteContextProjection(
        session_path,
        runs_path,
        existing_sources=sources,
        principal_type=resonance_store.Principal,
        redactor=evidence_store.redact,
    )
    plugins = trial_plugins.PluginCapabilityProjection(
        host=main.plugins_host, packs_host=packs, redactor=evidence_store.redact
    )
    collector = dashboard.DashboardContextCapture(
        host=main,
        sql=sql,
        plugins=plugins,
        project_root=main.CLAUDE_MD_PATH.parent,
        state_root=state_dir,
        native_user_root=Path.home() / '.claude',
    )
    # (owner, attribute, object it must still be) for everything captured above.
    pinned = (
        (main, 'sessions', sessions_module),
        (main, 'cfgmod', main.cfgmod),
        (sessions_module, '_store', session_store),
        (runs_module, '_STORE', runs_store),
        (session_store, '_conn', session_store._conn),
        (session_store, '_lock', session_store._lock),
        (runs_store, '_db', runs_store._db),
        (runs_store, '_lock', runs_store._lock),
        (assets, 'store', assets.store),
        (assets, 'blobs', assets.blobs),
    )
    loaded = {
        module.__name__: module
        for module in (main, sessions_module, main.cfgmod, runs_module, cli, sdk, packs)
    }

    def current_sources() -> None:
        try:
            still = (
                all(sys.modules.get(name) is module for name, module in loaded.items())
                and all(getattr(holder, field, None) is value for holder, field, value in pinned)
                and Path(session_store.db_path) == session_path
                and Path(runs_store.path) == runs_path
                and Path(main.cfgmod.STATE_DIR) == state_dir
                and _stores_in_place(main, assets, state_dir)
            )
        except _LOOKUP_FAILURES:
            raise ValueError('trial_service_source_lifetime_changed') from None
        if not still:
            raise ValueError('trial_service_source_lifetime_changed')

    def selected_engine() -> dict:
        current_sources()
        engine = engine_selection.create_pin(
            main.cfgmod.SETTINGS_PATH, engine_selection.resolve_sdk_cli(cli, sdk, state_dir)
        )
        current_sources()
        return engine

    def observe(root, row):
        slug = _skill_name(row)
        if slug is None:
            raise PermissionError('trial_target_unavailable')
        captured, _ = improvement_assets.capture_source(
            root, 'skill', slug, pack_state_dir=state_dir / 'packs-state'
        )
        observed = {field: row[field] for field in trial_host.TARGET_FIELDS}
        observed.update((field, getattr(captured, field)) for field in _CAPTURED_FIELDS)
        return observed

    def targets(principal, identifiers) -> list:
        current_sources()
        root = file_sources._root(principal)
        if not _valid_target_ids(identifiers):
            raise ValueError('invalid_trial_target_selection')
        stored = {row['id']: row for row in assets.targets(principal)}
        observed = [observe(root, stored.get(identifier)) for identifier in identifiers]
        current_sources()
        return sorted(observed, key=lambda entry: entry['id'])

    current_sources()
    return trial_host.HostContextStore(
        assets,
        context_capture=_RetainedDashboard(collector, current_sources),
        selected_engine=selected_engine,
        target_observer=targets,
        fixture_observer=_fixtures(source_selections),
    )


async def _settle(awaitable):
    """Wait for `awaitable` through the runner's drain; returns (outcome, cancellation or None).

    The outcome is the value or the exception it ended with.
    """
    import improvement_trial_runner as runner

    outcomes, cancelled = await runner._drain(asyncio.gather(awaitable, return_exceptions=True))
    return outcomes[0], cancelled


def _reraise(candidate) -> None:
    """Raise `candidate` when it is an exception (a failure or a cancellation); else nothing."""
    if isinstance(candidate, BaseException):
        raise candidate


class OwnerTrialService:
    """Carries an explicit start from preflight through durable admission to dispatch.

    Production builds it with dashboard_host; no request can supply a host, adapter or runner.
    The service has to close before the native source lifetimes it relies on.
    """

    def __init__(self, host, *, checker_registry=None) -> None:
        import improvement_trial_admission as admission_module
        import improvement_trial_runner as runner
        import improvement_trial_tasks as tasks_module

        if type(host) is not trial_host.HostContextStore:
            raise TypeError('concrete_owner_trial_host_required')
        self.host = host
        self.assets = host.assets
        admission = admission_module.TrialAdmission(host, checker_registry=checker_registry)
        self.admission = admission
        self.trials = admission.trials
        trial_runner = runner.TrialRunner(
            self.trials,
            context_loader=host.context_loader,
            live_guard=host.live_guard,
            checker_registry=checker_registry,
        )
        self.tasks = tasks_module.TrialTasks(self.trials, trial_runner)
        # (brain, event key) -> (request digest, task) of every start still running.
        self._operations: dict = {}
        self._loop = self._closing = None
        self._closed = self._cleanup_failed = False

    def _bind(self) -> None:
        running = asyncio.get_running_loop()
        if self._loop is not None and running is not self._loop:
            raise RuntimeError('trial_service_loop_changed')
        self._loop = running

    @staticmethod
    def _consume(task) -> None:
        # Fetch the exception so asyncio never reports it as unretrieved.
        if task.cancelled():
            return
        task.exception()

    async def _join(self, task) -> object:
        outcome, cancelled = await _settle(task)
        _reraise(cancelled)
        _reraise(outcome)
        return outcome

    async def start(self, principal, value) -> dict:
        import improvement_trial_records as records
        import improvement_trial_requests as requests

        self._bind()
        if self._closed:
            raise RuntimeError('trial_service_closed')
        body = requests.validate_body(value, 'start_trial')
        key = (records._brain(principal), body['event_key'])
        digest = IM._hash(body)
        running = self._operations.get(key)
        if running is not None:
            if digest != running[0]:
                raise IM.ConflictError('trial_start_identity_conflict')
            return await self._join(running[1])
        task = asyncio.create_task(self._start(principal, body))
        self._operations[key] = digest, task

        def forget(done):
            if self._operations.get(key, (None, None))[1] is done:
                del self._operations[key]
            self._consume(done)

        task.add_done_callback(forget)
        return await self._join(task)

    async def _refund_if_reserved(self, principal, trial_id):
        import improvement_trial_runner as runner

        record = await asyncio.to_thread(self.trials.get, principal, trial_id)
        if record['status'] != 'reserved':
            return
        try:
            await runner._settled_call(
                self.trials.reject_unclaimed,
                principal,
                trial_id,
                expected_generation=record['generation'],
                reason='cancelled',
            )
        except IM.ConflictError:
            # A lease that was acquired, or is someone else's opaque one, cannot be closed here.
            pass

    async def _abandon_unclaimed(self, principal, admitted) -> None:
        cleanup = asyncio.create_task(self._refund_if_reserved(principal, admitted.trial_id))
        outcome, cancelled = await _settle(cleanup)
        if isinstance(outcome, BaseException):
            self._cleanup_failed = True
        _reraise(outcome)
        _reraise(cancelled)

    async def _dispatch(self, principal, admitted) -> bool:
        """Hand an admitted trial to the dispatcher unless closing; True once it is handed off."""
        closing = self._closed
        if not closing:
            record = await asyncio.to_thread(self.trials.get, principal, admitted.trial_id)
            closing = self._closed
        if closing:
            await self._abandon_unclaimed(principal, admitted)
            return False
        if record['status'] != 'reserved':
            return False
        await self.tasks.start(principal, admitted.request, event_key=admitted.reserve_event_key)
        return True

    async def _read(self, principal, trial_id):
        import improvement_trial_views as views

        return await asyncio.to_thread(views.read_trial, self.assets, principal, trial_id)

    async def _start(self, principal, data) -> dict:
        admitted = None
        handed_off = False
        try:
            admission = asyncio.create_task(
                asyncio.to_thread(self.admission.admit, principal, data)
            )
            outcome, cancelled = await _settle(admission)
            _reraise(outcome)
            admitted = outcome
            _reraise(cancelled)
            handed_off = await self._dispatch(principal, admitted)
            return await self._read(principal, admitted.trial_id)
        except (Exception, asyncio.CancelledError):
            if not handed_off and admitted is not None:
                await self._abandon_unclaimed(principal, admitted)
            raise

    async def cancel(self, principal, identifier, *, expected_generation, event_key) -> dict:
        self._bind()
        await self.tasks.cancel(
            principal, identifier, expected_generation=expected_generation, event_key=event_key
        )
        return await self._read(principal, identifier)

    async def close(self) -> None:
        self._bind()
        self._closed = True
        closing = self._closing
        if closing is None:
            closing = self._closing = asyncio.create_task(self._close())
            closing.add_done_callback(self._consume)
        return await self._join(closing)

    async def _close(self) -> None:
        import improvement_trial_runner as runner

        # The dispatcher closes while preflight and admission work drains. A start already
        # waiting on its task reservation has to see the closed flag of Tasks as well; records
        # admitted after this are refunded by the service itself.
        dispatcher = asyncio.create_task(self.tasks.close())
        starts = [operation[1] for operation in self._operations.values()]
        outcomes, _ = await runner._drain(
            asyncio.gather(dispatcher, *starts, return_exceptions=True)
        )
        if self._cleanup_failed or isinstance(outcomes[0], BaseException):
            raise RuntimeError('trial_shutdown_incomplete')


def recover_trials(assets, principal, *, event_key) -> dict:
    """Owner recovery, safe to repeat: settles expired work and never dispatches it."""
    import improvement_trial_records as records
    import improvement_trials as trials_module

    brain = records._brain(principal)
    if IM._schema_version(assets.store) < _TRIAL_SCHEMA:
        return {'not_run': 0, 'unknown': 0}
    store = trials_module.TrialStore(assets)
    with assets.store._Tx(assets.store) as db:
        outcome = assets._replay(db, brain, event_key, 'trial_owner_recover', {})
        if outcome is None:
            outcome = store._recover_in(db, principal)
            assets._event(db, principal, event_key, 'trial_owner_recover', {}, outcome)
    store.cleanup_terminal(principal)
    return outcome
