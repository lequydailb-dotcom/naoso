"""Read-only checks that immutable cases belong to an inventory the host observed itself.

Passing here does not prove the provider granted anything. The host has to observe permission
and version freshness on its own, bind the canonical inventory into its grant, and check it again
at every execution boundary. A hash handed in by a caller is never authority.
"""

from __future__ import annotations

from datetime import datetime
from hashlib import sha256
from json import loads
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import evidence_store
import improvement_cases as cases
import improvement_store as store
from improvement_blobs import MAX_ASSET_BYTES, AssetUnavailable

_MATCH_FIELDS = frozenset(
    'source_ref source_version source_hash fixture_hash timezone data_period cutoff schema'
    ' redaction sufficient_source'.split()
)
_FIELDS = _MATCH_FIELDS | {'identity', 'permission_id', 'permission_version', 'freshness_policy'}
MAX_INVENTORY_ENTRIES = 1000
_FRESHNESS = {'snapshot_version', 'require_current_version'}
_PINNED_DIGESTS = ('source_hash', 'fixture_hash')
_MAX_SNAPSHOTS = 100


def _require_zoned(timezone, *stamps):
    """The zone must exist and every ISO stamp must carry an offset."""
    try:
        ZoneInfo(timezone)
        for stamp in stamps:
            if datetime.fromisoformat(stamp).utcoffset() is None:
                raise ValueError('timezone_required')
    except (ValueError, ZoneInfoNotFoundError) as error:
        raise ValueError('invalid_source_time') from error


def _check_entry(entry):
    for name in _FIELDS - {'permission_version', 'sufficient_source'}:
        cases._text(entry[name])
    for name in ('identity', *_PINNED_DIGESTS):
        cases._digest(entry[name])
    version = entry['permission_version']
    permitted = (
        type(version) is int
        and version > 0
        and entry['sufficient_source'] is True
        and entry['freshness_policy'] in _FRESHNESS
    )
    if not permitted:
        raise ValueError('invalid_trial_source_permission')
    _require_zoned(entry['timezone'], entry['cutoff'])


def validate_inventory(value):
    """The canonical form of closed, sufficient snapshot metadata; credentials and grants never."""
    if not isinstance(value, list) or MAX_INVENTORY_ENTRIES < len(value):
        raise ValueError('invalid_trial_source_inventory')
    for raw_entry in value:
        cases._fields(raw_entry, _FIELDS)
    frozen = cases._frozen(value)
    if evidence_store.redact(frozen) != frozen:
        raise ValueError('credential_bearing_trial_source_inventory')
    for entry in frozen:
        _check_entry(entry)
    keyed = [(store._json(entry), entry) for entry in frozen]
    if len({text for text, _ in keyed}) != len(keyed):
        raise ValueError('duplicate_trial_source_inventory')
    keyed.sort(key=lambda pair: pair[0])
    return [entry for _, entry in keyed]


def _manifest(row):
    """Checks the immutable row itself again instead of trusting its status or hash columns."""
    manifest = loads(row['manifest_json'])
    cases._fields(manifest, cases._SNAPSHOT_KEYS)
    version = manifest['version']
    usable = (
        type(version) is int
        and version == 1
        and manifest['sufficient_source'] is True
        and manifest['freshness'] == 'current'
        and row['status'] == 'sufficient'
    )
    if not usable:
        raise PermissionError('trial_source_insufficient')
    for name in cases._SNAPSHOT_KEYS - {'version', 'sufficient_source'}:
        cases._text(manifest[name])
    cases._digest(manifest['grant_hash'])
    for name in _PINNED_DIGESTS:
        cases._digest(row[name])
    _require_zoned(manifest['timezone'], manifest['captured_at'], manifest['cutoff'])
    sealed = dict(manifest)
    sealed.update(
        source_hash=row['source_hash'], fixture_hash=row['fixture_hash'], status=row['status']
    )
    if store._hash(sealed) != row['manifest_hash']:
        raise store.ConflictError('trial_source_manifest_changed')
    return manifest


