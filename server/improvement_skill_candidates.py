"""Skill edits the owner asks for, kept outside the canonical skill files and outside any
executable bundle.

A new write looks at the real source file and its native permissions both before and after the
slow encrypted publication step, so nothing changes underneath it unnoticed. Replaying an old
event returns the recorded answer and grants nothing new.
"""

from __future__ import annotations

import json
import secrets
import time
from contextlib import closing
from dataclasses import asdict
from pathlib import Path

import improvement_assets as IA
import improvement_cases as IC
import improvement_store as IM
from evidence_store import redact
from improvement_blobs import AssetUnavailable
from improvement_candidate_records import CandidateRecords, identifier
from improvement_skill_patch import body_layout, validate_body_patch, _boundary
from improvement_trial_file_sources import _root, _authority
from improvement_trial_records import HostContextRecords, _brain

# A skill baseline is only trusted when its manifest carries exactly these target fields, plus
# enabled=True and an empty agent key.
_MANIFEST_FIELDS = (
    'kind',
    'canonical_ref',
    'source_hash',
    'protected_hash',
    'ownership',
    'identity',
)
# Experiment phases after which no new candidate may be written.
_CLOSED_PHASES = ('stopping', 'completed', 'rejected', 'inconclusive', 'cancelled', 'stale')
# Fields every stored provenance record has; a composed candidate also has composition_id.
_PROVENANCE_FIELDS = frozenset(
    {
        'version',
        'context_id',
        'experiment_id',
        'target_id',
        'base_revision_id',
        'before_hash',
        'after_hash',
        'patch_hash',
        'ordinal',
        'source_authority_hash',
        'context_generation',
        'authority_id',
        'authority_generation',
        'owner_request_event',
        'evidence_refs',
        'semantic_status',
        'reference_inventory',
        'dependency_status',
    }
)
# Composed candidates take the third slot; owner-written ones the first two.
_COMPOSED_ORDINAL = 3
_MAX_SLOTS = 2
_MAX_REGION_END = 1048576

_OWNER_REQUEST_SQL = (
    'SELECT result_json FROM improvement_events WHERE brain_id=? '
    "AND event_key=? AND operation='skill_candidate_owner_request'"
)
_EXPERIMENTS_TABLE_SQL = (
    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='improvement_experiments'"
)
_EXPERIMENT_SEAL_SQL = (
    'SELECT e.phase,EXISTS(SELECT 1 FROM improvement_experiment_selections s WHERE '
    's.experiment_id=e.id AND s.brain_id=e.brain_id) AS sealed FROM improvement_experiments e WHERE '
    'e.id=? AND e.brain_id=?'
)
_ACTIVE_REGIONS_SQL = (
    'SELECT a.* FROM improvement_candidate_authorities a '
    'JOIN improvement_candidate_authority_grants g ON g.authority_id=a.id AND '
    'g.brain_id=a.brain_id WHERE a.brain_id=? AND a.context_id=? AND a.target_id=? AND '
    "a.base_revision_id=? AND a.kind='editable_region' AND g.status='active' AND "
    'g.generation=1 AND a.start<=? AND a.end>=? ORDER BY a.created_at DESC,a.id DESC'
)
_AUTHORITY_INSERT_SQL = (
    'INSERT INTO improvement_candidate_authorities (id,brain_id,context_id,target_id,'
    'base_revision_id,base_hash,base_generation,context_generation,kind,start,end,before_hash,'
    'after_hash,candidate_id,source_authority_hash,actor,created_at) '
    'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)'
)
_AUTHORITY_GRANT_SQL = (
    "INSERT INTO improvement_candidate_authority_grants VALUES(?,?,1,'active',NULL)"
)
_CANDIDATE_SLOTS_SQL = (
    'SELECT target_id,base_revision_id,ordinal FROM improvement_skill_candidates WHERE '
    'brain_id=? AND experiment_id=? ORDER BY ordinal'
)
_CANDIDATE_INSERT_SQL = (
    'INSERT INTO improvement_skill_candidates (id,brain_id,context_id,experiment_id,target_id,'
    'base_revision_id,base_hash,base_generation,ordinal,content_hash,byte_size,patch_hash,'
    'provenance_hash,authority_id,authority_generation,semantic_status,owner_event_key,'
    'created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)'
)


