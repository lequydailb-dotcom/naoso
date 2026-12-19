"""Byte-exact, read-only snapshots of the sources named by a host context plan.

The host decides the surface schema, the authorized roots and whether the plan is complete.
This module only reads what it is handed: it never builds a production prompt, repairs
memory, looks at settings, or concludes on its own that a live surface is fully covered.
"""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from evidence_store import redact
from improvement_blobs import MAX_ASSET_BYTES, AssetUnavailable, check_ancestry
from improvement_cases import _frozen, output_path
from improvement_store import _hash, _json

MAX_CONTEXT_SOURCES = 100
MAX_PLAN_METADATA_BYTES = 16384

_MAX_REF_BYTES = 400
_WINDOWS_REPARSE_POINT = 0x400
_READ_FLAGS = (
    os.O_RDONLY
    | getattr(os, 'O_NOFOLLOW', 0)
    | getattr(os, 'O_BINARY', 0)
    | getattr(os, 'O_NONBLOCK', 0)
)
_ABSENT_MARK = '[optional source absent]'
_COLLECTION_TYPES = (list, tuple, set, frozenset)


@dataclass(frozen=True)
class ContextSource:
    """Protected source descriptor made by the host. Never build one from client JSON."""

    ref: str
    root: Path
    relative: str
    required: bool = True


def _insufficient(reason: str) -> ValueError:
    return ValueError(f'insufficient_source: {reason}')


def _ref(value):
    """Return `value` if it is a clean reference string, else raise `invalid_context_ref`."""
    acceptable = (
        isinstance(value, str)
        and value.strip() == value
        and bool(value)
        and len(value.encode('utf-8')) <= _MAX_REF_BYTES
        and all(32 <= ord(char) != 127 for char in value)
    )
    if not acceptable:
        raise ValueError('invalid_context_ref')
    return value


def _root(value):
    """Resolve an absolute, link-free directory root, or raise."""
    if not (isinstance(value, Path) and value.is_absolute()) or '..' in value.parts:
        raise ValueError('invalid_context_root')
    try:
        _check_path(value)
        resolved = value.resolve(strict=True)
        usable = resolved.is_dir()
    except (AssetUnavailable, OSError, RuntimeError) as error:
        raise _insufficient('context_root_unavailable') from error
    if not usable:
        raise _insufficient('context_root_unavailable')
    return resolved


def _fingerprint(info):
    """Identity fields that must agree between every observation of one file."""
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _check_path(path):
    """Refuse any symlink or Windows junction anywhere along `path`.

    `exists()` follows links and reports False for a dangling junction, so each lexical
    component is lstat-ed itself before an absent optional file can be accepted.
    """
    check_ancestry(path)
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        is_reparse = getattr(info, 'st_file_attributes', 0) & _WINDOWS_REPARSE_POINT
        if stat.S_ISLNK(info.st_mode) or is_reparse:
            raise AssetUnavailable('linked_context_path')


def _read_checked(path, pre_open):
    """Read the regular file `path` (already stat-ed as `pre_open`) and prove it did not change
    while being read. Returns its raw bytes."""
    if not stat.S_ISREG(pre_open.st_mode):
        raise _insufficient('context_source_not_file')
    if pre_open.st_size > MAX_ASSET_BYTES:
        raise _insufficient('context_source_too_large')
    with os.fdopen(os.open(path, _READ_FLAGS), 'rb') as handle:
        at_open = os.fstat(handle.fileno())
        if not stat.S_ISREG(at_open.st_mode):
            raise _insufficient('context_source_not_file')
        raw = handle.read(MAX_ASSET_BYTES + 1)
        at_close = os.fstat(handle.fileno())
    _check_path(path)
    post_close = path.stat()
    # Path stat and descriptor stat disagree on ctime under Windows, so ctime is only compared
    # within the same API; device, inode, size and mtime are compared across all four.
    steady = (
        len(raw) <= MAX_ASSET_BYTES
        and _fingerprint(pre_open) == _fingerprint(at_open)
        and _fingerprint(at_open) == _fingerprint(at_close)
        and _fingerprint(at_close) == _fingerprint(post_close)
        and pre_open.st_ctime_ns == post_close.st_ctime_ns
        and at_open.st_ctime_ns == at_close.st_ctime_ns
    )
    if not steady:
        raise _insufficient('context_source_changed')
    return raw


