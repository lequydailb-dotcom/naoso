"""The closed, immutable identity of a view; neither its shape nor its hashes grant runtime power."""

import re
from json import loads

import improvement_blobs as blobs
import improvement_store as store

_INVALID = 'invalid_effective_view'
_NOT_JSON = (TypeError, UnicodeError, RecursionError)
_ID_SHAPE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z')
_HASH_SHAPE = re.compile(r'[0-9a-f]{64}\Z')
_SKILL_PATH = re.compile(r'skills/([a-z0-9][a-z0-9_-]{0,127})/SKILL\.md\Z')
_OWNERSHIPS = ('user_protected', 'user_managed')
# Windows device names: a skill folder spelled like one cannot be created or opened safely.
_DEVICES = frozenset(
    ['con', 'prn', 'aux', 'nul'] + [f'{port}{n}' for port in ('com', 'lpt') for n in range(1, 10)]
)
_HASH_FIELDS = frozenset(
    'comparison_hash definition_hash arm_hash engine_config_hash baseline_context_hash'
    ' contract_hash case_set_hash grant_hash scope_hash source_authority_hash'.split()
)
_ID_FIELDS = ('experiment_id', 'context_id', 'comparison_id', 'candidate_id')
_VIEW_KEYS = (
    _HASH_FIELDS
    | set(_ID_FIELDS)
    | {'version', 'evidence_class', 'brain_id', 'context_generation', 'arm_ordinal', 'variant'}
    | {'target', 'policy_version', 'semantic', 'assets'}
)
_TARGET_IDS = ('target_id', 'base_revision_id')
_TARGET_HASHES = ('base_hash', 'identity', 'protected_hash')
_TARGET_KEYS = {*_TARGET_IDS, *_TARGET_HASHES, 'base_generation', 'canonical_ref', 'ownership'}
_SEMANTIC_HASHES = ('binding_hash', 'assessment_hash', 'dependency_hash')
_SEMANTIC_KEYS = {'receipt_id', *_SEMANTIC_HASHES, 'owner_event_key'}
_ASSET_HASHES = ('before_hash', 'content_hash', 'identity', 'authority_hash')
_ASSET_KEYS = {'id', 'canonical_ref', *_ASSET_HASHES, 'origin'}
_LARGEST = 2**63 - 1


def _ensure(condition):
    if condition:
        return
    raise ValueError(_INVALID)


def _closed(record, keys):
    """A dict with exactly `keys`, no more and no fewer."""
    _ensure(type(record) is dict and record.keys() == keys)


def _matches(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def _is_id(value):
    _ensure(_matches(_ID_SHAPE, value))


def _is_hash(value):
    _ensure(_matches(_HASH_SHAPE, value))


def _count(value, low=1, high=_LARGEST):
    _ensure(type(value) is int and low <= value and value <= high)


def _short_text(value, maximum):
    """Nonempty, already trimmed, no longer than `maximum`, and free of control characters."""
    clean = type(value) is str and all(32 <= ord(ch) != 127 for ch in value)
    _ensure(clean and 0 < len(value) <= maximum and value.strip() == value)


def _every(check, record, names):
    for name in names:
        check(record[name])


def _canonical(value):
    """The value after one canonical JSON round trip, refused when it is too big or not JSON."""
    try:
        encoded = store._json(value).encode('utf-8')
        _ensure(blobs.MAX_ASSET_BYTES >= len(encoded))
        return loads(encoded)
    except _NOT_JSON as failure:
        raise ValueError(_INVALID) from failure


def _check_header(view):
    _closed(view, _VIEW_KEYS)
    _count(view['version'], 1, 1)
    _ensure(view['evidence_class'] == 'technical' and view['variant'] in ('baseline', 'candidate'))
    _short_text(view['brain_id'], 1000)
    _every(_is_id, view, _ID_FIELDS)
    _every(_is_hash, view, _HASH_FIELDS)
    _count(view['context_generation'])
    _count(view['policy_version'], 0)
    _count(view['arm_ordinal'], 1, 3)


def _check_target(target):
    """Returns the skill path the target names, after checking the whole target."""
    _closed(target, _TARGET_KEYS)
    _every(_is_id, target, _TARGET_IDS)
    _every(_is_hash, target, _TARGET_HASHES)
    _count(target['base_generation'])
    _ensure(target['ownership'] in _OWNERSHIPS)
    skill_path = target['canonical_ref']
    found = _SKILL_PATH.fullmatch(skill_path) if type(skill_path) is str else None
    _ensure(found is not None and found[1] not in _DEVICES)
    return skill_path


def _check_semantic(semantic):
    _closed(semantic, _SEMANTIC_KEYS)
    _is_id(semantic['receipt_id'])
    _every(_is_hash, semantic, _SEMANTIC_HASHES)
    event_key = semantic['owner_event_key']
    if event_key is not None:
        _short_text(event_key, 160)
        _ensure(len(event_key) >= 8)


def _check_asset(view, target, skill_path):
    listed = view['assets']
    _ensure(type(listed) is list and len(listed) == 1)
    (asset,) = listed
    _closed(asset, _ASSET_KEYS)
    _is_id(asset['id'])
    _every(_is_hash, asset, _ASSET_HASHES)
    is_baseline = view['variant'] == 'baseline'
    expected_id = target['base_revision_id'] if is_baseline else view['candidate_id']
    bound = (
        asset['id'] == expected_id
        and asset['canonical_ref'] == skill_path
        and asset['before_hash'] == target['base_hash']
        and asset['identity'] == target['identity']
        and asset['authority_hash'] == view['source_authority_hash']
        and asset['origin'] == view['variant']
    )
    _ensure(bound)
    # A baseline view must point at the unchanged base content.
    _ensure(not is_baseline or asset['content_hash'] == target['base_hash'])


def view_manifest(value):
    """Checks the detached metadata only; the host still verifies every real binding itself."""
    view = _canonical(value)
    _check_header(view)
    target = view['target']
    skill_path = _check_target(target)
    _check_semantic(view['semantic'])
    _check_asset(view, target, skill_path)
    return view


def view_hash(value):
    """The hash of the checked canonical projection, which holds no ids nor a hash of itself."""
    return store._hash(view_manifest(value))
