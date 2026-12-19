"""Trial scratch folders that the host owns, and the fixture reader that is a trial's only tool.

A trial never touches a live system. All it may call is `FixtureBroker`, which serves data that
was loaded and hash-checked before the trial started.
"""

from __future__ import annotations

import contextlib
import csv
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import winproc
from evidence_store import redact
from improvement_blobs import MAX_ASSET_BYTES, check_ancestry
from improvement_cases import _digest, _fields, _frozen, _text, validate_public_contract
from improvement_store import _SOURCE, _hash, _json

_IDENTITY = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}')
# Names Windows reserves in every folder. An asset called like one of them could not be written
# back to disk there.
_DEVICE = re.compile(r'(?:con|prn|aux|nul|com[1-9]|lpt[1-9])', re.I)
_SOURCE_FIELDS = {'source_version', 'data_period', 'timezone', 'cutoff', 'schema'}

_FIXTURE_KEYS = {'snapshot_id', 'hash', 'content', 'source'}
_FIXTURE_LIMIT = 100
_ASSET_LIMIT = 100
_ASSET_KEYS = {'id', 'path', 'hash', 'content'}
_CASE_KEYS = {'id', 'task', 'fixtures'}
_VIEW_KEYS = {'view_id', 'view_hash', 'binding_hash'}
_CONTEXT_KEYS = {'content', 'hash', 'coverage'}
_CONTRACT_KEYS = {'content', 'hash'}
_BASE_MANIFEST_KEYS = frozenset(
    {
        'version',
        'brain_id',
        'bundle_hash',
        'engine_config_hash',
        'contract_hash',
        'grant_hash',
        'baseline_context',
        'public_contract',
        'assets',
        'case',
        'learning_origin',
    }
)
_HASH_KEYS = ('bundle_hash', 'engine_config_hash', 'contract_hash', 'grant_hash')
_SUPPORTED_VERSIONS = frozenset({1, 2, 3, 4, 5})
# Versions 2 to 4 pin one effective view; 3 and 4 also have the worker fetch the skill by tool.
_VIEW_VERSIONS = frozenset({2, 3, 4})
_TOOL_READ_VERSIONS = frozenset({3, 4})
_ORIGINS = ('trial', 'compose', 'qualification')
_COVERAGE = ('complete', 'unknown')
_BRAIN_ID_LIMIT = 1000

_RECEIPT_KEYS = {
    'trial_id',
    'attempt',
    'path',
    'input_path',
    'output_root',
    'input_hash',
    'effective_hash',
}
_JOURNAL_KEYS = {'state', 'input_hash', 'receipt'}
_JOURNAL_STATES = ('preparing', 'prepared', 'cleaned')
_JOURNAL_MAX_BYTES = 16384
_MAX_ATTEMPT = 1_000_000

_LOCK_BUSY_ERRNOS = frozenset({errno.EACCES, errno.EAGAIN, errno.EDEADLK})
_LIFETIME_SPACE = '.lifetimes'
_EXECUTION_SPACE = '.executions'
_SYSTEM_SID = 'S-1-5-18'

_INHERITED_ENV = ('SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATHEXT')


class WorkspaceCleanupError(RuntimeError):
    def __init__(self) -> None:
        super().__init__('trial_workspace_cleanup_failed')


