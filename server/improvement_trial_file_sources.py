"""Trial sources made of current UTF-8 files the owner picked inside their own brain.

Only metadata leaves this observer. A frozen inventory is read again and compared, never
refreshed. Permission versions are hashes of the authority that was observed (lineage, modes,
owners, native ACLs), not counters. Because a mutable file cannot prove an old version was kept,
snapshot_version is not offered. Nothing here runs tools or writes to the filesystem.
"""

from __future__ import annotations

import errno
import hashlib
import os
import stat
import sys
from pathlib import Path

import improvement_cases as IC
import improvement_store as IM
from evidence_store import redact
from improvement_blobs import MAX_ASSET_BYTES
from improvement_trial_selection import _identity as _read_identity, _read_stable
from improvement_trial_sources import validate_inventory
from resonance_store import Principal

_REF_PREFIX = 'brain-file:'
_METADATA = {'timezone', 'data_period', 'cutoff', 'schema', 'freshness_policy'}
_FRESHNESS = 'require_current_version'
# Folder names, file stems and suffixes that are never offered as a source.
_DENIED_PARTS = frozenset(
    'state auth secrets credentials logs cache node_modules __pycache__ venv'.split()
)
_DENIED_NAMES = frozenset(
    'settings credentials secrets token tokens auth id_rsa id_ed25519 id_ecdsa'.split()
)
_DENIED_SUFFIXES = frozenset('.pem .key .p12 .pfx .keystore .kdbx'.split())
_MAX_REFS = 1000
_REPARSE_POINT = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT
_MANIFEST_KEYS = (
    'source_ref',
    'source_version',
    'timezone',
    'data_period',
    'cutoff',
    'schema',
    'redaction',
    'sufficient_source',
)

# Windows security API pieces used by _acl_hash.
_OWNER_GROUP_DACL = 7  # OWNER | GROUP | DACL_SECURITY_INFORMATION
_ERROR_INSUFFICIENT_BUFFER = 122
# Linux extended attributes that carry access control.
_ACL_XATTRS = ('system.posix_acl_access', 'system.posix_acl_default', 'security.selinux')
_MISSING_XATTR = {errno.ENODATA, errno.ENOTSUP, errno.EOPNOTSUPP}


def _part_denied(part: str) -> bool:
    name = part.casefold()
    if name.startswith('.') or name in _DENIED_PARTS or name in _DENIED_NAMES:
        return True
    stem = name.split('.', 1)[0]
    return stem in _DENIED_NAMES or Path(name).suffix in _DENIED_SUFFIXES


def _relative(source_ref):
    """Validate a `brain-file:` reference and return its normalised relative path."""
    IC._text(source_ref)
    allowed = source_ref.startswith(_REF_PREFIX) and redact(source_ref) == source_ref
    rel = IC.output_path(source_ref[len(_REF_PREFIX) :]) if allowed else ''
    if not allowed or any(_part_denied(part) for part in rel.split('/')):
        raise PermissionError('brain_file_source_denied')
    return rel


def _metadata(supplied):
    """Validate snapshot metadata supplied for one file and return it frozen."""
    IC._fields(supplied, _METADATA)
    frozen = IC._frozen(supplied)
    if frozen['freshness_policy'] != _FRESHNESS:
        raise ValueError('unsupported_brain_file_freshness_policy')
    # Borrow the inventory validator for the metadata fields only; the placeholders below
    # grant nothing and the probe entry is discarded.
    probe = dict(frozen)
    probe.update(
        source_ref='metadata-validation',
        source_version='metadata-validation',
        identity='a' * 64,
        source_hash='b' * 64,
        fixture_hash='c' * 64,
        redaction='none',
        sufficient_source=True,
        permission_id='metadata-validation',
        permission_version=1,
    )
    validate_inventory([probe])
    return frozen


def _is_link_like(info):
    """True for a symlink or a Windows reparse point (junction and friends)."""
    attributes = getattr(info, 'st_file_attributes', 0)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & _REPARSE_POINT)


def _incarnation_of(info):
    # On Windows the birth time survives edits to content and mode. Where there is no birth
    # time, ctime is used instead, so any change invalidates rather than guessing identity.
    birth = getattr(info, 'st_birthtime_ns', info.st_ctime_ns)
    return {
        'device': info.st_dev,
        'inode': info.st_ino,
        'kind': stat.S_IFMT(info.st_mode),
        'birth': birth,
    }


