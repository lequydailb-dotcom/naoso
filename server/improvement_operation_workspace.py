"""The workspace and journal of one real operation id; holding its brain lock is what holds the solver lock.

Each attempt of an operation gets a private folder `<root>/<operation id>/attempt-<n>` with a read-only `input.json`
and an `outputs` folder, plus a journal under `<root>/.journal` that proves what was prepared there. Nothing is
removed unless the journal (or the caller's receipt) proves it belongs to that operation.
"""

from __future__ import annotations

import json
import shutil
import stat
import threading
from pathlib import Path

from improvement_blobs import MAX_ASSET_BYTES, check_ancestry
from improvement_experiment_protocol import _id
from improvement_operation_protocol import operation_materialization
from improvement_sandbox import (
    TrialWorkspace,
    _atomic,
    _bytes_hash,
    _private_directory,
    _try_workspace_lifetime_lock,
    _workspace_mutation_lock,
)
from improvement_store import _hash, _json

# The keys of a receipt, exactly.
_RECEIPT = {
    'operation_id',
    'attempt',
    'role',
    'purpose',
    'path',
    'input_path',
    'output_root',
    'input_hash',
    'request_hash',
}
_JOURNAL_KEYS = {'state', 'input_hash', 'receipt'}
_JOURNAL_STATES = ('preparing', 'prepared', 'cleaned')
# The (role, purpose) pairs an operation may run as.
_ROLES = (
    ('improver', 'improve_propose'),
    ('semantic_reviewer', 'improve_evaluate'),
    ('composer', 'improve_compose'),
)
_ATTEMPTS = (1, 2)
_MAX_JOURNAL_BYTES = 16384
_INPUT = 'input.json'
_OUTPUTS = 'outputs'
_LIFETIMES = '.lifetimes'


class OperationWorkspaceCleanupError(RuntimeError):
    def __init__(self):
        super().__init__('operation_workspace_cleanup_failed')


def _slot(identifier, attempt):
    """The lock name of one attempt."""
    return f'{identifier}:{attempt}'


def _is_receipt(value):
    return type(value) is dict and set(value) == _RECEIPT


def _inside(child, root):
    return child.resolve().is_relative_to(root.resolve())