def _bytes_hash(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _is_identity(value) -> bool:
    return isinstance(value, str) and _IDENTITY.fullmatch(value) is not None


def _require_sized_text(value, problem: str) -> None:
    """Raise `problem` unless `value` is text whose UTF-8 bytes fit the asset limit."""
    fits = isinstance(value, str) and len(value.encode('utf-8')) <= MAX_ASSET_BYTES
    if not fits:
        raise ValueError(problem)


def _require_text_hash(text: str, expected, problem: str) -> None:
    if expected != _bytes_hash(text.encode('utf-8')):
        raise ValueError(problem)


class FixtureBroker:
    """A trial's single capability: reading fixtures pinned to one grant, and nothing more."""

    def __init__(self, fixtures: list[dict], grant_hash: str) -> None:
        _digest(grant_hash)
        if not (isinstance(fixtures, list) and len(fixtures) <= _FIXTURE_LIMIT):
            raise ValueError('invalid_trial_fixtures')
        self._grant: str = grant_hash
        self._fixtures: dict = {}
        self.events: list = []
        for entry in _frozen(fixtures):
            self._register(entry)

    def _register(self, entry: dict) -> None:
        _fields(entry, _FIXTURE_KEYS)
        snapshot = entry['snapshot_id']
        if not _is_identity(snapshot) or snapshot in self._fixtures:
            raise ValueError('invalid_trial_fixture_id')
        _digest(entry['hash'])
        _require_sized_text(entry['content'], 'invalid_trial_fixture_size')
        _require_text_hash(entry['content'], entry['hash'], 'trial_fixture_hash_mismatch')
        _fields(entry['source'], _SOURCE_FIELDS)
        for detail in entry['source'].values():
            _text(detail)
        self._fixtures[snapshot] = entry

    @property
    def grant_hash(self) -> str:
        """The grant these fixtures are pinned to."""
        return self._grant

    @property
    def fixtures(self) -> dict:
        """A frozen copy of every fixture, keyed by snapshot id."""
        return _frozen(self._fixtures)

    def _find(self, args) -> dict | None:
        well_formed = (
            isinstance(args, dict)
            and set(args) == {'snapshot_id'}
            and isinstance(args.get('snapshot_id'), str)
        )
        return self._fixtures.get(args['snapshot_id']) if well_formed else None

    def read(self, capability_id: str, args: dict, snapshot_version, grant_hash: str) -> dict:
        found = self._find(args)
        served = bool(
            found
            and capability_id == 'fixture.read'
            and grant_hash == self.grant_hash
            and found['source']['source_version'] == snapshot_version
        )
        # Misses are logged as well, so a trial fishing for data it was never given shows up.
        log_line = {
            'sequence': 1 + len(self.events),
            'status': 'fixture_hit' if served else 'fixture_miss',
            'snapshot_id': found['snapshot_id'] if found else None,
            'capability_id': 'fixture.read',
        }
        self.events.append(dict(log_line))
        body = _frozen(found) if served else {'reason': 'fixture_miss'}
        return {**log_line, **body}


def _strict_identity(value) -> bool:
    return type(value) is str and _IDENTITY.fullmatch(value) is not None


def _check_view(view: dict) -> None:
    _fields(view, _VIEW_KEYS)
    if not _strict_identity(view['view_id']):
        raise ValueError('invalid_trial_view')
    for key in ('view_hash', 'binding_hash'):
        _digest(view[key])


def _check_context(context: dict) -> None:
    _fields(context, _CONTEXT_KEYS)
    body = context['content']
    sized = isinstance(body, str) and len(body.encode('utf-8')) <= MAX_ASSET_BYTES
    if not sized or context['coverage'] not in _COVERAGE:
        raise ValueError('invalid_trial_context')
    _require_text_hash(body, context['hash'], 'trial_context_hash_mismatch')


def _check_contract(contract: dict) -> None:
    _fields(contract, _CONTRACT_KEYS)
    _digest(contract['hash'])
    validate_public_contract(contract['content'])
    if contract['hash'] != _hash(contract['content']):
        raise ValueError('trial_public_contract_hash_mismatch')


def _is_single_skill(assets: list) -> bool:
    """A view manifest holds exactly one asset, and that asset is a skill."""
    only = assets[0] if len(assets) == 1 else None
    return (
        type(only) is dict and type(only.get('path')) is str and only['path'].startswith('skills/')
    )


def _asset_path_ok(rel) -> bool:
    """A vault path the source pattern accepts and whose file name is no Windows device."""
    shaped = isinstance(rel, str) and _SOURCE.fullmatch(rel) is not None
    return shaped and _DEVICE.fullmatch(rel.split('/')[1].removesuffix('.md')) is None


def _check_assets(assets, version: int) -> None:
    if not isinstance(assets, list) or not 0 < len(assets) <= _ASSET_LIMIT:
        raise ValueError('invalid_trial_assets')
    if version in _VIEW_VERSIONS and not _is_single_skill(assets):
        raise ValueError('invalid_trial_view_assets')
    # Folded paths, because Windows and macOS treat names that differ only by case as one file.
    used_paths: set = set()
    used_ids: set = set()
    for item in assets:
        _fields(item, _ASSET_KEYS)
        rel = item['path']
        if not _asset_path_ok(rel):
            raise ValueError('invalid_trial_asset_path')
        folded = rel.casefold()
        clash = folded in used_paths or not _is_identity(item['id'])
        if clash or item['id'] in used_ids:
            raise ValueError('duplicate_trial_asset')
        _require_sized_text(item['content'], 'invalid_trial_asset_size')
        _require_text_hash(item['content'], item['hash'], 'trial_asset_hash_mismatch')
        used_paths.add(folded)
        used_ids.add(item['id'])


def _check_case(case: dict, grant_hash: str) -> None:
    _fields(case, _CASE_KEYS)
    if not _is_identity(case['id']):
        raise ValueError('invalid_trial_case_id')
    _text(case['task'], MAX_ASSET_BYTES)
    # Constructing a broker validates the fixtures; the instance itself is not needed.
    FixtureBroker(case['fixtures'], grant_hash)


def _manifest(value) -> dict:
    """Freeze and fully check a trial input manifest, raising ValueError on any problem."""
    frozen = _frozen(value)
    # A secret left in the input would be copied into the worker's prompt and its logs.
    if frozen != redact(frozen):
        raise ValueError('insufficient_source: trial_input_contains_credentials')
    version = frozen.get('version')
    is_int = type(version) is int
    wanted = set(_BASE_MANIFEST_KEYS)
    if is_int and version in _VIEW_VERSIONS:
        wanted.add('effective_view')
    _fields(frozen, wanted)
    if not (is_int and version in _SUPPORTED_VERSIONS):
        raise ValueError('unsupported_trial_input')
    if version in _VIEW_VERSIONS:
        _check_view(frozen['effective_view'])
    _text(frozen['brain_id'], _BRAIN_ID_LIMIT)
    for key in _HASH_KEYS:
        _digest(frozen[key])
    if frozen['learning_origin'] not in _ORIGINS:
        raise ValueError('invalid_trial_origin')
    _check_context(frozen['baseline_context'])
    _check_contract(frozen['public_contract'])
    _check_assets(frozen['assets'], version)
    _check_case(frozen['case'], frozen['grant_hash'])
    return frozen


def _current_user_sid() -> str:
    whoami = subprocess.run(
        ['whoami', '/user', '/fo', 'csv', '/nh'],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
        creationflags=winproc.no_window(),
    )
    rows = list(csv.reader(whoami.stdout.splitlines()))
    return rows[0][1]


def _restrict_windows_acl(folder: Path) -> None:
    # Windows ignores mode bits, so access is cut with an ACL instead: inherited entries are
    # removed and only the signed-in user and SYSTEM keep full control.
    sid = _current_user_sid()
    if re.fullmatch(r'S-1-[0-9-]+', sid) is None:
        raise OSError('workspace_permissions_unavailable')
    grants = [f'*{sid}:(OI)(CI)F', f'*{_SYSTEM_SID}:(OI)(CI)F']
    icacls = subprocess.run(
        ['icacls', str(folder), '/inheritance:r', '/grant:r', *grants, '/Q'],
        capture_output=True,
        timeout=10,
        creationflags=winproc.no_window(),
    )
    if icacls.returncode != 0:
        raise OSError('workspace_permissions_unavailable')


def _private_directory(folder: Path) -> None:
    """Create `folder` (and parents) so that only the current user can open it."""
    check_ancestry(folder)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_ancestry(folder)
    lock_down = _restrict_windows_acl if os.name == 'nt' else _owner_only_mode
    lock_down(folder)


def _owner_only_mode(folder: Path) -> None:
    folder.chmod(0o700)


def _tool_read_instructions(manifest: dict) -> str:
    """Newer manifests do not paste the skill in; the worker fetches it with a tool call."""
    skill = manifest['assets'][0]
    pinned = manifest['effective_view']
    call_args = {
        'view_id': pinned['view_id'],
        'view_hash': pinned['view_hash'],
        'asset_id': skill['id'],
        'content_hash': skill['hash'],
    }
    return '\n'.join(
        [
            'Read the selected skill using mcp__skill__skill_asset_read with these exact arguments:',
            _json(call_args),
            'Use the returned pinned instructions for this task.',
        ]
    )


def trial_system_prompt(input_manifest) -> str:
    checked = _manifest(input_manifest)
    uses_tool = checked['version'] in _TOOL_READ_VERSIONS
    asset_text = _tool_read_instructions(checked) if uses_tool else _json(checked['assets'])
    acceptance = _json(checked['public_contract']['content'])
    text = (
        f'{checked["baseline_context"]["content"]}\n\n'
        f'<effective_assets>\n{asset_text}\n</effective_assets>\n\n'
        f'<public_acceptance>\n{acceptance}\n</public_acceptance>'
    )
    if len(text.encode('utf-8')) > MAX_ASSET_BYTES:
        raise ValueError('insufficient_source: trial_system_prompt_too_large')
    return text


def _effective_hash(manifest: dict) -> str:
    fingerprint = {
        'context': manifest['baseline_context']['hash'],
        'bundle': manifest['bundle_hash'],
        'assets': [
            {'id': entry['id'], 'path': entry['path'], 'hash': entry['hash']}
            for entry in manifest['assets']
        ],
    }
    if manifest['version'] in _VIEW_VERSIONS:
        fingerprint['effective_view'] = manifest['effective_view']
    return _hash(fingerprint)


def _atomic(target: Path, content: bytes) -> None:
    """Write via a temp file next to `target` and rename it, so no reader sees half a file."""
    check_ancestry(target)
    fd, staging = tempfile.mkstemp(prefix='.trial-', dir=target.parent)
    with contextlib.ExitStack() as leftovers:
        # Once the rename succeeds there is nothing left to remove; on failure the temp goes.
        leftovers.callback(_remove_if_present, staging)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staging, target)


