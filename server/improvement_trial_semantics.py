"""Closed, private records of semantic sources, kept apart from the baseline the model sees.

Only trusted collectors make these records. Validation checks how they are written and what they
pin; it cannot prove a production surface is complete, nor turn arbitrary JSON into authority
over a source. Collectors must observe the real files, SQL and inventories again before the host
grants or uses them.
"""

from hashlib import sha256
from pathlib import Path

import evidence_store
import improvement_cases as cases
import improvement_store as store
from improvement_blobs import MAX_ASSET_BYTES
from improvement_trial_context import _ref

MAX_SEMANTIC_SOURCES = 1000
MAX_SOURCE_PROJECTIONS_BYTES = 6 * MAX_ASSET_BYTES
_FIELDS = frozenset(
    'kind ref locator role required present identity hash projection projection_hash'.split()
)
# The roles each kind of source may play.
_ROLES = dict(
    file={'protected', 'discovery', 'authority'},
    sql={'protected', 'authority'},
    inventory={'discovery', 'authority'},
    runtime={'volatile'},
    renderer={'authority'},
)
_PLAN_KEYS = ('kind', 'ref', 'locator', 'role', 'required')
_OBSERVED = ('identity', 'hash', 'projection', 'projection_hash')
_DIGESTS = ('identity', 'hash', 'projection_hash')
_MAX_SHAPE_BYTES = 16384
_COVERAGE = {'complete', 'unknown'}


def _size(value) -> int:
    return len(store._json(value).encode('utf-8'))


def _text_digest(text: str) -> str:
    return sha256(text.encode('utf-8')).hexdigest()


def _well_formed(item, kind, role, locator) -> bool:
    return (
        isinstance(kind, str)
        and kind in _ROLES
        and isinstance(role, str)
        and role in _ROLES[kind]
        and type(item['required']) is bool
        and type(item['present']) is bool
        and isinstance(locator, dict)
        and bool(locator)
        and _size(locator) <= _MAX_SHAPE_BYTES
    )


def _file_key(locator) -> str:
    """The case-folded full path a file locator names, after checking its root and relative."""
    cases._fields(locator, {'root', 'relative'})
    root = locator['root']
    sound_root = isinstance(root, str) and Path(root).is_absolute() and '..' not in Path(root).parts
    if not sound_root:
        raise ValueError('invalid_semantic_file_root')
    return str(Path(root) / cases.output_path(locator['relative'])).casefold()


def _check_present(item, kind, role):
    for name in _DIGESTS:
        cases._digest(item[name])
    body = item['projection']
    if kind == 'file' and role == 'discovery' and not isinstance(body, dict):
        raise ValueError('file_discovery_metadata_required')
    if store._hash(body) != item['projection_hash']:
        raise ValueError('semantic_projection_hash_mismatch')
    if kind != 'file' and item['projection_hash'] != item['hash']:
        raise ValueError('semantic_source_hash_mismatch')
    if role != 'protected':
        return
    if not isinstance(body, str):
        raise ValueError('protected_semantic_text_required')
    if kind == 'file' and _text_digest(body) != item['hash']:
        raise ValueError('protected_source_hash_mismatch')


def _sources(value):
    if not isinstance(value, list) or not 0 < len(value) <= MAX_SEMANTIC_SOURCES:
        raise ValueError('invalid_semantic_sources')
    seen_refs = set()
    seen_files = set()
    total = 0
    for item in value:
        cases._fields(item, _FIELDS)
        folded = _ref(item['ref']).casefold()
        kind, role = item['kind'], item['role']
        locator = item['locator']
        if not _well_formed(item, kind, role, locator):
            raise ValueError('invalid_semantic_source')
        if folded in seen_refs:
            raise ValueError('duplicate_semantic_ref')
        seen_refs.add(folded)
        if kind == 'file':
            where = _file_key(locator)
            if where in seen_files:
                raise ValueError('duplicate_semantic_file')
            seen_files.add(where)
        if item['present']:
            _check_present(item, kind, role)
        elif item['required'] or any(item[name] is not None for name in _OBSERVED):
            # An absent source may not claim to be required or carry observed values.
            raise ValueError('invalid_absent_semantic_source')
        total += _size(item)
        if MAX_SOURCE_PROJECTIONS_BYTES < total:
            raise ValueError('insufficient_source: semantic_sources_too_large')
    return value


def _plan(surface, sources):
    planned = [{name: item[name] for name in _PLAN_KEYS} for item in sources]
    return store._hash(dict(version=2, surface=surface, sources=planned))


def _check_baseline(context, sources):
    """The rendered baseline is nonempty, hashed right, and contains every protected text."""
    cases._fields(context, {'content', 'hash', 'coverage'})
    rendered = context['content']
    usable = (
        isinstance(rendered, str)
        and rendered.strip() != ''
        and len(rendered.encode('utf-8')) <= MAX_ASSET_BYTES
    )
    if not usable:
        raise ValueError('insufficient_source: semantic_context_empty_or_too_large')
    if _text_digest(rendered) != context['hash']:
        raise ValueError('semantic_context_hash_mismatch')
    coverage = context['coverage']
    if not (isinstance(coverage, str) and coverage in _COVERAGE):
        raise ValueError('invalid_semantic_context_coverage')
    for record in sources:
        shown = not (record['present'] and record['role'] == 'protected')
        if not shown and record['projection'] not in rendered:
            raise ValueError('insufficient_source: protected_text_not_rendered')


def validate_capture(value):
    """Checks a private typed capture; it reads no source and grants no authority."""
    capture = cases._frozen(value)
    cases._fields(capture, {'version', 'surface', 'plan_hash', 'sources', 'baseline_context'})
    version = capture['version']
    if not (type(version) is int and version == 2):
        raise ValueError('invalid_semantic_context_version')
    surface = capture['surface']
    if not (isinstance(surface, dict) and surface and _size(surface) <= _MAX_SHAPE_BYTES):
        raise ValueError('invalid_semantic_surface')
    sources = _sources(capture['sources'])
    if _plan(surface, sources) != capture['plan_hash']:
        raise ValueError('semantic_plan_hash_mismatch')
    _check_baseline(capture['baseline_context'], sources)
    if evidence_store.redact(capture) != capture:
        raise ValueError('insufficient_source: credential_bearing_semantic_context')
    return capture


def capture_semantics(*, surface, sources, content, complete_plan):
    """Freezes what the host observed plus a baseline rendered on purpose; adds no payload."""
    if type(complete_plan) is not bool:
        raise ValueError('invalid_semantic_completeness')
    if not isinstance(content, str):
        raise ValueError('invalid_semantic_context_content')
    frozen_sources = cases._frozen(sources)
    frozen_surface = cases._frozen(surface)
    _sources(frozen_sources)
    baseline = dict(
        content=content,
        hash=_text_digest(content),
        coverage='complete' if complete_plan else 'unknown',
    )
    capture = dict(
        version=2,
        surface=frozen_surface,
        plan_hash=_plan(frozen_surface, frozen_sources),
        sources=frozen_sources,
        baseline_context=baseline,
    )
    return validate_capture(capture)
