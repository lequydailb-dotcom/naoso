"""Throwaway Library snapshots built from recipe projections; authority is the caller's job.

Nothing in the product uses this yet. Its private owner runs every call one at a time and hands in
only closed, inert projections: never a source path, never a SurfaceSpec.
"""

import contextlib
import copy
import hashlib
import json
import os
import shutil
import stat
import tempfile
import threading
from pathlib import Path

import evidence_store
import improvement_blobs as blobs
import improvement_harness2_context as harness_context
import improvement_harness2_tree as harness_tree
import improvement_sandbox as sandbox
from improvement_harness2_library import Library
from improvement_sandbox import _private_directory

_HEX_DIGITS = frozenset('0123456789abcdef')
# Largest UTF-8 size allowed for each free-text field of a projection.
_TEXT_LIMITS = {
    'cue': 1000,
    'procedure': 16384,
    'evidence_summary': 8192,
    'confidence_basis': 4096,
}
_PROJECTION_KEYS = {'recipe_id', 'manifest_hash', 'verdict', *_TEXT_LIMITS}
_ALLOWED_VERDICTS = frozenset({'helped', 'hurt', 'no_observed_effect', 'confounded', 'untested'})
_MAX_ENTRIES = 3
_MAX_PROJECTION_BYTES = 98304
_MAX_FILE_BYTES = 131072
_MAX_TOTAL_BYTES = 393216
_MAX_NODES = 32
_SURFACE = harness_tree.SurfaceSpec(
    name='derived_recipe_snapshot',
    always_on=(),
    always_on_max=0,
    always_on_cap_reason='No always-on surface',
    skill_dir='procedures',
    skill_name_rule='opaque generated digest',
    trigger_hint='',
    autotrigger_file='',
    trigger_line='',
    subagent_requires_mode=False,
    plugin_dir=None,
    hooks_file=None,
)


def _require(holds, code: str, error=ValueError) -> None:
    """Raise `error(code)` unless `holds`; each refusal carries one fixed code."""
    if not holds:
        raise error(code)


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def _digest(value) -> str:
    return hashlib.sha256(_canonical(value).encode('utf-8')).hexdigest()


def _is_digest(value) -> bool:
    """A lowercase hex SHA-256 string."""
    return type(value) is str and len(value) == 64 and set(value) <= _HEX_DIGITS


def _check_text(value, limit, *, nonempty=False):
    """A plain string with no NUL, at most `limit` UTF-8 bytes; optionally not blank."""
    well_formed = type(value) is str and '\0' not in value
    if well_formed and nonempty:
        well_formed = bool(value.strip())
    _require(well_formed, 'invalid_snapshot_text')
    _require(len(value.encode('utf-8')) <= limit, 'oversized_snapshot_text')


def _name(projection):
    # A 128-bit opaque name keeps the deeply nested upstream layout under MAX_PATH on Windows.
    # The content itself is still bound by the full projection and identity hashes.
    return _digest([projection['recipe_id'], projection['manifest_hash']])[:32]


def _procedure_path(name: str) -> str:
    return f'procedures/recipe-{name}/SKILL.md'


def _check_projection(projection, used_ids):
    shaped = type(projection) is dict and set(projection) == _PROJECTION_KEYS
    _require(shaped, 'invalid_snapshot_projection')
    recipe = projection['recipe_id']
    fresh_id = type(recipe) is str and bool(sandbox._IDENTITY.fullmatch(recipe))
    _require(fresh_id and recipe not in used_ids, 'invalid_snapshot_recipe_id')
    _require(_is_digest(projection['manifest_hash']), 'invalid_snapshot_manifest_hash')
    verdict = projection['verdict']
    known = type(verdict) is str and verdict in _ALLOWED_VERDICTS
    _require(known, 'invalid_snapshot_verdict')
    for key, limit in _TEXT_LIMITS.items():
        _check_text(projection[key], limit)
    clean = evidence_store.redact(projection) == projection
    _require(clean, 'snapshot_contains_credentials')
    joined = '\n'.join(projection.values())
    harness_context.assert_tree_has_no_grader_verdicts({'projection.md': joined})


def _projections(supplied):
    """Validated copies of up to three recipe projections, with distinct ids and names."""
    listed = type(supplied) is list and len(supplied) <= _MAX_ENTRIES
    _require(listed, 'invalid_snapshot_entries')
    checked = []
    used_ids = set()
    for projection in supplied:
        _check_projection(projection, used_ids)
        used_ids.add(projection['recipe_id'])
        checked.append(dict(projection))
    size = len(_canonical(checked).encode('utf-8'))
    _require(size <= _MAX_PROJECTION_BYTES, 'oversized_snapshot_projection')
    distinct = len({_name(projection) for projection in checked}) == len(checked)
    _require(distinct, 'snapshot_name_collision')
    return checked