def _exclude_baseline_body(raw, baseline):
    """Only an exact whole-body match is refused; nothing partial or semantic is claimed."""
    if raw and raw in baseline:
        raise PermissionError('trial_source_context_overlap')


def _snapshot_refs(case):
    """The case's snapshot ids, refused unless a short, unique, nonempty list of strings."""
    refs = case.get('snapshot_ids')
    sound = (
        isinstance(refs, list)
        and 0 < len(refs) <= _MAX_SNAPSHOTS
        and all(isinstance(ref, str) for ref in refs)
        and len(set(refs)) == len(refs)
    )
    if not sound:
        raise store.ConflictError('trial_source_case_changed')
    return refs


def _granted_case(connection, brain, request):
    """The case the request names, after the case set and case are proven unchanged."""
    set_id = request['case_set_id']
    case_set = cases.CaseStore._row(connection, 'improvement_case_sets', brain, set_id)
    listed = loads(case_set['manifest_json'])
    stored_hash = case_set['manifest_hash']
    if stored_hash != request['pins']['case_set_hash'] or store._hash(listed) != stored_hash:
        raise store.ConflictError('trial_source_case_set_changed')
    case_id = request['case_id']
    # A scoped read-only lookup: _case never touches its CaseStore instance, hence None.
    case = cases.CaseStore._case(None, connection, brain, set_id, case_id)
    named = [item for item in listed.get('cases', []) if item.get('id') == case_id]
    if len(named) != 1 or named[0] != case:
        raise store.ConflictError('trial_source_case_changed')
    return case


def _verify_snapshot(connection, brain, snapshot_id, request, inventory, blobs, baseline):
    row = cases.CaseStore._row(connection, 'improvement_snapshots', brain, snapshot_id)
    manifest = _manifest(row)
    if manifest['grant_hash'] != request['pins']['grant_hash']:
        raise PermissionError('trial_source_grant_mismatch')
    wanted = {
        name: row[name] if name in _PINNED_DIGESTS else manifest[name] for name in _MATCH_FIELDS
    }
    granted = sum(all(entry[k] == v for k, v in wanted.items()) for entry in inventory)
    if granted != 1:
        raise PermissionError('trial_source_not_granted')
    for digest in {row['source_hash'], row['fixture_hash']}:
        body = blobs.read(brain, digest)
        intact = (
            isinstance(body, bytes)
            and len(body) <= MAX_ASSET_BYTES
            and sha256(body).hexdigest() == digest
        )
        if not intact:
            raise AssetUnavailable('trial_source_bytes_changed')
        if baseline is not None:
            _exclude_baseline_body(body, baseline)


def authorize_case(connection, brain, request, inventory, *, blobs, baseline_content=None):
    """Proves the granted snapshots and their bytes match exactly; returns neither case nor content.

    Nothing is reserved for qualification, exposed, projected for a solver or read from an answer.
    ``blobs`` is a host dependency that must be given; it verifies the encrypted storage itself.
    ``baseline_content`` is optional trusted host text; when it is given, any whole nonempty
    source or fixture body found word for word inside it is refused.
    """
    if not callable(getattr(blobs, 'read', None)):
        raise ValueError('trial_source_blobs_required')
    has_baseline = baseline_content is not None
    if has_baseline and not isinstance(baseline_content, str):
        raise ValueError('invalid_trial_source_baseline')
    baseline = baseline_content.encode('utf-8') if has_baseline else None
    inventory = validate_inventory(inventory)
    request = cases._frozen(request)
    if not (isinstance(request, dict) and isinstance(request.get('pins'), dict)):
        raise ValueError('invalid_trial_source_request')
    cases._text(brain)
    for name in ('case_set_id', 'case_id'):
        cases._text(request.get(name), 128)
    for name in ('case_set_hash', 'grant_hash'):
        cases._digest(request['pins'].get(name))
    case = _granted_case(connection, brain, request)
    for snapshot_id in _snapshot_refs(case):
        _verify_snapshot(connection, brain, snapshot_id, request, inventory, blobs, baseline)
