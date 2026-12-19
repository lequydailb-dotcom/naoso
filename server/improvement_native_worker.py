"""The isolated worker's own endpoints and runtime, for the closed startup2 and startup3 packets.

The guardian and host process handles from the original launch authenticate the worker from
outside. Here the worker proves only its own real incarnation: it does not judge where a peer
came from, nor qualify any source. Configuration comes from adopting the environment; this
module builds no client."""

import asyncio
import base64
import importlib
import os
import socket
import sys
from contextlib import aclosing, asynccontextmanager, suppress
from pathlib import Path, PureWindowsPath

import improvement_native_protocol as protocol

_RETAINED = set()

_LONGEST_PATH = 32766
# FILE_ATTRIBUTE_REPARSE_POINT: a junction or another link along the scratch ancestry.
_REPARSE_POINT = 0x400
_SCRATCH_VARIABLES = ('HOME', 'USERPROFILE', 'TEMP', 'TMP', 'APPDATA', 'LOCALAPPDATA')
_PREFLIGHT_LAYOUT = (
    ('TEMP', 'tmp'),
    ('TMP', 'tmp'),
    ('NAOTA_STATE_DIR', 'host-state'),
    ('BRAINS_DIR', 'empty-brains'),
    ('OBSIDIAN_VAULT_PATH', 'empty-vault'),
    ('BRAIN_PATH', 'empty-brain'),
    ('SOURCES_PATH', 'empty-sources'),
)
_STARTUP2_KINDS = ('trial', 'operation', 'preflight')
_QUALIFIED_KINDS = ('preflight', 'trial')
_ENTRY_KINDS = {'trial': ('trial', 'preflight'), 'operation': ('operation',)}
_PINNED_IDENTITY = ('cli_hash', 'sdk_version', 'profile_hash')
_ADOPT_WAIT_S = 15
_ADOPT_DRAIN_S = 8


class NativeWorkerError(OSError):
    def __init__(self, code, session):
        super().__init__(code)
        self.owner = session


class NativeWorkerCleanupError(NativeWorkerError):
    def __init__(self, owner):
        super().__init__('native_worker_cleanup_unproven', owner)


def _odd_segment(segment: str) -> bool:
    return segment in ('.', '..') or segment.endswith((' ', '.'))


def _absolute(text):
    usable = type(text) is str and bool(text)
    usable = usable and '\x00' not in text and len(text) <= _LONGEST_PATH
    usable = usable and PureWindowsPath(text).is_absolute()
    if usable:
        tail = text.replace('\\', '/').split('/')[1:]
        usable = not any(_odd_segment(segment) for segment in tail)
    if not usable:
        raise ValueError('native_worker_path_invalid')
    return Path(text)


def _replace_environment(values):
    os.environ.clear()
    os.environ.update(values)


class _noting:
    """Record any failure, cancellation included, and carry on with the next step."""

    def __init__(self, problems):
        self.problems = problems

    def __enter__(self):
        return self

    def __exit__(self, kind, caught, trace):
        if caught is not None:
            self.problems.append(caught)
        return True


def _socket_record(name) -> dict:
    """A fresh endpoint record: acquisition is UNKNOWN until fromshare has returned."""
    return {
        'name': name,
        'state': 'acquiring',
        'socket': None,
        'channel': None,
        'acquisition_unknown': True,
        'close_succeeded': False,
        'close_authority_lost': False,
    }


class _CloseWatch:
    """A close that fails yet still took the descriptor leaves no authority to retry it."""

    def __init__(self, entry, handle):
        self.entry, self.handle = entry, handle

    def __enter__(self):
        return self

    def __exit__(self, kind, caught, trace):
        if caught is not None and self.handle.fileno() < 0:
            self.entry['close_authority_lost'] = True
        return False


def _task_unfinished(task, done) -> bool:
    return task not in done or task.cancelled()


