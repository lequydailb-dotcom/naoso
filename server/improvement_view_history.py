"""Immutable view SQL/blob history only; no host, authoring or native backedges."""

import hashlib
import json

import improvement_store as IM
from improvement_experiment_lineage import _row, _same
from improvement_experiment_protocol import comparison_hash
from improvement_view_protocol import view_manifest

# Stored JSON blobs are small records; anything larger was not written by us.
_BLOB_LIMIT = 1024 * 1024

_VARIANT_COLUMNS = (('baseline', 'base_view_id'), ('candidate', 'candidate_view_id'))

# The base revision a comparison was measured against, carried by the
# receipt binding, by every manifest target and by every view row.
_BASE_KEYS = ('target_id', 'base_revision_id', 'base_hash', 'base_generation')

# Fields of the frozen definition the semantic receipt binding repeats.
_RECEIPT_DEFINITION_KEYS = (
    ('experiment_id', 'context_id')
    + _BASE_KEYS
    + ('binding_hash', 'baseline_context_hash', 'engine_config_hash', 'grant_hash')
    + ('scope_hash', 'context_generation', 'policy_version', 'evaluator')
)
_RECEIPT_ARM_KEYS = ('content_hash', 'patch_hash', 'provenance_hash', 'source_authority_hash')

# Fields of the frozen definition every view manifest repeats.
_MANIFEST_DEFINITION_KEYS = (
    ('experiment_id', 'context_id', 'context_generation', 'engine_config_hash')
    + ('baseline_context_hash', 'contract_hash', 'case_set_hash', 'grant_hash')
    + ('scope_hash', 'policy_version')
)

# Manifest fields the view row denormalizes for lookups.
_VIEW_ROW_KEYS = ('brain_id', 'experiment_id', 'context_id', 'comparison_id', 'variant') + (
    'candidate_id',
    'source_authority_hash',
)
_ASSET_KEYS = ('canonical_ref', 'before_hash', 'content_hash') + (
    'identity',
    'authority_hash',
    'origin',
)

_BINDING_SQL = 'SELECT * FROM improvement_comparison_views WHERE comparison_id=? AND brain_id=?'
_VIEW_SQL = (
    'SELECT * FROM improvement_effective_views'
    ' WHERE id=? AND brain_id=? AND comparison_id=? AND variant=?'
)
_FREEZE_SQL = (
    'SELECT request_hash,result_json FROM improvement_events WHERE brain_id=? '
    "AND operation='comparison_views_freeze' ORDER BY id"
)
_ASSETS_SQL = (
    'SELECT * FROM improvement_effective_view_assets'
    ' WHERE view_id=? AND brain_id=? ORDER BY position'
)
_OWNER_SQL = (
    'SELECT result_json FROM improvement_events WHERE brain_id=? AND event_key=? '
    "AND operation='semantic_owner_arbitration'"
)


def _ensure(holds, code):
    """Every broken invariant in this history surfaces as the same kind of conflict."""
    if not holds:
        raise IM.ConflictError(code)


def _pick(source, keys):
    return {key: source[key] for key in keys}


def _binding_row(connection, brain, comparison_id):
    return connection.execute(_BINDING_SQL, (comparison_id, brain)).fetchone()


def metadata(connection, brain, comparison_id):
    """Describe the frozen view pair of a comparison, or None while none is frozen."""
    binding = _binding_row(connection, brain, comparison_id)
    if binding is None:
        return None
    receipt_id = binding['semantic_receipt_id']
    views = {}
    for variant, column in _VARIANT_COLUMNS:
        view = connection.execute(
            _VIEW_SQL, (binding[column], brain, comparison_id, variant)
        ).fetchone()
        _ensure(
            view is not None and view['semantic_receipt_id'] == receipt_id,
            'comparison_view_metadata_changed',
        )
        views[variant] = {'view_id': view['id'], 'manifest_hash': view['manifest_hash']}
    return {
        'evidence_class': 'technical',
        'comparison_id': comparison_id,
        'binding_hash': binding['binding_hash'],
        'semantic_receipt_id': receipt_id,
        'created_at': binding['created_at'],
        'views': views,
    }