def _generation(value):
    if type(value) is not int or not 1 <= value < 2**63:
        raise ValueError('invalid_candidate_generation')


def _expected_manifest(target):
    """The manifest a live, enabled, assistant-independent skill baseline must have."""
    wanted = {field: target[field] for field in _MANIFEST_FIELDS}
    wanted.update(enabled=True, agent_key='')
    return wanted


def _owner_event_name(brain_id, event_key):
    return 'candidate-owner-' + IM._hash([brain_id, event_key])


def _bounds(row):
    """The editable span an authority row grants, in the shape validate_body_patch expects."""
    return {'start': row['start'], 'end': row['end'], 'before_hash': row['before_hash']}


def _reject_sensitive(patch, validated):
    # The patch is checked first: an unchanged patch is the only case where the content is decoded.
    if redact(patch) != patch:
        raise ValueError('candidate_sensitive_content')
    text = validated['content'].decode('utf-8')
    if redact(text) != text:
        raise ValueError('candidate_sensitive_content')


def _base_is_current(target, revision, generations, target_id, base_revision_id, before_hash):
    """Whether the target is still a live user skill whose current revision is the given base."""
    if target['kind'] != 'skill' or target['status'] != 'live':
        return False
    if target['ownership'] not in ('user_protected', 'user_managed'):
        return False
    if generations.get(target_id) != target['generation']:
        return False
    if target['current_revision_id'] != base_revision_id or revision is None:
        return False
    if revision['target_id'] != target_id or revision['content_hash'] != target['source_hash']:
        return False
    return before_hash is None or target['source_hash'] == before_hash


def _trial_supports(db, brain_id, context, trial_id):
    """Whether a completed tuning trial of this very context can be cited as evidence."""
    row = db.execute(
        'SELECT * FROM improvement_trials WHERE brain_id=? AND id=?', (brain_id, trial_id)
    ).fetchone()
    if row is None or row['status'] != 'completed':
        return False
    request = json.loads(row['request_json'])
    pins = request['pins']
    if IM._hash(request) != row['request_hash'] or not row['attempt']:
        return False
    if pins['experiment_id'] != context['experiment_id']:
        return False
    for key in ('scope_hash', 'grant_hash', 'engine_config_hash', 'policy_version'):
        if pins[key] != context[key]:
            return False
    case = db.execute(
        'SELECT split FROM improvement_cases WHERE brain_id=? AND case_set_id=? AND id=?',
        (brain_id, request['case_set_id'], request['case_id']),
    ).fetchone()
    if case is None or case['split'] != 'tuning':
        return False
    from improvement_trial_associations import _association

    link = _association(db, brain_id, request['case_set_id'])
    if link is None or link['context_id'] != context['id']:
        return False
    if (
        link['grant_hash'] != context['grant_hash']
        or link['manifest_hash'] != pins['case_set_hash']
    ):
        return False
    attempt = db.execute(
        'SELECT result_json FROM improvement_trial_attempts '
        'WHERE trial_id=? AND brain_id=? AND attempt=?',
        (row['id'], brain_id, row['attempt']),
    ).fetchone()
    return attempt is not None and bool(attempt[0])