def _remove_if_present(name: str) -> None:
    if os.path.exists(name):
        os.unlink(name)


def _lock_path(root: Path, space: str, key: str, *, check_space: bool) -> Path:
    """Path of the lock file for `key` in `root/space`, creating the folders it needs."""
    _private_directory(root)
    space_dir = root / space
    if check_space:
        check_ancestry(space_dir)
    space_dir.mkdir(exist_ok=True)
    lock_file = space_dir / f'{_bytes_hash(key.encode())}.lock'
    check_ancestry(lock_file)
    return lock_file


def _open_lock_file(lock_file: Path):
    """Unbuffered handle on the lock file, which is created on first use."""
    return open(lock_file, 'a+b', buffering=0)


def _prime(handle) -> None:
    # Windows locks a byte range, so an empty file is given one byte to lock.
    if handle.seek(0, os.SEEK_END) == 0:
        handle.write(b'\0')
    handle.seek(0)


def _byte_lock(handle, mode: str) -> None:
    """Lock, try-lock or unlock the first byte of `handle`.

    `mode` is 'wait' (block until free), 'try' (raise at once if held) or 'release'."""
    if os.name == 'nt':
        import msvcrt

        modes = {'wait': msvcrt.LK_LOCK, 'try': msvcrt.LK_NBLCK, 'release': msvcrt.LK_UNLCK}
        msvcrt.locking(handle.fileno(), modes[mode], 1)
        return
    import fcntl

    modes = {'wait': fcntl.LOCK_EX, 'try': fcntl.LOCK_EX | fcntl.LOCK_NB, 'release': fcntl.LOCK_UN}
    fcntl.flock(handle, modes[mode])