def _freeze_events(connection, brain, comparison_id):
    """Every freeze event whose recorded result names this comparison."""
    found = []
    for event in connection.execute(_FREEZE_SQL, (brain,)):
        try:
            result = json.loads(event['result_json'])
        except (ValueError, TypeError) as error:
            raise IM.ConflictError('comparison_view_publication_changed') from error
        if type(result) is dict and result.get('comparison_id') == comparison_id:
            found.append((event, result))
    return found


def require_publication(connection, brain, value, current_generation):
    """Metadata counts only when exactly one intact freeze event published it."""
    comparison_id = value['comparison_id']
    found = _freeze_events(connection, brain, comparison_id)
    if len(found) != 1:
        raise PermissionError('comparison_view_publication_unavailable')
    event, result = found[0]
    generation = result.get('generation')
    in_range = type(generation) is int and 2 <= generation <= current_generation
    _ensure(in_range, 'comparison_view_publication_changed')
    request = {'comparison_id': comparison_id, 'expected_generation': generation - 1}
    intact = (
        result == {**value, 'generation': generation}
        and event['result_json'] == IM._json(result)
        and event['request_hash'] == IM._hash(request)
    )
    _ensure(intact, 'comparison_view_publication_changed')


def _json_blob(blobs, brain, digest):
    """Load a blob that must hash to its digest and be stored in canonical JSON."""
    data = blobs.read(brain, digest)
    sound = (
        type(data) is bytes
        and len(data) <= _BLOB_LIMIT
        and hashlib.sha256(data).hexdigest() == digest
    )
    _ensure(sound, 'comparison_view_blob_changed')
    parsed = json.loads(data)
    _ensure(IM._json(parsed).encode('utf-8') == data, 'comparison_view_blob_changed')
    return parsed


def _verified_receipt(connection, brain, blobs, saved, frozen, comparison, arm):
    """Return the semantic receipt and its binding once both match this arm."""
    receipt_id = saved['semantic_receipt_id']
    receipt = _row(connection, 'improvement_semantic_receipts', brain, receipt_id)
    candidate_id = arm['candidate_id']
    _same({'candidate_id': candidate_id, 'experiment_id': frozen['experiment_id']}, receipt)
    bound = _json_blob(blobs, brain, receipt['binding_blob_hash'])
    evidence = _json_blob(blobs, brain, receipt['blob_hash'])
    _same(
        {
            'version': 1,
            'candidate_id': candidate_id,
            'definition_hash': comparison['definition_hash'],
            **_pick(frozen, _RECEIPT_DEFINITION_KEYS),
            **_pick(arm, _RECEIPT_ARM_KEYS),
        },
        bound,
    )
    consistent = (
        receipt['binding_blob_hash'] == receipt['binding_hash']
        and evidence['binding'] == bound
        and IM._hash(evidence['assessment']) == receipt['assessment_hash']
        and IM._hash(evidence['dependencies']) == bound['dependency_hash']
        and all(
            evidence[key] == receipt[key] for key in ('candidate_id', 'operation_id', 'result_id')
        )
    )
    _ensure(consistent, 'semantic_receipt_changed')
    return receipt, bound