class NativeWorkerSessionV2:
    """Adopts exactly one private host endpoint, then the image endpoints in order.

    The startup environment lives as long as the isolated process and is never put back to the
    ambient host values. Authenticating the private parent ACL, source and manifest, and fully
    verifying the workspace and current authority, stay with the host consumers. When a
    fromshare acquisition ends UNKNOWN, only draining the enclosing process settles it."""

    def __init__(self, packet, *, namespace):
        checked = protocol.validate_startup2(packet)
        fits = type(namespace) is str and namespace in _STARTUP2_KINDS
        if not fits or namespace != checked['kind']:
            raise ValueError('native_worker_namespace_invalid')
        self._setup(
            checked, namespace=namespace, binding=protocol.worker_binding(checked), qualified=False
        )

    @classmethod
    def from_startup3(cls, packet, *, namespace):
        import improvement_qualification_protocol as startup3

        checked = startup3.validate_startup3(packet)
        refused = cls is not NativeWorkerSessionV2 or namespace not in _QUALIFIED_KINDS
        refused = refused or checked['kind'] != namespace
        if not refused and namespace == 'trial':
            refused = checked['qualification']['version'] != 2
        if refused:
            raise ValueError('qualification_preflight_required')
        made = cls.__new__(cls)
        made._setup(
            checked, namespace=namespace, binding=startup3.worker_binding3(checked), qualified=True
        )
        return made

    def _setup(self, packet, *, namespace, binding, qualified):
        self._packet = packet
        self._namespace = namespace
        self._binding = binding
        self._qualification = qualified
        self._records = []
        self._channels = {}
        for empty in ('_private', '_runtime', '_loop', '_adopt_task', '_cleanup_task'):
            setattr(self, empty, None)
        for empty in ('_scratch', '_cwd'):
            setattr(self, empty, None)
        lifecycle = ('_started', '_adopted', '_closing', '_closed', '_failed')
        ownership = ('_runtime_owns_images', '_environment_started', '_environment_installed')
        for flag in lifecycle + ownership:
            setattr(self, flag, False)

    closed = property(lambda self: self._closed)

    def _live(self) -> bool:
        return self._adopted and not (self._closing or self._closed or self._failed)

    def _refuse(self, reason):
        raise NativeWorkerError(reason, self)

    def _adopted_runtime(self):
        return self._runtime if self._live() else self._refuse('native_worker_runtime_unavailable')

    runtime = property(_adopted_runtime)

    def _same_loop(self):
        loop = self._loop
        if loop is not None and asyncio.get_running_loop() is not loop:
            self._refuse('native_worker_loop_changed')

    def _usable_here(self, reason):
        self._same_loop()
        if not self._live():
            self._refuse(reason)

    # ---- Proving the incarnation and the paths ----------------------------------------------
    def _check_incarnation(self):
        import improvement_native_capture_win32 as capture_win32

        win32 = capture_win32.backend()
        me = win32.current_process()
        packet = self._packet
        same = win32.process_id(me) == os.getpid()
        same = same and os.getpid() == packet['worker_pid']
        same = same and win32.birth(me) == packet['worker_birth']
        if not same:
            self._refuse('native_worker_incarnation_mismatch')

    def _initial_scratch(self) -> Path:
        values = [os.environ.get(variable) for variable in _SCRATCH_VARIABLES]
        root = _absolute(values[0])
        for value in values:
            if type(value) is not str or _absolute(value) != root:
                self._refuse('native_worker_initial_scratch_mismatch')
        if not root.is_dir():
            self._refuse('native_worker_scratch_unavailable')
        return root

    def _check_plain_ancestry(self, root: Path):
        # Only ordinary directory ancestry is looked at; no ACL authority is claimed here.
        for step in (root, *root.parents):
            attributes = getattr(step.lstat(), 'st_file_attributes', 0)
            if step.is_symlink() or attributes & _REPARSE_POINT:
                self._refuse('native_worker_scratch_linked')

    def _check_qualification_home(self, environment):
        if not self._qualification:
            return
        import improvement_blobs

        home = _absolute(environment['HOME'])
        improvement_blobs.check_ancestry(home)
        fresh = home.is_dir() and not tuple(home.iterdir())
        if not fresh:
            self._refuse('qualification_home_not_empty')

    def _working_directory(self, root, environment) -> Path:
        if self._namespace != 'preflight':
            return _absolute(self._packet['request']['receipt']['path'])
        for variable, leaf in _PREFLIGHT_LAYOUT:
            if _absolute(environment[variable]) != root / leaf:
                self._refuse('native_worker_preflight_scratch_mismatch')
        return root

    def _prove_incarnation_and_paths(self):
        isolated = os.name == 'nt' and sys.flags.isolated and sys.flags.no_site
        if not isolated:
            self._refuse('native_worker_isolation_required')
        self._check_incarnation()
        launched_from = Path(__file__).resolve().parent
        if Path.cwd().resolve() != launched_from:
            self._refuse('native_worker_launch_directory_mismatch')
        root = self._initial_scratch()
        self._check_plain_ancestry(root)
        environment = self._packet['environment']
        self._check_qualification_home(environment)
        workdir = self._working_directory(root, environment)
        self._scratch, self._cwd = str(root), str(workdir)

    # ---- Adoption ---------------------------------------------------------------------------
    def _acquire(self, purpose, encoded):
        entry = _socket_record(purpose)
        self._records.append(entry)
        # Nothing is awaited or handed to a thread here. An exception before the socket is
        # stored leaves the acquisition UNKNOWN, even though CPython may have closed one.
        entry['socket'] = socket.fromshare(base64.b64decode(encoded, validate=True))
        entry['acquisition_unknown'] = False
        entry['state'] = 'raw_owned'
        return entry

    def _install_environment(self):
        self._environment_started = True
        _replace_environment(self._packet['environment'])
        self._environment_installed = True

    def _adopt_private(self, channel_type):
        entry = self._acquire('private', self._packet['private_share'])
        self._private = channel_type(entry['socket'], binding=self._binding, role='worker')
        entry['channel'] = self._private
        entry['state'] = 'channel_owned'

    def _adopt_images(self, channel_type):
        packet = self._packet
        for image in packet['images']:
            purpose = image['purpose']
            entry = self._acquire(purpose, image['share'])
            opened = channel_type(
                entry['socket'],
                role='worker',
                nonce=image['nonce'],
                worker_pid=packet['worker_pid'],
                worker_birth=packet['worker_birth'],
            )
            entry['channel'] = opened
            entry['state'] = 'channel_owned'
            self._channels[purpose] = opened

    def _build_runtime(self, invocations):
        if not self._qualification:
            pin = self._packet['request']['config_pin']
            return invocations(
                pin,
                image_channels=self._channels,
                emit_dispatch=self._emit_dispatch,
                environment=self._packet['environment'],
                cwd=self._cwd,
                source_policy_hash=pin['profile_hash'],
            )
        return invocations.from_qualification_worker(self)

    async def _adopt_inside(self):
        if self._closing:
            self._refuse('native_worker_closing')
        self._prove_incarnation_and_paths()
        self._install_environment()
        # Importing these has no side effects. No SDK or application configuration is imported
        # until the authenticated startup environment is in place.
        import improvement_image_channel
        import improvement_native_sdk
        import improvement_private_channel

        self._adopt_private(improvement_private_channel.PrivateWorkerChannelV2)
        self._adopt_images(improvement_image_channel.ImageMetadataChannel)
        self._runtime = self._build_runtime(improvement_native_sdk.NativeInvocationSet)
        self._runtime_owns_images = True
        await self._private.send(dict(type='endpoints_adopted'))
        if self._closing:
            self._refuse('native_worker_closing')
        self._adopted = True
        return self

    @asynccontextmanager
    async def _failing_as(self, reason, *, close):
        """Turn any failure into `reason` after marking it (and closing when asked); a
        cancellation passes on untouched."""
        try:
            yield
        except BaseException as failure:
            self._failed = True
            if close:
                await self.aclose()
            if isinstance(failure, asyncio.CancelledError):
                raise
            raise NativeWorkerError(reason, self) from None

    async def adopt(self):
        if any((self._started, self._closing, self._closed)):
            self._refuse('native_worker_adoption_refused')
        self._started, self._loop = True, asyncio.get_running_loop()
        task = self._adopt_task = asyncio.create_task(self._adopt_inside())
        async with self._failing_as('native_worker_adoption_failed', close=True):
            done, _pending = await asyncio.wait((task,), timeout=_ADOPT_WAIT_S)
            if _task_unfinished(task, done):
                self._refuse('native_worker_adoption_unproven')
            return task.result()

    # ---- The private channel ----------------------------------------------------------------
    async def _exchange(self, outgoing, body=None):
        self._usable_here('native_worker_channel_unavailable')
        channel = self._private
        async with self._failing_as('native_worker_channel_failed', close=True):
            answer = await (channel.send(body) if outgoing else channel.receive())
            return answer['body']

    async def send(self, body):
        return await self._exchange(True, body)

    async def receive(self):
        return await self._exchange(False)

    async def _emit_dispatch(self, dispatch):
        self._usable_here('native_worker_dispatch_unavailable')
        # This runs inside the runtime's open CREATE gate. Closing the worker here would wait for
        # the runtime to close, which waits for this very callback. So a failure is only marked:
        # capture and runtime unwind first, and the worker's outer finally closes.
        async with self._failing_as('native_worker_dispatch_failed', close=False):
            answer = await self._private.send(dispatch)
            return answer['body']

    # ---- Cleanup ----------------------------------------------------------------------------
    def _release(self, entry):
        handle = entry['socket']
        settled = entry['state'] == 'channel_owned' or entry['close_succeeded']
        if settled or handle is None:
            return
        closable = not entry['close_authority_lost'] and handle.fileno() >= 0
        # When closable the flag is still False, so this only ever turns it on.
        entry['close_authority_lost'] = not closable
        if closable:
            with _CloseWatch(entry, handle):
                handle.close()
            if handle.fileno() < 0:
                entry['close_succeeded'] = True
                entry['state'] = 'closed'
                return
        raise NativeWorkerCleanupError(self)

    @staticmethod
    async def _try_close(target, problems):
        if target is None:
            return
        with _noting(problems):
            await target.aclose()

    async def _drain_adoption(self, problems):
        task = self._adopt_task
        if task is None:
            return
        done, _pending = await asyncio.wait((task,), timeout=_ADOPT_DRAIN_S)
        if _task_unfinished(task, done):
            problems.append('adopt_completion_unknown')
            return
        with suppress(BaseException):
            task.result()

    def _settle_records(self, problems):
        for entry in self._records:
            with _noting(problems):
                self._release(entry)
            if entry['acquisition_unknown']:
                problems.append('socket_acquisition_unknown')
            if entry['state'] == 'channel_owned' and not entry['channel'].closed:
                problems.append('channel_completion_unknown')

    async def _close_everything(self):
        self._closing = True
        problems = []
        # Closing the metadata I/O wakes an adopt, send or receive this owner runs. It is not
        # the guardian's own independent watch over the native job draining.
        await self._try_close(self._private, problems)
        await self._drain_adoption(problems)
        await self._try_close(self._runtime, problems)
        loose_images = () if self._runtime_owns_images else list(self._channels.values())
        for opened in loose_images:
            await self._try_close(opened, problems)
        self._settle_records(problems)
        if problems:
            raise NativeWorkerCleanupError(self)
        self._closed = True
        _RETAINED.discard(self)

    def _keep_alive_and_fail(self):
        _RETAINED.add(self)
        raise NativeWorkerCleanupError(self) from None

    async def aclose(self):
        self._same_loop()
        if self._closed:
            return
        running = self._cleanup_task
        if running is None or running.done():
            running = self._cleanup_task = asyncio.create_task(self._close_everything())
        cancelled_meanwhile = settled = False
        while not settled:
            try:
                await asyncio.shield(running)
                settled = True
            except BaseException as caught:
                # Being cancelled while cleanup goes on is waited out; anything else is fatal.
                cancelled = isinstance(caught, asyncio.CancelledError)
                cancelled_meanwhile = cancelled_meanwhile or cancelled
                if not cancelled or running.cancelled():
                    self._keep_alive_and_fail()
        if cancelled_meanwhile:
            raise asyncio.CancelledError

    async def __aenter__(self):
        return await self.adopt()

    async def __aexit__(self, *exc_info):
        await self.aclose()