class SkillCandidates:
    def __init__(self, assets, *, pack_state_dir):
        self.records = CandidateRecords(assets)
        self.assets = assets
        self.store = assets.store
        self.blobs = assets.blobs
        self.pack_state_dir = Path(pack_state_dir).absolute()

    # ---- transaction shapes -------------------------------------------------------------------

    def _look_first(self, brain_id, event_key, operation, payload, prepare):
        """Read phase on a throwaway transaction: an earlier answer to this event wins, otherwise
        `prepare(db)` gathers what the slow I/O step needs. Returns (replayed, value)."""
        with closing(self.store._conn()) as db:
            db.execute('BEGIN')
            earlier = self.assets._replay(db, brain_id, event_key, operation, payload)
            if earlier is not None:
                return True, earlier
            return False, prepare(db)

    def _write(self, principal, event_key, operation, payload, work):
        """Write phase: replay once more inside the writer, then `work(db)` and record it."""
        with self.store._Tx(self.store) as db:
            earlier = self.assets._replay(db, _brain(principal), event_key, operation, payload)
            if earlier is not None:
                return earlier
            result = work(db)
            self.assets._event(db, principal, event_key, operation, payload, result)
            return result

    # ---- scope checks -------------------------------------------------------------------------

    @staticmethod
    def _edit_open(db, brain_id, experiment_id):
        # Stores from the released schema4 have no experiments table and still accept edits;
        # where the table exists, a sealed or finished experiment fences off every new write.
        if not db.execute(_EXPERIMENTS_TABLE_SQL).fetchone():
            return
        row = db.execute(_EXPERIMENT_SEAL_SQL, (experiment_id, brain_id)).fetchone()
        if row is not None and (row['sealed'] or row['phase'] in _CLOSED_PHASES):
            raise IM.ConflictError('experiment_sealed')

    def _state(
        self,
        db,
        principal,
        experiment_id,
        target_id,
        base_revision_id,
        before_hash=None,
        *,
        _private_read=False,
    ):
        brain_id = _brain(principal)
        context = HostContextRecords._row(db, brain_id, experiment_id)
        grant = HostContextRecords._grant(db, context)
        policy = self.assets._policy(db, brain_id)
        # A private review may still read after the owner turned improvement off or changed policy.
        if not _private_read and policy['mode'] == 'off':
            raise PermissionError('improvement_disabled')
        if grant['status'] != 'active':
            raise PermissionError('trial_source_grant_revoked')
        if not _private_read and policy['version'] != context['policy_version']:
            raise IM.ConflictError('candidate_context_changed')
        target = self.assets._target(db, brain_id, target_id)
        generations = json.loads(context['target_generations_json'])
        revision = db.execute(
            'SELECT * FROM improvement_revisions WHERE id=? AND brain_id=?',
            (base_revision_id, brain_id),
        ).fetchone()
        if not _base_is_current(
            target, revision, generations, target_id, base_revision_id, before_hash
        ):
            raise IM.ConflictError('candidate_base_changed')
        manifest = json.loads(revision['manifest_json'])
        if IM._hash(manifest) != revision['manifest_hash']:
            raise AssetUnavailable('candidate_baseline_unavailable')
        if manifest != _expected_manifest(target):
            raise IM.ConflictError('candidate_base_changed')
        return {
            'context': dict(context),
            'grant': dict(grant),
            'policy': policy,
            'target': dict(target),
        }

    def observe(self, principal, target):
        """Look at the exact source on disk; the caller has already resolved its database scope."""
        root = _root(principal)
        ref = target['canonical_ref']
        usable = (
            type(ref) is str
            and IM._SOURCE.fullmatch(ref)
            and ref.startswith('skills/')
            and target['brain_id'] == _brain(principal)
        )
        if not usable:
            raise PermissionError('candidate_source_unavailable')
        permissions_before = _authority(root, ref)
        source, raw = IA.capture_source(
            root, 'skill', ref.split('/')[1], pack_state_dir=self.pack_state_dir
        )
        described = asdict(source)
        if described != _expected_manifest(target):
            raise IM.ConflictError('candidate_source_changed')
        if self.blobs.read(_brain(principal), target['source_hash']) != raw:
            raise AssetUnavailable('candidate_baseline_unavailable')
        # The root or the permissions moving while we read means the observation is worthless.
        if _root(principal) != root or _authority(root, ref) != permissions_before:
            raise IM.ConflictError('candidate_source_authority_changed')
        fingerprint = IM._hash({'source': described, 'authority': permissions_before})
        return {'source': described, 'source_authority_hash': fingerprint}, raw

    def _guard(self, db, principal, state, observed):
        """Fail unless both the stored scope and the file on disk are still what was seen earlier."""
        target = state['target']
        again = self._state(
            db,
            principal,
            state['context']['experiment_id'],
            target['id'],
            target['current_revision_id'],
            target['source_hash'],
        )
        if again != state or self.observe(principal, again['target'])[0] != observed:
            raise IM.ConflictError('candidate_authority_changed')

    # ---- reading a stored proposal back --------------------------------------------------------

    def read_proposal(self, db, principal, candidate, state, observed, base_raw):
        """Check the immutable authoring evidence before a private review or a new edit grant."""
        from cryptography.fernet import InvalidToken

        brain_id = _brain(principal)
        try:
            return self._verified_proposal(
                db, brain_id, principal, candidate, state, observed, base_raw
            )
        except (IM.ConflictError, PermissionError):
            raise
        except (
            InvalidToken,
            ValueError,
            TypeError,
            KeyError,
            UnicodeError,
            RecursionError,
        ) as error:
            raise AssetUnavailable('candidate_provenance_unavailable') from error

    def _verified_proposal(self, db, brain_id, principal, candidate, state, observed, base_raw):
        provenance = json.loads(self.blobs.read(brain_id, candidate['provenance_hash']))
        patch = json.loads(self.blobs.read(brain_id, candidate['patch_hash']))
        after = self.blobs.read(brain_id, candidate['content_hash'])
        composed = candidate['ordinal'] == _COMPOSED_ORDINAL
        IC._fields(provenance, _PROVENANCE_FIELDS | ({'composition_id'} if composed else set()))
        self._match_provenance(brain_id, candidate, provenance, patch, after, composed)
        if provenance['source_authority_hash'] != observed['source_authority_hash']:
            raise IM.ConflictError('candidate_source_authority_changed')
        if provenance['context_generation'] != state['grant']['generation']:
            raise IM.ConflictError('candidate_source_authority_changed')
        region = None
        if candidate['authority_id'] is not None:
            region = self._granted_region(db, brain_id, candidate, provenance)
        checked = validate_body_patch(base_raw, patch, region)
        mismatch = (
            checked['content'] != after
            or checked['content_hash'] != candidate['content_hash']
            or checked['patch_hash'] != candidate['patch_hash']
            or checked['reference_inventory'] != provenance['reference_inventory']
            or patch['target_id'] != candidate['target_id']
            or patch['base_revision_id'] != candidate['base_revision_id']
        )
        if mismatch:
            raise AssetUnavailable('candidate_provenance_mismatch')
        if composed:
            from improvement_compose_candidates import read_provenance

            read_provenance(self, db, principal, candidate, provenance, patch, after)
        else:
            self._match_owner_request(db, brain_id, candidate, provenance)
        return {'before': base_raw, 'after': after, 'patch': patch, 'provenance': provenance}

    @staticmethod
    def _match_provenance(brain_id, candidate, provenance, patch, after, composed):
        recorded = {
            'context_id': candidate['context_id'],
            'experiment_id': candidate['experiment_id'],
            'target_id': candidate['target_id'],
            'base_revision_id': candidate['base_revision_id'],
            'before_hash': candidate['base_hash'],
            'after_hash': candidate['content_hash'],
            'patch_hash': candidate['patch_hash'],
            'ordinal': candidate['ordinal'],
            'authority_id': candidate['authority_id'],
            'authority_generation': candidate['authority_generation'],
            'semantic_status': 'unreviewed',
            'dependency_status': 'unresolved',
            'owner_request_event': (
                None if composed else _owner_event_name(brain_id, candidate['owner_event_key'])
            ),
        }
        version = provenance['version']
        broken = (
            type(version) is not int
            or version != (2 if composed else 1)
            or any(provenance[field] != value for field, value in recorded.items())
            or len(after) != candidate['byte_size']
            or provenance['evidence_refs'] != patch['evidence_refs']
        )
        if broken:
            raise AssetUnavailable('candidate_provenance_mismatch')

    def _granted_region(self, db, brain_id, candidate, provenance):
        grant = self.records._authority(db, brain_id, candidate['authority_id'])
        consistent = (
            grant['source_authority_hash'] == provenance['source_authority_hash']
            and grant['context_id'] == candidate['context_id']
            and grant['target_id'] == candidate['target_id']
            and grant['kind'] == 'editable_region'
            and grant['base_revision_id'] == candidate['base_revision_id']
        )
        if not consistent:
            raise AssetUnavailable('candidate_provenance_mismatch')
        return _bounds(grant)

    @staticmethod
    def _match_owner_request(db, brain_id, candidate, provenance):
        found = db.execute(
            _OWNER_REQUEST_SQL, (brain_id, provenance['owner_request_event'])
        ).fetchone()
        if found is None:
            raise AssetUnavailable('candidate_provenance_mismatch')
        request = json.loads(found[0])
        wanted = {
            'context_id': candidate['context_id'],
            'experiment_id': candidate['experiment_id'],
            'target_id': candidate['target_id'],
            'patch_hash': candidate['patch_hash'],
            'candidate_id': candidate['id'],
        }
        for field, value in wanted.items():
            if request.get(field) != value:
                raise AssetUnavailable('candidate_provenance_mismatch')

    # ---- evidence and edit authorities ---------------------------------------------------------

    @staticmethod
    def _evidence(db, brain_id, context, refs):
        cited = []
        for ref in refs:
            if ref['kind'] == 'owner_request':
                found = db.execute(_OWNER_REQUEST_SQL, (brain_id, ref['id'])).fetchone()
                supported = found is not None and (
                    json.loads(found[0]).get('context_id') == context['id']
                )
            else:
                supported = _trial_supports(db, brain_id, context, ref['id'])
            if not supported:
                raise PermissionError('candidate_evidence_unavailable')
            cited.append(dict(ref))
        return cited

    def _insert_authority(
        self, db, principal, state, observed, *, kind, start=None, end=None, candidate=None
    ):
        target = state['target']
        brain_id = _brain(principal)
        authority_id = 'ica_' + secrets.token_hex(12)
        after_hash = candidate_id = None
        if candidate is not None:
            after_hash, candidate_id = candidate['content_hash'], candidate['id']
        db.execute(
            _AUTHORITY_INSERT_SQL,
            (
                authority_id,
                brain_id,
                state['context']['id'],
                target['id'],
                target['current_revision_id'],
                target['source_hash'],
                target['generation'],
                state['grant']['generation'],
                kind,
                start,
                end,
                target['source_hash'],
                after_hash,
                candidate_id,
                observed['source_authority_hash'],
                principal.by,
                time.time(),
            ),
        )
        db.execute(_AUTHORITY_GRANT_SQL, (authority_id, brain_id))
        stored = self.records._authority(db, brain_id, authority_id)
        return self.records._authority_public(stored)

    def _region(self, db, brain_id, state, observed, patch):
        """The newest active editable region covering the patch, if any. A covering region granted
        against a different observation or context generation is a conflict, not a miss."""
        covering = db.execute(
            _ACTIVE_REGIONS_SQL,
            (
                brain_id,
                state['context']['id'],
                state['target']['id'],
                patch['base_revision_id'],
                patch['start'],
                patch['end'],
            ),
        ).fetchall()
        for row in covering:
            same_view = row['source_authority_hash'] == observed['source_authority_hash']
            if same_view and row['context_generation'] == state['grant']['generation']:
                return row
        if covering:
            raise IM.ConflictError('candidate_edit_authority_changed')
        return None

    # ---- owner operations ----------------------------------------------------------------------

    def declare_region(
        self,
        principal,
        experiment_id,
        base_revision_id,
        start,
        end,
        *,
        expected_target_generation,
        event_key,
    ):
        brain_id = _brain(principal)
        identifier(experiment_id)
        identifier(base_revision_id)
        _generation(expected_target_generation)
        spans = type(start) is int and type(end) is int
        if not spans or not 0 <= start <= end <= _MAX_REGION_END:
            raise ValueError('invalid_candidate_region')
        if IM._schema_version(self.store) < 3:
            raise PermissionError('trial_context_unavailable')
        operation = 'candidate_region_declare'
        payload = {
            'experiment_id': experiment_id,
            'base_revision_id': base_revision_id,
            'start': start,
            'end': end,
            'expected_target_generation': expected_target_generation,
        }

        def prepare(db):
            self._edit_open(db, brain_id, experiment_id)
            revision = IC.CaseStore._row(db, 'improvement_revisions', brain_id, base_revision_id)
            return self._state(
                db, principal, experiment_id, revision['target_id'], base_revision_id
            )

        replayed, state = self._look_first(brain_id, event_key, operation, payload, prepare)
        if replayed:
            return state
        if state['target']['generation'] != expected_target_generation:
            raise IM.ConflictError('candidate_base_changed')
        observed, raw = self.observe(principal, state['target'])
        layout = body_layout(raw)
        _boundary(raw, start)
        _boundary(raw, end)
        if start < layout['editable_start']:
            raise ValueError('candidate_protected_region')
        IM.ensure(self.store)

        def work(db):
            self._edit_open(db, brain_id, experiment_id)
            self._guard(db, principal, state, observed)
            return self._insert_authority(
                db, principal, state, observed, kind='editable_region', start=start, end=end
            )

        return self._write(principal, event_key, operation, payload, work)

    def stage(self, principal, experiment_id, patch, *, event_key):
        brain_id = _brain(principal)
        identifier(experiment_id)
        patch = IC._frozen(patch)
        if type(patch) is not dict:
            raise ValueError('invalid_candidate_patch')
        identifier(patch.get('target_id'))
        identifier(patch.get('base_revision_id'))
        if IM._schema_version(self.store) < 3:
            raise PermissionError('trial_context_unavailable')
        payload = {'experiment_id': experiment_id, 'patch_hash': IM._hash(patch)}

        def prepare(db):
            self._edit_open(db, brain_id, experiment_id)
            return self._state(
                db,
                principal,
                experiment_id,
                patch['target_id'],
                patch['base_revision_id'],
                patch.get('before_hash'),
            )

        replayed, state = self._look_first(
            brain_id, event_key, 'skill_candidate_stage', payload, prepare
        )
        if replayed:
            return state
        observed, raw = self.observe(principal, state['target'])
        _reject_sensitive(patch, validate_body_patch(raw, patch, None))
        IM.ensure(self.store)
        with self.store._Tx(self.store) as db:
            return self._stage_in(
                db,
                principal,
                experiment_id,
                patch,
                event_key=event_key,
                state=state,
                observed=observed,
                raw=raw,
            )

    def _stage_in(self, db, principal, experiment_id, patch, *, event_key, state, observed, raw):
        """The real staging step, run inside the caller's writer so a batch can roll back whole."""
        IC.CaseStore(self.assets)._own_transaction(db)
        brain_id = _brain(principal)
        target, context = state['target'], state['context']
        out_of_scope = (
            context['experiment_id'] != experiment_id
            or target['id'] != patch['target_id']
            or target['current_revision_id'] != patch['base_revision_id']
            or target['source_hash'] != patch['before_hash']
        )
        if out_of_scope:
            raise IM.ConflictError('candidate_stage_scope_changed')
        payload = {'experiment_id': experiment_id, 'patch_hash': IM._hash(patch)}
        checked = validate_body_patch(raw, patch, None)
        _reject_sensitive(patch, checked)
        earlier = self.assets._replay(db, brain_id, event_key, 'skill_candidate_stage', payload)
        if earlier is not None:
            return earlier
        self._edit_open(db, brain_id, experiment_id)
        self._guard(db, principal, state, observed)
        taken = db.execute(_CANDIDATE_SLOTS_SQL, (brain_id, experiment_id)).fetchall()
        if len(taken) >= _MAX_SLOTS:
            raise IM.ConflictError('candidate_slots_full')
        # Both owner slots must edit the same component from the same base revision.
        for row in taken:
            if (
                row['target_id'] != patch['target_id']
                or row['base_revision_id'] != patch['base_revision_id']
            ):
                raise IM.ConflictError('candidate_primary_component_changed')
        ordinal = len(taken) + 1
        region = self._region(db, brain_id, state, observed, patch)
        if region is not None:
            checked = validate_body_patch(raw, patch, _bounds(region))
        evidence = self._evidence(db, brain_id, context, patch['evidence_refs'])
        owner_key = _owner_event_name(brain_id, event_key)
        region_id = region['id'] if region is not None else None
        region_generation = 1 if region is not None else None
        provenance = {
            'version': 1,
            'context_id': context['id'],
            'experiment_id': experiment_id,
            'target_id': patch['target_id'],
            'base_revision_id': patch['base_revision_id'],
            'before_hash': patch['before_hash'],
            'after_hash': checked['content_hash'],
            'patch_hash': checked['patch_hash'],
            'ordinal': ordinal,
            'source_authority_hash': observed['source_authority_hash'],
            'context_generation': state['grant']['generation'],
            'authority_id': region_id,
            'authority_generation': region_generation,
            'owner_request_event': owner_key,
            'evidence_refs': evidence,
            'semantic_status': 'unreviewed',
            'reference_inventory': checked['reference_inventory'],
            'dependency_status': 'unresolved',
        }
        content_hash = self.blobs.write(brain_id, checked['content'])
        patch_hash = self.blobs.write(brain_id, IM._json(patch).encode('utf-8'))
        provenance_hash = self.blobs.write(brain_id, IM._json(provenance).encode('utf-8'))
        if content_hash != checked['content_hash'] or patch_hash != checked['patch_hash']:
            raise AssetUnavailable('candidate_publication_mismatch')
        # Publication was slow: confirm the scope, the evidence and the region all still hold.
        self._guard(db, principal, state, observed)
        self._evidence(db, brain_id, context, patch['evidence_refs'])
        if region is not None:
            still = self._region(db, brain_id, state, observed, patch)
            if still is None or dict(still) != dict(region):
                raise IM.ConflictError('candidate_edit_authority_changed')
        candidate_id = 'isc_' + secrets.token_hex(12)
        db.execute(
            _CANDIDATE_INSERT_SQL,
            (
                candidate_id,
                brain_id,
                context['id'],
                experiment_id,
                patch['target_id'],
                patch['base_revision_id'],
                patch['before_hash'],
                target['generation'],
                ordinal,
                content_hash,
                checked['byte_size'],
                patch_hash,
                provenance_hash,
                region_id,
                region_generation,
                'unreviewed',
                event_key,
                time.time(),
            ),
        )
        request = {
            'context_id': context['id'],
            'experiment_id': experiment_id,
            'target_id': patch['target_id'],
            'patch_hash': patch_hash,
            'candidate_id': candidate_id,
        }
        self.assets._event(
            db, principal, owner_key, 'skill_candidate_owner_request', payload, request
        )
        staged = self.records._public(db, self.records._row(db, brain_id, candidate_id))
        self.assets._event(db, principal, event_key, 'skill_candidate_stage', payload, staged)
        return staged

    def authorize_diff(
        self, principal, candidate_id, *, expected_generation, before_hash, after_hash, event_key
    ):
        brain_id = _brain(principal)
        identifier(candidate_id)
        _generation(expected_generation)
        IC._digest(before_hash)
        IC._digest(after_hash)
        if IM._schema_version(self.store) < 4:
            raise PermissionError('candidate_unavailable')
        operation = 'candidate_diff_authorize'
        payload = {
            'candidate_id': candidate_id,
            'expected_generation': expected_generation,
            'before_hash': before_hash,
            'after_hash': after_hash,
        }

        def prepare(db):
            found = self.records._row(db, brain_id, candidate_id)
            self._edit_open(db, brain_id, found['experiment_id'])
            if found['base_hash'] != before_hash or found['content_hash'] != after_hash:
                raise IM.ConflictError('candidate_diff_changed')
            scope = self._state(
                db,
                principal,
                found['experiment_id'],
                found['target_id'],
                found['base_revision_id'],
                before_hash,
            )
            return found, scope

        replayed, prepared = self._look_first(brain_id, event_key, operation, payload, prepare)
        if replayed:
            return prepared
        candidate, state = prepared
        if state['target']['generation'] != expected_generation:
            raise IM.ConflictError('candidate_base_changed')
        observed, base_raw = self.observe(principal, state['target'])
        with closing(self.store._conn()) as db:
            self.read_proposal(db, principal, candidate, state, observed, base_raw)

        def work(db):
            self._edit_open(db, brain_id, candidate['experiment_id'])
            self._guard(db, principal, state, observed)
            self.read_proposal(db, principal, candidate, state, observed, base_raw)
            self._guard(db, principal, state, observed)
            return self._insert_authority(
                db, principal, state, observed, kind='exact_diff', candidate=candidate
            )

        return self._write(principal, event_key, operation, payload, work)