def _verified_manifest(connection, brain, blobs, variant, view_id, context):
    """Load one variant's manifest and prove its row, receipt and asset agree."""
    frozen, comparison, arm, receipt, bound = context
    view = _row(connection, 'improvement_effective_views', brain, view_id)
    _ensure(view['manifest_blob_hash'] == view['manifest_hash'], 'comparison_view_manifest_changed')
    manifest = view_manifest(_json_blob(blobs, brain, view['manifest_blob_hash']))
    _same(
        {
            'brain_id': brain,
            'comparison_id': comparison['id'],
            'comparison_hash': comparison_hash(comparison),
            'definition_hash': comparison['definition_hash'],
            'arm_ordinal': comparison['ordinal'],
            'arm_hash': comparison['arm_hash'],
            'candidate_id': arm['candidate_id'],
            'variant': variant,
            **_pick(frozen, _MANIFEST_DEFINITION_KEYS),
        },
        manifest,
    )
    target = manifest['target']
    _same(_pick(frozen, _BASE_KEYS), target)
    _same(
        _pick(manifest, _VIEW_ROW_KEYS)
        | _pick(target, _BASE_KEYS)
        | {'semantic_receipt_id': receipt['id']},
        view,
    )
    semantic = manifest['semantic']
    expected_semantic = {
        'receipt_id': receipt['id'],
        'binding_hash': receipt['binding_hash'],
        'assessment_hash': receipt['assessment_hash'],
        'dependency_hash': bound['dependency_hash'],
        'owner_event_key': semantic['owner_event_key'],
    }
    authority = manifest['source_authority_hash']
    _ensure(
        semantic == expected_semantic
        and authority == bound['source_authority_hash']
        and authority == arm['source_authority_hash'],
        'comparison_view_semantic_changed',
    )
    first = manifest['assets'][0]
    wanted_content = frozen['base_hash'] if variant == 'baseline' else arm['content_hash']
    _ensure(first['content_hash'] == wanted_content, 'comparison_view_content_changed')
    stored = list(connection.execute(_ASSETS_SQL, (view['id'], brain)))
    _ensure(len(stored) == 1, 'comparison_view_assets_changed')
    _same({'position': 0, 'asset_id': first['id'], **_pick(first, _ASSET_KEYS)}, stored[0])
    return manifest


def _require_owner_pass(connection, brain, owner_key, arm, receipt):
    """A contested receipt needs the arbitration event that let this arm own it."""
    event = connection.execute(_OWNER_SQL, (brain, owner_key)).fetchone()
    if event is None:
        raise PermissionError('view_semantic_owner_event_unavailable')
    verdict = {
        'candidate_id': arm['candidate_id'],
        'receipt_id': receipt['id'],
        'binding_hash': receipt['binding_hash'],
        'verdict': 'pass',
    }
    _same(verdict, json.loads(event[0]))


def load_history(connection, brain, proof, *, blobs):
    """Re-prove a published view pair from SQL rows and blobs, then return both."""
    definition = proof['definition']
    comparison = proof['comparison']
    arm = proof['arm']
    comparison_id = comparison['id']
    saved = metadata(connection, brain, comparison_id)
    if saved is None:
        raise PermissionError('comparison_views_unavailable')
    owner_experiment = _row(
        connection, 'improvement_experiments', brain, definition['experiment_id']
    )
    require_publication(connection, brain, saved, owner_experiment['generation'])
    binding = _binding_row(connection, brain, comparison_id)
    _ensure(
        binding['binding_blob_hash'] == binding['binding_hash'], 'comparison_view_binding_changed'
    )
    receipt, bound = _verified_receipt(connection, brain, blobs, saved, definition, comparison, arm)
    context = (definition, comparison, arm, receipt, bound)
    manifests = {
        variant: _verified_manifest(
            connection, brain, blobs, variant, saved['views'][variant]['view_id'], context
        )
        for variant in ('baseline', 'candidate')
    }
    baseline = manifests['baseline']
    paired = all(manifests['candidate'][part] == baseline[part] for part in ('target', 'semantic'))
    _ensure(paired, 'comparison_view_pair_changed')
    expected_binding = {
        'version': 1,
        'evidence_class': 'technical',
        'brain_id': brain,
        'comparison_id': comparison_id,
        'comparison_hash': baseline['comparison_hash'],
        'definition_hash': comparison['definition_hash'],
        'source_authority_hash': baseline['source_authority_hash'],
        'semantic': baseline['semantic'],
        'views': saved['views'],
    }
    stored_binding = _json_blob(blobs, brain, binding['binding_blob_hash'])
    _ensure(stored_binding == expected_binding, 'comparison_view_binding_changed')
    contested_by = baseline['semantic']['owner_event_key']
    if contested_by is not None:
        _require_owner_pass(connection, brain, contested_by, arm, receipt)
    return {
        variant: {**saved['views'][variant], 'manifest': manifest}
        for variant, manifest in manifests.items()
    }