def _try_workspace_lifetime_lock(root: Path, namespace: str, key: str):
    """Take a non-blocking OS lock for `key` under `root/namespace`.

    Several owners use this, each passing the namespace that is really theirs. Returns the open
    handle while the lock is held, or None when someone else holds it."""
    lock_file = _lock_path(root, namespace, key, check_space=True)
    handle = _open_lock_file(lock_file)
    with contextlib.ExitStack() as unless_kept:
        # Every way out of this block closes the handle, except the one that keeps the lock.
        unless_kept.callback(handle.close)
        try:
            _prime(handle)
            _byte_lock(handle, 'try')
            from improvement_native_lifetime import fence_busy

            if fence_busy(lock_file):
                return None
        except OSError as failure:
            if failure.errno in _LOCK_BUSY_ERRNOS:
                return None
            raise
        unless_kept.pop_all()
    return handle


@contextlib.contextmanager
def _workspace_mutation_lock(root: Path, key: str):
    """Blocking lock that lets one change to a workspace happen at a time."""
    lock_file = _lock_path(root, '.locks', key, check_space=False)
    with _open_lock_file(lock_file) as handle, contextlib.ExitStack() as unlock:
        _prime(handle)
        _byte_lock(handle, 'wait')
        # Callbacks run last-in first-out: rewind to byte 0, then drop the lock on it.
        unlock.callback(_byte_lock, handle, 'release')
        unlock.callback(handle.seek, 0)
        yield