class OperationWorkspace:
    def __init__(self, root, *, brain_barrier):
        if type(brain_barrier) is not TrialWorkspace:
            raise TypeError('concrete_solver_brain_barrier_required')
        self.root = Path(root).absolute()
        # The operations live beside the trials of the same brain, under the same barrier.
        if self.root != brain_barrier.root.parent / 'operations':
            raise ValueError('operation_workspace_root_mismatch')
        check_ancestry(self.root)
        self.brain_barrier = brain_barrier
        # id(handles) -> (handles, identifier, attempt) for each execution this object granted.
        self._granted = {}
        self._granted_lock = threading.RLock()

    def _paths(self, identifier, attempt):
        """(attempt folder, journal file) of one attempt, after checking both are safe to use."""
        _id(identifier)
        if type(attempt) is not int or attempt not in _ATTEMPTS:
            raise ValueError('invalid_operation_attempt')
        folder = self.root / identifier / f'attempt-{attempt}'
        journal_name = _bytes_hash(_slot(identifier, attempt).encode()) + '.json'
        journal = self.root / '.journal' / journal_name
        check_ancestry(folder)
        check_ancestry(journal)
        if folder == self.root or not _inside(folder, self.root):
            raise ValueError('invalid_operation_workspace')
        return folder, journal

    def _lifetime_lock(self, identifier, attempt):
        return _try_workspace_lifetime_lock(self.root, _LIFETIMES, _slot(identifier, attempt))

    def acquire_execution(self, brain, identifier, attempt):
        """Both locks of one execution (the brain's, then the attempt's lifetime), or None when either is taken."""
        self._paths(identifier, attempt)
        brain_handle = self.brain_barrier.acquire_brain_execution(brain)
        if brain_handle is None:
            return None
        try:
            lifetime = self._lifetime_lock(identifier, attempt)
            if lifetime is None:
                brain_handle.close()
                return None
            handles = brain_handle, lifetime
            with self._granted_lock:
                self._granted[id(handles)] = (handles, identifier, attempt)
            return handles
        except BaseException:
            brain_handle.close()
            raise

    def _grant_of(self, handles):
        grant = self._granted.get(id(handles))
        if grant is None or grant[0] is not handles:
            return None
        return grant

    def release_execution(self, handles):
        with self._granted_lock:
            if self._grant_of(handles) is None:
                raise ValueError('operation_lifetime_unowned')
            TrialWorkspace.release_execution(handles)
            del self._granted[id(handles)]

    def cleanup_owned(self, identifier, attempt, expected, handles):
        """Called by the runner only once worker and checker are closed, while both locks are still held."""
        with self._granted_lock:
            grant = self._grant_of(handles)
            still_held = grant is not None and not any(handle.closed for handle in handles)
            if not still_held or grant[1:] != (identifier, attempt):
                raise ValueError('operation_lifetime_unowned')
            if expected is None:
                folder, journal = self._paths(identifier, attempt)
                record = self._read_journal(identifier, attempt, folder, journal)
                expected = None if record is None else record['receipt']
            return self._remove(identifier, attempt, expected)

    def _mutation_lock(self, identifier, attempt):
        return _workspace_mutation_lock(self.root, _slot(identifier, attempt))

    @staticmethod
    def _receipt_matches(record, identifier, attempt, folder, expected):
        """Whether a journal record describes exactly this attempt (and `expected`, when given)."""
        receipt = record['receipt']
        if not _is_receipt(receipt) or record['state'] not in _JOURNAL_STATES:
            return False
        if receipt['operation_id'] != identifier or type(receipt['attempt']) is not int:
            return False
        where = (receipt['path'], receipt['input_path'], receipt['output_root'])
        if receipt['attempt'] != attempt or where != (
            str(folder),
            str(folder / _INPUT),
            str(folder / _OUTPUTS),
        ):
            return False
        if receipt['input_hash'] != record['input_hash']:
            return False
        if (receipt['role'], receipt['purpose']) not in _ROLES:
            return False
        if expected is None:
            return True
        return _is_receipt(expected) and _json(receipt) == _json(expected)

    def _read_journal(self, identifier, attempt, folder, journal, expected=None):
        """The journal record of one attempt, None when there is none; anything malformed raises."""
        if not journal.exists():
            return None
        check_ancestry(journal)
        with journal.open('rb') as source:
            raw = source.read(_MAX_JOURNAL_BYTES + 1)
        if len(raw) > _MAX_JOURNAL_BYTES:
            raise ValueError('invalid_operation_journal')
        record = json.loads(raw)
        if type(record) is not dict or set(record) != _JOURNAL_KEYS:
            raise ValueError('invalid_operation_journal')
        if not self._receipt_matches(record, identifier, attempt, folder, expected):
            raise ValueError('invalid_operation_journal')
        from improvement_experiment_protocol import _digest

        receipt = record['receipt']
        _digest(receipt['input_hash'])
        _digest(receipt['request_hash'])
        return record

    def prepare(self, identifier, attempt, value):
        """Lay out one attempt's folder and input, journaled, and give its receipt. Preparing twice is a no-op."""
        manifest = operation_materialization(value)
        if manifest['operation_id'] != identifier:
            raise ValueError('operation_identity_changed')
        payload = _json(manifest).encode('utf-8')
        payload_hash = _bytes_hash(payload)
        folder, journal = self._paths(identifier, attempt)
        with self._mutation_lock(identifier, attempt):
            earlier = self._read_journal(identifier, attempt, folder, journal)
            if earlier is not None:
                if earlier['state'] != 'prepared' or earlier['input_hash'] != payload_hash:
                    raise ValueError('operation_workspace_conflict')
                self.validate(earlier['receipt'])
                return earlier['receipt']
            # A folder with no journal was left by something this workspace cannot vouch for.
            if folder.exists():
                raise ValueError('operation_workspace_orphaned')
            _private_directory(folder)
            (folder / _OUTPUTS).mkdir(mode=0o700)
            request = manifest['request']
            receipt = {
                'operation_id': identifier,
                'attempt': attempt,
                'role': request['role'],
                'purpose': request['purpose'],
                'path': str(folder),
                'input_path': str(folder / _INPUT),
                'output_root': str(folder / _OUTPUTS),
                'input_hash': payload_hash,
                'request_hash': _hash(request),
            }
            journal.parent.mkdir(exist_ok=True)
            # The journal says "preparing" before the input exists and "prepared" only once it is written.
            record = {'state': 'preparing', 'input_hash': payload_hash, 'receipt': receipt}
            _atomic(journal, _json(record).encode())
            _atomic(folder / _INPUT, payload)
            (folder / _INPUT).chmod(0o400)
            record['state'] = 'prepared'
            _atomic(journal, _json(record).encode())
            return receipt

    def validate(self, receipt):
        """The manifest of a prepared attempt, after checking its input and receipt are unchanged."""
        if not _is_receipt(receipt):
            raise ValueError('invalid_operation_receipt')
        identifier, attempt = receipt['operation_id'], receipt['attempt']
        folder, journal = self._paths(identifier, attempt)
        record = self._read_journal(identifier, attempt, folder, journal, receipt)
        if record is None or record['state'] != 'prepared':
            raise ValueError('operation_workspace_unprepared')
        input_file = folder / _INPUT
        check_ancestry(input_file)
        limit = 2 * MAX_ASSET_BYTES
        with input_file.open('rb') as source:
            raw = source.read(limit + 1)
        if len(raw) > limit or _bytes_hash(raw) != receipt['input_hash']:
            raise ValueError('operation_input_changed')
        manifest = operation_materialization(json.loads(raw))
        request = manifest['request']
        same = (
            manifest['operation_id'] == identifier
            and _hash(request) == receipt['request_hash']
            and request['role'] == receipt['role']
            and request['purpose'] == receipt['purpose']
        )
        if not same:
            raise ValueError('operation_receipt_changed')
        return manifest

    def cleanup_proven(self, identifier, attempt, expected):
        """Remove an attempt nobody is running (its lifetime lock is free); False when it is still in use."""
        self._paths(identifier, attempt)
        lifetime = self._lifetime_lock(identifier, attempt)
        if lifetime is None:
            return False
        try:
            return self._remove(identifier, attempt, expected)
        finally:
            lifetime.close()

    def _remove(self, identifier, attempt, expected):
        folder, journal = self._paths(identifier, attempt)
        with self._mutation_lock(identifier, attempt):
            record = self._read_journal(identifier, attempt, folder, journal, expected)
            check_ancestry(folder)
            # Removal needs proof on both sides: a journal and a receipt that agree.
            proven = (record is None) == (expected is None)
            if not proven or (record is None and folder.exists()):
                raise ValueError('operation_cleanup_unproven')
            target = folder.resolve()
            if target == self.root.resolve() or not _inside(target, self.root):
                raise ValueError('invalid_operation_cleanup_target')

            def make_writable(function, name, error):
                # input.json is read-only; every child is checked to stay inside the target first.
                child = Path(name)
                check_ancestry(child)
                if not child.resolve().is_relative_to(target):
                    raise ValueError('invalid_operation_cleanup_child')
                child.chmod(stat.S_IREAD | stat.S_IWRITE)
                function(name)

            if folder.exists():
                shutil.rmtree(folder, onexc=make_writable)
            if record is not None:
                record['state'] = 'cleaned'
                _atomic(journal, _json(record).encode())
            after = self._read_journal(identifier, attempt, folder, journal, expected)
            if folder.exists() or (after is not None and after['state'] != 'cleaned'):
                raise ValueError('operation_cleanup_incomplete')
            return True