def _forbid(code):
    raise PermissionError(code)


def _runtime_fresh(runtime) -> bool:
    return not (
        runtime._preflight_started
        or runtime._entries
        or runtime._transport is not None
        or runtime._used
    )


async def _prepare_qualified(session, payload, runtime, kind):
    import improvement_claude
    import improvement_qualification_protocol as startup3

    if not session._environment_installed or not _runtime_fresh(runtime):
        _forbid('qualification_runtime_already_started')
    # Application imports (config's UTF-8 setup above all) may add process defaults. This
    # isolated owner puts its exact adopted environment back before any observation or client,
    # so neither an ambient value nor a caller override reaches the technical child.
    _replace_environment(session._packet['environment'])
    pinned = payload['config_pin']
    if kind not in _QUALIFIED_KINDS:
        _forbid('qualification_query_forbidden')
    unbound = kind == 'trial' and session._packet['qualification']['version'] != 2
    if unbound:
        _forbid('qualification_query_binding_required')
    identity = improvement_claude._runtime_identity(pinned)
    drifted = identity.get('platform') != sys.platform
    drifted = drifted or identity.get('managed_policy') != 'absent'
    drifted = drifted or any(identity.get(field) != pinned[field] for field in _PINNED_IDENTITY)
    if drifted:
        _forbid('qualification_runtime_drift')
    seen = await runtime.preflight(managed_policy='absent')
    observed = startup3.validate_technical_observation(seen, pin=pinned)
    verdict = {
        'supported': False,
        'account_ready': False,
        'domain': 'qualification',
        'technical_ready': True,
    }
    return verdict, observed