def _attempt_key(trial_id: str, attempt_no: int) -> str:
    return f'{trial_id}:{attempt_no}'


def _valid_attempt(attempt_no) -> bool:
    return type(attempt_no) is int and 1 <= attempt_no <= _MAX_ATTEMPT


def _layout(workdir: Path) -> dict:
    """The three receipt paths that follow from an attempt's folder."""
    return {
        'path': str(workdir),
        'input_path': str(workdir / 'input.json'),
        'output_root': str(workdir / 'outputs'),
    }


def _read_journal_bytes(journal: Path) -> bytes:
    check_ancestry(journal)
    with journal.open('rb') as source:
        raw = source.read(_JOURNAL_MAX_BYTES + 1)
    if len(raw) > _JOURNAL_MAX_BYTES:
        raise ValueError('trial_cleanup_journal_invalid')
    return raw


def _load_json(source: Path):
    return json.loads(source.read_text(encoding='utf-8'))


def _save_json(target: Path, value) -> None:
    _atomic(target, _json(value).encode())


class TrialWorkspace:
    """One folder per trial attempt, plus a journal that outlives the folder."""

    def __init__(self, root: Path) -> None:
        self.root: Path = Path(root).absolute()

    def _paths(self, trial_id: str, attempt_no: int) -> tuple[Path, Path]:
        if not (_is_identity(trial_id) and _valid_attempt(attempt_no)):
            raise ValueError('invalid_trial_attempt')
        workdir = self.root / trial_id / f'attempt-{attempt_no}'
        journal_name = _bytes_hash(_attempt_key(trial_id, attempt_no).encode()) + '.json'
        journal = self.root / '.journal' / journal_name
        for candidate in (workdir, journal):
            check_ancestry(candidate)
        escapes = not workdir.resolve().is_relative_to(self.root.resolve())
        if escapes or workdir == self.root:
            raise ValueError('invalid_trial_workspace')
        return workdir, journal

    def _try_lifetime_lock(self, space: str, key: str):
        """Kernel locks go away when the host process dies; the journal on disk would not."""
        return _try_workspace_lifetime_lock(self.root, space, key)

    def _hold_attempt(self, trial_id: str, attempt_no: int):
        return self._try_lifetime_lock(_LIFETIME_SPACE, _attempt_key(trial_id, attempt_no))

    @staticmethod
    def release_execution(handles) -> None:
        # Closing a handle frees its kernel lock on every platform. The worker is started
        # without inheriting handles, so the host that took them is the only one holding them.
        for held in reversed(handles):
            held.close()

    def acquire_execution(self, brain_id: str, trial_id: str, attempt_no: int):
        self._paths(trial_id, attempt_no)
        brain_lock = self.acquire_brain_execution(brain_id)
        if brain_lock is None:
            return None
        with contextlib.ExitStack() as unless_both:
            unless_both.callback(brain_lock.close)
            attempt_lock = self._hold_attempt(trial_id, attempt_no)
            if attempt_lock is None:
                return None
            unless_both.pop_all()
        return brain_lock, attempt_lock

    def acquire_brain_execution(self, brain_id: str):
        """Stop a second runner on the same brain, keyed by the brain id alone."""
        _text(brain_id, _BRAIN_ID_LIMIT)
        return self._try_lifetime_lock(_EXECUTION_SPACE, brain_id)

    def _cleanup_record(
        self, trial_id: str, attempt_no: int, workdir: Path, journal: Path, expected_receipt
    ) -> dict | None:
        if not journal.exists():
            return None
        entry = json.loads(_read_journal_bytes(journal))
        _fields(entry, _JOURNAL_KEYS)
        stored = entry['receipt']
        _fields(stored, _RECEIPT_KEYS)
        _digest(stored['input_hash'])
        _digest(stored['effective_hash'])
        consistent = all(
            [
                entry['state'] in _JOURNAL_STATES,
                entry['input_hash'] == stored['input_hash'],
                type(stored['attempt']) is int and stored['attempt'] == attempt_no,
                stored['trial_id'] == trial_id,
                all(stored[name] == value for name, value in _layout(workdir).items()),
                expected_receipt is None or stored == expected_receipt,
            ]
        )
        if not consistent:
            raise ValueError('trial_cleanup_journal_invalid')
        return entry

    def cleanup_proven(self, trial_id: str, attempt_no: int, expected_receipt) -> bool:
        """Delete one recorded attempt and confirm it is gone. The caller holds the brain lock.

        False means a live attempt still owns the lifetime lock. A journal marked cleaned stays
        on disk on purpose (it blocks replays of that attempt) and is checked against the exact
        receipt, never removed. Success here grants nothing in the database: releasing
        experiment capacity is decided elsewhere.
        """
        workdir, journal = self._paths(trial_id, attempt_no)
        held = self._hold_attempt(trial_id, attempt_no)
        if held is None:
            return False
        with contextlib.closing(held), self._lock(trial_id, attempt_no):
            self._cleanup_record(trial_id, attempt_no, workdir, journal, expected_receipt)
            self._cleanup_in_lock(workdir, journal)
            after = self._cleanup_record(trial_id, attempt_no, workdir, journal, expected_receipt)
            unfinished = after is not None and after['state'] != 'cleaned'
            if unfinished or workdir.exists():
                raise ValueError('trial_cleanup_incomplete')
        return True

    def try_cleanup(self, trial_id: str, attempt_no: int) -> bool:
        """Cleanup for recovery, which leaves alone any workspace a live runner still holds."""
        workdir, journal = self._paths(trial_id, attempt_no)
        if not (workdir.exists() or journal.exists()):
            return False
        held = self._hold_attempt(trial_id, attempt_no)
        if held is None:
            return False
        with contextlib.closing(held):
            try:
                self.cleanup(trial_id, attempt_no)
            except Exception:
                raise WorkspaceCleanupError() from None
        return True

    def _lock(self, trial_id: str, attempt_no: int):
        """Context manager that serialises every change to this one attempt."""
        return _workspace_mutation_lock(self.root, _attempt_key(trial_id, attempt_no))

    def _resume_prepared(self, journal: Path, input_hash: str) -> dict:
        earlier = _load_json(journal)
        if earlier['input_hash'] != input_hash or earlier['state'] != 'prepared':
            raise ValueError('trial_workspace_conflict')
        self.validate(earlier['receipt'])
        return earlier['receipt']

    def prepare(self, trial_id: str, attempt_no: int, input_manifest) -> dict:
        checked = _manifest(input_manifest)
        body = _json(checked).encode('utf-8')
        workdir, journal = self._paths(trial_id, attempt_no)
        with self._lock(trial_id, attempt_no):
            if journal.exists():
                return self._resume_prepared(journal, _bytes_hash(body))
            if workdir.exists():
                raise ValueError('trial_workspace_orphaned')
            _private_directory(workdir)
            (workdir / 'outputs').mkdir(mode=0o700)
            input_file = workdir / 'input.json'
            receipt = {
                'trial_id': trial_id,
                'attempt': attempt_no,
                **_layout(workdir),
                'input_hash': _bytes_hash(body),
                'effective_hash': _effective_hash(checked),
            }
            journal.parent.mkdir(exist_ok=True)
            # "preparing" lands before the input does, so a crash between the two is spotted on
            # the next run instead of passing for an empty slot.
            entry = {'state': 'preparing', 'input_hash': receipt['input_hash'], 'receipt': receipt}
            _save_json(journal, entry)
            _atomic(input_file, body)
            input_file.chmod(0o400)
            entry['state'] = 'prepared'
            _save_json(journal, entry)
        return receipt

    def validate(self, receipt: dict) -> dict:
        _fields(receipt, _RECEIPT_KEYS)
        workdir, journal = self._paths(receipt['trial_id'], receipt['attempt'])
        if any(receipt[name] != value for name, value in _layout(workdir).items()):
            raise ValueError('trial_workspace_mismatch')
        input_file = Path(receipt['input_path'])
        check_ancestry(input_file)
        raw = input_file.read_bytes()
        if receipt['input_hash'] != _bytes_hash(raw):
            raise ValueError('trial_input_changed')
        entry = _load_json(journal)
        if entry['state'] != 'prepared' or entry['receipt'] != receipt:
            raise ValueError('trial_journal_mismatch')
        checked = _manifest(json.loads(raw))
        if _effective_hash(checked) != receipt['effective_hash']:
            raise ValueError('trial_effective_hash_mismatch')
        return checked

    def cleanup(self, trial_id: str, attempt_no: int) -> None:
        workdir, journal = self._paths(trial_id, attempt_no)
        if workdir.exists() or journal.exists():
            with self._lock(trial_id, attempt_no):
                self._cleanup_record(trial_id, attempt_no, workdir, journal, None)
                self._cleanup_in_lock(workdir, journal)

    def _cleanup_in_lock(self, workdir: Path, journal: Path) -> None:
        # Resolve right before the recursive delete, on every platform, so a link swapped in
        # meanwhile cannot steer rmtree out of the workspace root.
        check_ancestry(workdir)
        target = workdir.resolve()
        real_root = self.root.resolve()
        if target == real_root or not target.is_relative_to(real_root):
            raise ValueError('invalid_trial_cleanup_target')

        def make_writable(action, failed_path, _exc_info):
            child = Path(failed_path)
            check_ancestry(child)
            if not child.resolve().is_relative_to(target):
                raise ValueError('invalid_trial_cleanup_child')
            child.chmod(stat.S_IREAD | stat.S_IWRITE)
            action(failed_path)

        if workdir.exists():
            shutil.rmtree(workdir, onexc=make_writable)
        if journal.exists():
            entry = _load_json(journal)
            entry['state'] = 'cleaned'
            _save_json(journal, entry)