def _plain_lines(text):
    # EXPERIENCE.md and the index are generated, normalised text (the procedure tree is exact).
    # Folding to LF avoids a doubled CRLF when upstream write_text translates newlines on Windows.
    return text.replace('\r\n', '\n').replace('\r', '\n')


def _experience(projection) -> dict:
    """The labelled EXPERIENCE fields; labels keep an empty field visible."""
    return {
        'cue': 'Cue: ' + _plain_lines(projection['cue']),
        'lesson': 'Procedure:\n' + _plain_lines(projection['procedure']),
        'evidence': 'Evidence: ' + _plain_lines(projection['evidence_summary']),
        'confidence': 'Confidence basis: ' + _plain_lines(projection['confidence_basis']),
    }


def _node_id(path):
    meta = path.lstat()
    return (meta.st_dev, meta.st_ino)


class RecipeSnapshot:
    """A private, locked temp allocation that can be read until it is closed or poisoned.

    Any unexpected file state, or a failure inside the vendor Library, stops publication. A close
    that fails stays failed and may be retried; it never claims the cleanup worked.
    """

    def __init__(self, *, brain_id: str, scope_hash: str, engine_config_hash: str, language: str):
        _check_text(brain_id, 1000, nonempty=True)
        hashes_ok = _is_digest(scope_hash) and _is_digest(engine_config_hash)
        _require(hashes_ok and language in ('vi', 'en'), 'invalid_snapshot_identity')
        self._mutex = threading.RLock()
        self._finished = False
        self._tainted = False
        self._entries: list[dict] = []
        self._owner_digest = _digest([brain_id, scope_hash, engine_config_hash, language])
        self._namespace = self._owner_digest[:32]
        temp_parent = Path(tempfile.gettempdir()).absolute()
        blobs.check_ancestry(temp_parent)
        self._parent = temp_parent.resolve(strict=True)
        self._parent_id = _node_id(self._parent)
        made = tempfile.mkdtemp(prefix='rs-', dir=self._parent)
        self._root = Path(made).absolute()
        self._root_id = _node_id(self._root)
        self._allowed = self._paths(projections=[])
        self._expected = {}
        self._library = Library(self._root, self._namespace, _SURFACE)
        ready = False
        try:
            _private_directory(self._root)
            self._call_library(self._library.rebuild_index, _mutation=True)
            ready = True
        finally:
            if not ready:
                # Nothing half built is left behind: the allocation is removed before the error
                # reaches the caller.
                self._spoil()
                self.close()

    def _paths(self, projections):
        """Every relative path the generated layout may hold for these entries."""
        top = self._namespace
        allowed = {top, top + '/INDEX.md', top + '/harnesses'}
        for projection in projections:
            name = _name(projection)
            entry_dir = f'{top}/harnesses/{name}'
            procedures = entry_dir + '/harness/procedures'
            recipe_dir = f'{procedures}/recipe-{name}'
            allowed |= {
                entry_dir,
                entry_dir + '/EXPERIENCE.md',
                entry_dir + '/harness',
                procedures,
                recipe_dir,
                recipe_dir + '/SKILL.md',
            }
        return allowed

    def _confirm_allocation(self):
        # Reparse points in the ancestry are refused before anything resolves, then the exact root
        # and parent identities are compared before the vendor is allowed to walk or delete.
        blobs.check_ancestry(self._root)
        same = (
            self._root.parent == self._parent
            and self._root.resolve(strict=True) == self._root
            and _node_id(self._parent) == self._parent_id
            and _node_id(self._root) == self._root_id
        )
        _require(same, 'snapshot_allocation_changed', RuntimeError)

    def _file_digest(self, node, meta, running_total):
        """(sha256 of a regular single-link file, new byte total), within the size limits."""
        _require(meta.st_size <= _MAX_FILE_BYTES, 'oversized_snapshot_file', RuntimeError)
        total = running_total + meta.st_size
        _require(total <= _MAX_TOTAL_BYTES, 'oversized_snapshot_files', RuntimeError)
        return hashlib.sha256(node.read_bytes()).hexdigest(), total

    def _inventory(self):
        """{relative path: sha256, or None for a directory} of the allocation; anything odd refuses."""
        self._confirm_allocation()
        found = {}
        to_visit = [self._root]
        byte_total = 0
        while to_visit:
            folder = to_visit.pop()
            blobs.check_ancestry(folder)
            with os.scandir(folder) as listing:
                for child in listing:
                    node = Path(child.path)
                    blobs.check_ancestry(node)
                    relative = node.relative_to(self._root).as_posix()
                    expected = not blobs.is_link(node) and relative in self._allowed
                    _require(expected, 'unexpected_snapshot_path', RuntimeError)
                    meta = node.lstat()
                    folder_node = stat.S_ISDIR(meta.st_mode)
                    regular = stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1
                    _require(folder_node or regular, 'unexpected_snapshot_node', RuntimeError)
                    if folder_node:
                        found[relative] = None
                        to_visit.append(node)
                    if regular:
                        found[relative], byte_total = self._file_digest(node, meta, byte_total)
                    _require(len(found) <= _MAX_NODES, 'too_many_snapshot_nodes', RuntimeError)
        return found

    def _verify_unchanged(self):
        unchanged = self._inventory() == self._expected
        _require(unchanged, 'snapshot_files_changed', RuntimeError)

    def _spoil(self):
        self._tainted = True
        self._entries = []

    def _require_open(self):
        usable = not (self._tainted or self._finished)
        _require(usable, 'snapshot_unavailable', RuntimeError)

    @contextlib.contextmanager
    def _spoil_on_failure(self, *, rescan=False, widened=None):
        """Any error inside poisons the snapshot before it propagates.

        `rescan`: a mutating Library call may have half finished, so only a freshly taken, safe
        generated inventory is remembered (for cleanup). `widened`: an upstream delete failure that
        was swallowed must stay cleanable inside the old and new inventory already checked."""
        try:
            yield
        except BaseException:
            if widened is not None:
                self._allowed |= widened
            self._spoil()
            if rescan:
                self._expected = self._inventory()
            raise

    def _call_library(self, operation, *args, _mutation=False, **kwargs):
        """Run one Library call between two inventory checks (or a fresh inventory after a write)."""
        self._verify_unchanged()
        with self._spoil_on_failure(rescan=_mutation):
            outcome = operation(*args, **kwargs)
        if not _mutation:
            self._verify_unchanged()
            return outcome
        self._expected = self._inventory()
        return outcome

    def _write_entries(self, projections):
        library = self._library
        names = [_name(projection) for projection in projections]
        self._call_library(library.retain, names, _mutation=True)
        for projection, name in zip(projections, names):
            # The verdict and the confidence are recorded as supplied; nothing authenticates them.
            self._call_library(
                library.add,
                name,
                {_procedure_path(name): projection['procedure']},
                label='derived_snapshot',
                why='Supplied verdict: ' + projection['verdict'],
                experience=_experience(projection),
                _mutation=True,
            )
        self._call_library(library.rebuild_index, _mutation=True)

    def _publish(self, checked, widened):
        """Write the projections, confirm exactly those entries survive, and read them back."""
        self._verify_unchanged()
        self._allowed = widened
        self._write_entries(checked)
        self._allowed = self._paths(checked)
        self._verify_unchanged()
        stored = self._call_library(self._library.entries)
        wanted = sorted(_name(projection) for projection in checked)
        _require(stored == wanted, 'snapshot_retention_failed', RuntimeError)
        self._entries = checked
        return self._snapshot()

    def replace(self, entries: list[dict]) -> dict:
        with self._mutex:
            self._require_open()
            checked = _projections(entries)
            widened = self._allowed | self._paths(checked)
            with self._spoil_on_failure(widened=widened):
                return self._publish(checked, widened)

    def _entry_view(self, projection):
        name = _name(projection)
        tree = self._call_library(self._library.tree_of, name)
        exact = tree == {_procedure_path(name): projection['procedure']}
        _require(exact, 'snapshot_tree_mismatch', RuntimeError)
        self._verify_unchanged()
        notes = self._library.entry_dir(name) / 'EXPERIENCE.md'
        view = dict(projection)
        view['experience_text'] = notes.read_text(encoding='utf-8')
        view['tree'] = tree
        return view

    def _snapshot(self):
        self._verify_unchanged()
        views = [self._entry_view(projection) for projection in self._entries]
        self._verify_unchanged()
        index_text = self._library.index.read_text(encoding='utf-8')
        self._verify_unchanged()
        bound = {'identity_hash': self._owner_digest, 'entries': views, 'index_text': index_text}
        return {
            'snapshot_hash': _digest(bound),
            'entries': copy.deepcopy(views),
            'index_text': index_text,
            'coverage': 'derived_snapshot',
            'authority_status': 'not_checked',
            'business_proof': False,
        }

    def read(self) -> dict:
        with self._mutex:
            self._require_open()
            with self._spoil_on_failure():
                return self._snapshot()

    def _after_partial_delete(self):
        """After a failed delete, accept only a subset of the nodes already checked, unchanged."""
        left = self._inventory()
        known = self._expected
        # Changed content or a new path is never blessed for the retry.
        intact = all(path in known and known[path] == value for path, value in left.items())
        _require(intact, 'snapshot_cleanup_state_changed', RuntimeError)
        self._expected = left

    def _remove_allocation(self):
        try:
            shutil.rmtree(self._root)
        except OSError as failure:
            self._after_partial_delete()
            raise failure
        gone = not (self._root.exists() or self._root.is_symlink())
        _require(gone, 'snapshot_cleanup_failed', RuntimeError)

    def close(self) -> None:
        with self._mutex:
            if not self._finished:
                self._spoil()
                self._verify_unchanged()
                self._remove_allocation()
                self._finished = True
                self._expected = {}

    def __enter__(self):
        with self._mutex:
            self._require_open()
        return self

    def __exit__(self, *exc_info):
        self.close()