def _read(source):
    """Snapshot one source: (metadata record, text or None when an optional file is absent)."""
    root = _root(source.root)
    if root != source.root:
        raise _insufficient('context_root_changed')
    target = root / source.relative
    record = {
        'ref': source.ref,
        'root': str(root),
        'relative': source.relative,
        'required': source.required,
    }
    existed = False  # set once the file has been seen, so a later disappearance is a change
    try:
        _check_path(target)
        pre_open = target.stat()
        existed = True
        raw = _read_checked(target, pre_open)
        text = raw.decode('utf-8', errors='strict')
        if redact(text) != text:
            raise _insufficient('credential_bearing_context')
    except FileNotFoundError as error:
        if existed:
            raise _insufficient('context_source_changed') from error
        if source.required:
            raise _insufficient('required_context_source_missing') from error
        return {**record, 'present': False, 'identity': None, 'hash': None}, None
    except (AssetUnavailable, OSError, UnicodeError, RuntimeError) as error:
        raise _insufficient('context_source_unavailable') from error
    identity = _hash(
        {'dev': pre_open.st_dev, 'ino': pre_open.st_ino, 'ctime_ns': pre_open.st_ctime_ns}
    )
    digest = hashlib.sha256(raw).hexdigest()
    return {**record, 'present': True, 'identity': identity, 'hash': digest}, text


def _validated_plan(sources, excluded):
    """Check every source descriptor and return the normalised list of ContextSource."""
    skip_keys = {value.casefold() for value in excluded}
    plan = []
    seen_refs, seen_paths = set(), set()
    for source in sources:
        if type(source) is not ContextSource or type(source.required) is not bool:
            raise ValueError('invalid_context_source')
        ref = _ref(source.ref)
        relative = output_path(source.relative)
        root = _root(source.root)
        if skip_keys & {ref.casefold(), relative.casefold()}:
            raise ValueError('excluded_context_source')
        ref_key = ref.casefold()
        location_key = str(root / relative).casefold()
        if ref_key in seen_refs or location_key in seen_paths:
            raise ValueError('duplicate_context_source')
        seen_refs.add(ref_key)
        seen_paths.add(location_key)
        plan.append(ContextSource(ref, root, relative, source.required))
    return plan


def _section(ref, text):
    body = _ABSENT_MARK if text is None else text
    return f'[context-source {_json({"ref": ref})}]\n{body}\n[/context-source]\n'


def capture_context(sources, *, surface: dict, complete_plan: bool, excluded_refs=()) -> dict:
    """Snapshot a host plan, keeping every source byte and every absent optional explicit.

    ``surface`` is an opaque, non-empty canonical-JSON host descriptor whose closed schema is
    checked by the composing service. Coverage is ``complete`` only when ``complete_plan`` says
    so: sources being present never upgrades unknown coverage.
    """
    plan_shape_ok = (
        isinstance(sources, (list, tuple))
        and 1 <= len(sources) <= MAX_CONTEXT_SOURCES
        and type(complete_plan) is bool
    )
    if not plan_shape_ok:
        raise ValueError('invalid_context_plan')
    if not isinstance(surface, dict) or not surface:
        raise ValueError('invalid_context_surface')
    surface = _frozen(surface)
    if len(_json(surface).encode('utf-8')) > MAX_PLAN_METADATA_BYTES:
        raise ValueError('invalid_context_surface')
    exclusions_ok = (
        isinstance(excluded_refs, _COLLECTION_TYPES) and len(excluded_refs) <= MAX_CONTEXT_SOURCES
    )
    if not exclusions_ok:
        raise ValueError('invalid_context_exclusions')
    excluded = [_ref(value) for value in excluded_refs]
    if len({value.casefold() for value in excluded}) != len(excluded):
        raise ValueError('duplicate_context_exclusion')

    plan = _validated_plan(sources, excluded)
    plan_body = {
        'version': 1,
        'surface': surface,
        'complete_plan': complete_plan,
        'sources': [
            {
                'ref': entry.ref,
                'root': str(entry.root),
                'relative': entry.relative,
                'required': entry.required,
            }
            for entry in plan
        ],
        'excluded_refs': sorted(excluded, key=str.casefold),
    }
    if redact(plan_body) != plan_body:
        raise _insufficient('credential_bearing_context_plan')

    records, sections = [], []
    identities = set()
    total_bytes = 0
    for entry in plan:
        record, text = _read(entry)
        if record['present']:
            if record['identity'] in identities:
                raise ValueError('duplicate_context_source_identity')
            identities.add(record['identity'])
        records.append(record)
        section = _section(entry.ref, text)
        total_bytes += len(section.encode('utf-8'))
        if total_bytes > MAX_ASSET_BYTES:
            raise _insufficient('rendered_context_too_large')
        sections.append(section)
    # Look at every source once more after the whole set was read: an earlier file changing, or
    # an optional file appearing meanwhile, must not slip through as a mixed snapshot.
    for entry, first_look in zip(plan, records):
        if _read(entry)[0] != first_look:
            raise _insufficient('context_source_changed')

    content = ''.join(sections)
    baseline = {
        'content': content,
        'hash': hashlib.sha256(content.encode('utf-8')).hexdigest(),
        'coverage': 'complete' if complete_plan else 'unknown',
    }
    return {
        'version': 1,
        'surface': surface,
        'plan_hash': _hash(plan_body),
        'sources': records,
        'baseline_context': baseline,
    }