def _windows_folders() -> list[str]:
    windows = Path(os.environ.get('SYSTEMROOT', r'C:\Windows'))
    return [str(windows), str(windows / 'System32')]


def _worker_search_path() -> str:
    extra = _windows_folders() if os.name == 'nt' else ['/usr/local/bin']
    folders = [str(Path(sys.executable).parent), *os.defpath.split(os.pathsep), *extra]
    return os.pathsep.join(dict.fromkeys(folders))


def worker_environment(workspace_root: Path, *, auth_home: Path | None = None) -> dict[str, str]:
    """Environment for a trial worker process.

    The real home folder stays visible so the native CLI still finds its own sign-in. Nothing of
    the server's is handed over (credentials, state, brains): every data path points at an
    empty folder inside the workspace."""
    base = Path(workspace_root).absolute()
    home = Path.home() if auth_home is None else Path(auth_home)
    env = {key: os.environ[key] for key in _INHERITED_ENV if key in os.environ}
    scratch = str(base / 'tmp')
    env.update(
        PATH=_worker_search_path(),
        HOME=str(home),
        USERPROFILE=str(home),
        TEMP=scratch,
        TMP=scratch,
        NAOTA_STATE_DIR=str(base / 'host-state'),
        BRAINS_DIR=str(base / 'empty-brains'),
        OBSIDIAN_VAULT_PATH=str(base / 'empty-vault'),
        BRAIN_PATH=str(base / 'empty-brain'),
        SOURCES_PATH=str(base / 'empty-sources'),
        ENABLE_TOOL_SEARCH='false',
        DISABLE_TELEMETRY='1',
        DISABLE_ERROR_REPORTING='1',
        DISABLE_NON_ESSENTIAL_MODEL_CALLS='1',
        CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1',
        PYTHONIOENCODING='utf-8',
    )
    if os.name == 'nt':
        app_data = home / 'AppData'
        env.update(APPDATA=str(app_data / 'Roaming'), LOCALAPPDATA=str(app_data / 'Local'))
    return env