def _windows_acl_hash(path):
    import ctypes
    from ctypes import wintypes

    get_security = ctypes.WinDLL('advapi32', use_last_error=True).GetFileSecurityW
    get_security.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    get_security.restype = wintypes.BOOL
    target = str(path)
    size = wintypes.DWORD()
    # First call only asks for the size and must fail with "insufficient buffer".
    get_security(target, _OWNER_GROUP_DACL, None, 0, ctypes.byref(size))
    size_ok = 1 <= size.value <= MAX_ASSET_BYTES
    if ctypes.get_last_error() != _ERROR_INSUFFICIENT_BUFFER or not size_ok:
        raise OSError('brain_file_acl_unavailable')
    descriptor = ctypes.create_string_buffer(size.value)
    filled = get_security(
        target, _OWNER_GROUP_DACL, descriptor, len(descriptor), ctypes.byref(size)
    )
    if not filled or size.value > len(descriptor):
        raise OSError('brain_file_acl_unavailable')
    return hashlib.sha256(descriptor.raw[: size.value]).hexdigest()


def _linux_acl_hash(path):
    observed = {}
    for attribute in _ACL_XATTRS:
        try:
            blob = os.getxattr(path, attribute, follow_symlinks=False)
        except OSError as exc:
            if exc.errno not in _MISSING_XATTR:
                raise
            observed[attribute] = 'absent'
        else:
            observed[attribute] = hashlib.sha256(blob).hexdigest()
    return IM._hash(observed)


def _acl_hash(target):
    """Hash of the real native ACL data; when it cannot be read this raises, never allows."""
    if sys.platform == 'win32':
        return _windows_acl_hash(target)
    if sys.platform == 'linux' and hasattr(os, 'getxattr'):
        return _linux_acl_hash(target)
    raise OSError('brain_file_acl_platform_unverified')


def _root(owner):
    """The owner's brain folder, required to be canonical and free of links all the way up."""
    if not isinstance(owner, Principal):
        raise PermissionError('owner_required')
    brain_path = IM._brain(owner)
    brain_root = Path(brain_path)
    canonical = (
        brain_root.is_absolute()
        and os.path.normcase(os.path.normpath(brain_path)) == os.path.normcase(brain_path)
        and brain_root == Path(os.path.abspath(brain_path))
    )
    if not canonical:
        raise PermissionError('canonical_brain_root_required')
    # PermissionError is an OSError, so a bad folder and an unreadable one report the same way.
    try:
        for folder in reversed((brain_root, *brain_root.parents)):
            folder_stat = folder.lstat()
            if _is_link_like(folder_stat) or not stat.S_ISDIR(folder_stat.st_mode):
                raise PermissionError('brain_file_root_unavailable')
    except OSError:
        raise PermissionError('brain_file_root_unavailable') from None
    return brain_root


def _authority(brain_root, rel_path):
    """Observed authority for every step from `brain_root` down to the file, in order."""
    chain = [brain_root]
    for part in rel_path.split('/'):
        chain.append(chain[-1] / part)
    leaf = len(chain) - 1
    observed = []
    try:
        for depth, step in enumerate(chain):
            st = step.lstat()
            is_leaf = depth == leaf
            right_kind = stat.S_ISREG(st.st_mode) if is_leaf else stat.S_ISDIR(st.st_mode)
            hard_linked = is_leaf and st.st_nlink != 1
            if _is_link_like(st) or not right_kind or hard_linked:
                raise PermissionError('brain_file_source_unavailable')
            observed.append(
                {
                    'incarnation': _incarnation_of(st),
                    'mode': stat.S_IMODE(st.st_mode),
                    'uid': getattr(st, 'st_uid', None),
                    'gid': getattr(st, 'st_gid', None),
                    'attributes': getattr(st, 'st_file_attributes', 0),
                    'acl_hash': _acl_hash(step),
                }
            )
    except OSError:
        raise PermissionError('brain_file_authority_unavailable') from None
    return observed


def _decode_text(raw: bytes) -> str:
    try:
        text = raw.decode('utf-8', errors='strict')
    except UnicodeDecodeError:
        raise ValueError('brain_file_utf8_required') from None
    if '\x00' in text or redact(text) != text:
        raise ValueError('brain_file_sensitive_or_binary_input')
    return text


def _valid_scope(source_refs) -> bool:
    if not isinstance(source_refs, list) or not 1 <= len(source_refs) <= _MAX_REFS:
        return False
    if not all(isinstance(ref, str) for ref in source_refs):
        return False
    return len(set(source_refs)) == len(source_refs)