async def _prepare_claude(payload, runtime, kind):
    import improvement_claude

    claude = improvement_claude.ClaudeTrialAdapter(payload['config_pin'])
    admission = claude.admit_preflight()
    if admission.get('admitted') is not True:
        raise ValueError('native_preflight_not_admitted')
    policy = admission['runtime']['managed_policy']
    seen = await runtime.preflight(managed_policy=policy)
    verified = claude.verify_observed(seen)
    drift = verified.get('supported') is not True
    if not drift and kind != 'preflight':
        drift = verified.get('capability_hash') != payload['capability_hash']
    if drift:
        raise ValueError('native_worker_capability_drift')
    return verified, seen


async def prepare_native_runtime(session, payload, *, kind):
    """Admit before any CLI runs, then check the real guarded child observations."""
    bound = type(session) is NativeWorkerSessionV2
    bound = bound and session._namespace == kind and session._packet['kind'] == kind
    canonical = protocol._canonical
    if not bound or canonical(payload) != canonical(session._packet['request']):
        raise ValueError('native_worker_request_unbound')
    # Reading the runtime also demands a finished adoption on this same owner.
    runtime = session.runtime
    preparing = (
        _prepare_qualified(session, payload, runtime, kind)
        if session._qualification
        else _prepare_claude(payload, runtime, kind)
    )
    return await preparing