class BrainFileFixtures:
    """Observer for owner-selected brain files, usable as a trial source provider."""

    def __init__(self, initial_sources=None):
        chosen = {} if initial_sources is None else initial_sources
        if not isinstance(chosen, dict) or len(chosen) > _MAX_REFS:
            raise ValueError('invalid_brain_file_sources')
        validated = {}
        for source_ref, supplied in chosen.items():
            _relative(source_ref)
            validated[source_ref] = _metadata(supplied)
        self.initial_sources = validated

    def _capture(self, owner, source_ref, supplied):
        """Read one file under a before/after authority check; return (entry, raw bytes)."""
        rel = _relative(source_ref)
        checked = _metadata(supplied)
        brain_root = _root(owner)
        lineage = _authority(brain_root, rel)
        path = brain_root.joinpath(*rel.split('/'))
        data, read_id = _read_stable(path, MAX_ASSET_BYTES)
        _decode_text(data)
        # Look again after reading: the root, any ancestor and the file must be unchanged,
        # including an ancestor that was moved or deleted meanwhile.
        unchanged = (
            _root(owner) == brain_root
            and _authority(brain_root, rel) == lineage
            and _read_identity(path.lstat()) == read_id
        )
        if not unchanged:
            raise IM.ConflictError('brain_file_authority_changed')

        root_id = IM._hash(
            {'path': os.path.normcase(str(brain_root)), 'incarnation': lineage[0]['incarnation']}
        )
        lineage_ids = [step['incarnation'] for step in lineage]
        identity = IM._hash({'root': root_id, 'relative': rel, 'lineage': lineage_ids})
        grant = {
            'actor': owner.by,
            'root': root_id,
            'ref': source_ref,
            'projection': lineage,
            'metadata': checked,
        }
        content_hash = hashlib.sha256(data).hexdigest()
        entry = dict(checked)
        entry.update(
            source_ref=source_ref,
            source_version=content_hash,
            source_hash=content_hash,
            fixture_hash=content_hash,
            identity=identity,
            redaction='none',
            sufficient_source=True,
            permission_id=IM._hash({'actor': owner.by, 'root': root_id, 'ref': source_ref}),
            permission_version=int(IM._hash(grant), 16) + 1,
        )
        return validate_inventory([entry])[0], data

    def _observe(self, principal, source_refs, metadata):
        entries = [self._capture(principal, ref, metadata[ref])[0] for ref in source_refs]
        return validate_inventory(entries)

    def __call__(self, principal, source_refs, *, frozen_inventory=None):
        _root(principal)  # fail early for anyone but the owner
        if not _valid_scope(source_refs):
            raise ValueError('invalid_brain_file_scope')
        frozen = None if frozen_inventory is None else validate_inventory(frozen_inventory)
        if frozen is None:
            per_ref = self.initial_sources
            if not set(source_refs).issubset(per_ref):
                raise PermissionError('brain_file_selection_required')
        else:
            by_ref = {entry['source_ref']: entry for entry in frozen}
            if len(by_ref) != len(frozen) or set(by_ref) != set(source_refs):
                raise PermissionError('brain_file_scope_changed')
            per_ref = {ref: {key: entry[key] for key in _METADATA} for ref, entry in by_ref.items()}

        first = self._observe(principal, source_refs, per_ref)
        if frozen is not None and first != frozen:
            raise IM.ConflictError('brain_file_frozen_source_changed')
        # Reading a later file can alter an earlier one after that file's own check closed.
        # So the whole set is observed once more (authority and root included) and has to
        # match the first pass exactly; no grant is refreshed on the way.
        if self._observe(principal, source_refs, per_ref) != first:
            raise IM.ConflictError('brain_file_inventory_changed_during_capture')
        return first

    def capture(self, principal, source_ref, *, expected_entry):
        """Re-read one frozen entry and return its bytes plus the manifest for the trial."""
        frozen = validate_inventory([expected_entry])[0]
        if frozen['source_ref'] != source_ref:
            raise PermissionError('brain_file_scope_changed')
        wanted = {key: frozen[key] for key in _METADATA}
        entry, raw = self._capture(principal, source_ref, wanted)
        if entry != frozen:
            raise IM.ConflictError('brain_file_frozen_source_changed')
        manifest = {'version': 1, 'freshness': 'current'}
        manifest.update((key, entry[key]) for key in _MANIFEST_KEYS)
        return {'raw': raw, 'fixture': raw, 'manifest': manifest}