async def run_startup2(raw, *, entrypoint):
    """The fixed entrypoint's consumer; the first raw bytes keep the strict wire grammar."""
    startup = protocol.decode_startup2(raw)
    role = startup['kind']
    allowed = _ENTRY_KINDS[entrypoint] if entrypoint in ('trial', 'operation') else ()
    if role not in allowed:
        raise ValueError('native_worker_entrypoint_mismatch')
    return await _run_session(NativeWorkerSessionV2(startup, namespace=role), startup)


async def run_startup3(raw, *, entrypoint):
    import improvement_qualification_protocol as startup3

    startup = startup3.decode_startup3(raw)
    role = startup['kind']
    if entrypoint != 'trial' or role not in _QUALIFIED_KINDS:
        raise ValueError('qualification_preflight_required')
    session = NativeWorkerSessionV2.from_startup3(startup, namespace=role)
    return await _run_session(session, startup)


async def _serve(session, startup, role):
    if role != 'preflight':
        handler = 'improvement_worker' if role == 'trial' else 'improvement_operation_worker'
        worker = importlib.import_module(handler)
        await worker.run_request(
            startup['request'], session.receive, session.send, native_session=session
        )
        return
    _verdict, observed = await prepare_native_runtime(session, startup['request'], kind=role)
    await session.runtime.aclose()
    await session.send({'type': 'preflight_complete', 'runtime': observed})


async def _report_failure(owner, role, error):
    if not owner._adopted or owner.closed:
        return
    notice = {
        'type': 'worker_error',
        'reason': role + '_worker_failed',
        'error_type': type(error).__name__,
    }
    # A failed delivery is never covered up; the outer owner still has to close.
    with suppress(Exception):
        await owner.send(notice)


async def _run_session(owner, startup):
    role = startup['kind']
    # Whatever happens, the owner is closed on the way out.
    async with aclosing(owner):
        try:
            # Adopting installs the exact environment before any application import.
            await owner.adopt()
            await _serve(owner, startup, role)
        except Exception as error:
            await _report_failure(owner, role, error)
            raise
    return 0
