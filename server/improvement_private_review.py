"""Owner-only exact review of a candidate or a trial artifact, checked against current source
authority and kept apart from status.

Nothing here builds a model, native authentication, an ambient prompt builder or a source
capture Host. Stored artifacts are treated as data: a read never accepts a product or a grant.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import closing, contextmanager

import improvement_cases as IC
import improvement_store as IM
from improvement_blobs import MAX_ASSET_BYTES, AssetUnavailable
from improvement_candidate_records import CandidateRecords, identifier
from improvement_skill_candidates import SkillCandidates
from improvement_skill_patch import body_layout
from improvement_trial_associations import _association
from improvement_trial_file_sources import BrainFileFixtures
from improvement_trial_host import TARGET_FIELDS
from improvement_trial_products import TrialProducts
from improvement_trial_records import HostContextRecords, _brain
from improvement_trial_sources import _manifest, authorize_case, validate_inventory
from improvement_trials import TrialStore, _request

MAX_PRIVATE_REVIEW_BYTES = MAX_ASSET_BYTES * 8

_AUTHORITY_CHANGED = 'private_review_authority_changed'
_BLOB_UNAVAILABLE = 'private_review_blob_unavailable'
_ARTIFACT_CHANGED = 'private_review_artifact_changed'
_TARGET_CHANGED = 'private_review_target_changed'
# Context pins a trial request must still share with its experiment context.
_CONTEXT_PINS = ('scope_hash', 'grant_hash', 'engine_config_hash', 'policy_version')
# Snapshot manifest fields shown next to each fixture.
_FIXTURE_FACTS = ('source_ref', 'source_version', 'timezone', 'data_period', 'cutoff', 'schema')
# Patch fields shown as written by the proposer.
_PATCH_NOTES = ('hypothesis', 'failure_signature', 'expected_behavior', 'possible_regressions')
_ARTIFACT_SQL = (
    'SELECT * FROM improvement_trial_artifacts WHERE trial_id=? AND brain_id=? AND attempt=?'
)


def _text(raw: bytes) -> str:
    """`raw` as UTF-8 text; anything else is refused rather than shown garbled."""
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError as failure:
        raise AssetUnavailable('private_review_utf8_required') from failure


def _exact(raw: bytes) -> dict:
    """The bytes as text, with their SHA-256 and size, so the reader sees exactly what is stored."""
    shown = _text(raw)
    return {'text': shown, 'hash': hashlib.sha256(raw).hexdigest(), 'byte_size': len(raw)}


def _ensure(ok, error):
    """Raise `error` unless `ok`."""
    if not ok:
        raise error


def _changed():
    return IM.ConflictError(_AUTHORITY_CHANGED)


class PrivateReview:
    def __init__(self, assets, *, pack_state_dir, fixture_observer=None):
        self.records = CandidateRecords(assets)
        self.assets = assets
        self.store = assets.store
        self.blobs = assets.blobs
        self.skills = SkillCandidates(assets, pack_state_dir=pack_state_dir)
        observer = fixture_observer
        self.fixtures = BrainFileFixtures() if observer is None else observer
        _ensure(
            type(self.fixtures) is BrainFileFixtures,
            TypeError('concrete_private_review_fixtures_required'),
        )

    @contextmanager
    def _reading(self):
        """A store connection inside one read transaction, closed afterwards."""
        with closing(self.store._conn()) as db:
            db.execute('BEGIN')
            yield db

    # ----- skill baseline -----

    def baseline(self, owner, experiment_id, target_id):
        brain = _brain(owner)
        for name in (experiment_id, target_id):
            identifier(name)

        def authority(db):
            current = self.assets._target(db, brain, target_id)
            return self.skills._state(
                db,
                owner,
                experiment_id,
                target_id,
                current['current_revision_id'],
                _private_read=True,
            )

        with self._reading() as db:
            first = authority(db)
        seen, raw = self.skills.observe(owner, first['target'])
        editable_start = body_layout(raw)['editable_start']
        _ensure(self.skills.observe(owner, first['target'])[0] == seen, _changed())
        with self._reading() as db:
            _ensure(authority(db) == first, _changed())
        skill = first['target']
        return {
            'target_id': target_id,
            'base_revision_id': skill['current_revision_id'],
            'base_generation': skill['generation'],
            'baseline': _exact(raw),
            'editable_start': editable_start,
        }

    # ----- candidate -----

    def _candidate_state(self, db, owner, candidate_id):
        record = self.records._row(db, _brain(owner), candidate_id)
        # Policy governs new improvement work. It neither erases an existing read grant nor
        # creates one: the active context, the exact source and the original native permission
        # pins are all still required here.
        authority = self.skills._state(
            db,
            owner,
            record['experiment_id'],
            record['target_id'],
            record['base_revision_id'],
            record['base_hash'],
            _private_read=True,
        )
        return record, authority

    def _same_candidate(self, db, owner, candidate_id, record, authority):
        """Re-read the candidate; its row and authority must equal the first read."""
        again, again_authority = self._candidate_state(db, owner, candidate_id)
        _ensure(dict(again) == dict(record) and again_authority == authority, _changed())
        return again

    def candidate(self, owner, candidate_id):
        _brain(owner)
        identifier(candidate_id)
        _ensure(IM._schema_version(self.store) >= 4, PermissionError('candidate_unavailable'))
        from cryptography import fernet

        try:
            with self._reading() as db:
                record, authority = self._candidate_state(db, owner, candidate_id)
            seen, before = self.skills.observe(owner, authority['target'])
            with self._reading() as db:
                self._same_candidate(db, owner, candidate_id, record, authority)
                proposal = self.skills.read_proposal(db, owner, record, authority, seen, before)
            _ensure(self.skills.observe(owner, authority['target'])[0] == seen, _changed())
            with self._reading() as db:
                latest = self._same_candidate(db, owner, candidate_id, record, authority)
                metadata = self.records._public(db, latest)
            change = proposal['patch']
            review = {
                'candidate_id': candidate_id,
                'before': _exact(proposal['before']),
                'after': _exact(proposal['after']),
                'region': {'start': change['start'], 'end': change['end']},
                'semantic_status': 'unreviewed',
            }
            review.update((note, change[note]) for note in _PATCH_NOTES)
            review['evidence_refs'] = proposal['provenance']['evidence_refs']
            review['metadata'] = metadata
            return review
        except fernet.InvalidToken as error:
            raise AssetUnavailable(_BLOB_UNAVAILABLE) from error

    # ----- trial artifact -----

    def _check_lineage(self, db, brain, request, trial_id):
        """Version 2 and 3 requests carry a stored lineage that must still load and link."""
        version = request.get('version')
        if version == 3:
            from improvement_preparation_lineage import load_preparation_lineage as load
        elif version == 2:
            from improvement_experiment_lineage import load_lineage as load
        else:
            return
        load(
            db,
            brain,
            request,
            blobs=self.blobs,
            current=False,
            require_link=True,
            trial_id=trial_id,
        )

    @staticmethod
    def _context_and_grant(db, brain, request):
        context = HostContextRecords._row(db, brain, request['pins']['experiment_id'])
        grant = HostContextRecords._grant(db, context)
        _ensure(grant['status'] == 'active', PermissionError('trial_source_grant_revoked'))
        pins = request['pins']
        matches = (
            all(pins[key] == context[key] for key in _CONTEXT_PINS)
            and request['baseline_context_hash'] == context['context_hash']
            and request['target_generations'] == json.loads(context['target_generations_json'])
        )
        _ensure(matches, IM.ConflictError('private_review_context_changed'))
        return context, grant

    @staticmethod
    def _linked_association(db, brain, request, context):
        link = _association(db, brain, request['case_set_id'])
        unlinked = link is None or any(
            link[field] != wanted
            for field, wanted in (
                ('context_id', context['id']),
                ('experiment_id', context['experiment_id']),
                ('grant_hash', context['grant_hash']),
                ('contract_hash', request['pins']['contract_hash']),
                ('manifest_hash', request['pins']['case_set_hash']),
            )
        )
        _ensure(not unlinked, PermissionError('private_review_case_unassociated'))
        return link

    @staticmethod
    def _contract(db, brain, link):
        stored = IC.CaseStore._row(db, 'improvement_contracts', brain, link['contract_id'])
        value = json.loads(stored['contract_json'])
        intact = (
            stored['manifest_hash'] == link['contract_hash']
            and IM._hash(value) == stored['manifest_hash']
        )
        _ensure(intact, AssetUnavailable('private_review_contract_changed'))
        return value

    @staticmethod
    def _check_qualification(db, brain, request, case):
        """A qualification case is readable only after its qualification claim was consumed."""
        if case['split'] != 'qualification':
            return
        claim = IC.CaseStore._row(
            db, 'improvement_qualification', brain, request.get('qualification_id')
        )
        usable = (
            claim['status'] == 'consumed'
            and claim['pins_hash'] == IM._hash(request['pins'])
            and claim['case_set_id'] == request['case_set_id']
        )
        _ensure(usable, PermissionError('private_review_qualification_unavailable'))

    def _live_targets(self, db, brain, request):
        found = []
        for wanted_id, wanted_generation in sorted(request['target_generations'].items()):
            skill = self.assets._target(db, brain, wanted_id)
            live = (
                skill['kind'] == 'skill'
                and skill['status'] == 'live'
                and skill['generation'] == wanted_generation
            )
            _ensure(live, IM.ConflictError(_TARGET_CHANGED))
            found.append(dict(skill))
        return found

    @staticmethod
    def _snapshot(db, brain, snapshot_id):
        """One case snapshot row, after checking its manifest still parses."""
        stored = IC.CaseStore._row(db, 'improvement_snapshots', brain, snapshot_id)
        _manifest(stored)
        return dict(stored)

    def _artifact_state(self, db, owner, trial_id, attempt):
        brain = _brain(owner)
        trial_row = TrialStore._row(db, brain, trial_id)
        request = _request(json.loads(trial_row['request_json']))
        _ensure(
            IM._hash(request) == trial_row['request_hash'],
            AssetUnavailable('private_review_trial_changed'),
        )
        self._check_lineage(db, brain, request, trial_id)
        context, grant = self._context_and_grant(db, brain, request)
        link = self._linked_association(db, brain, request, context)
        contract = self._contract(db, brain, link)
        case = IC.CaseStore._case(None, db, brain, request['case_set_id'], request['case_id'])
        self._check_qualification(db, brain, request, case)
        product = db.execute(_ARTIFACT_SQL, (trial_id, brain, attempt)).fetchone()
        _ensure(product is not None, PermissionError('trial_product_unavailable'))
        _ensure(product['path'] == contract['output']['path'], AssetUnavailable(_ARTIFACT_CHANGED))
        snapshots = [self._snapshot(db, brain, ident) for ident in case['snapshot_ids']]
        targets = self._live_targets(db, brain, request)
        return {
            'trial_id': trial_id,
            'request_hash': trial_row['request_hash'],
            'request': request,
            'context': dict(context),
            'grant': dict(grant),
            'association': link,
            'contract': contract,
            'case': case,
            'artifact': dict(product),
            'snapshots': snapshots,
            'targets': targets,
        }

    def _source_observation(self, owner, state, decoded):
        """Observe the case fixtures and target skills now; the answer must not drift."""
        source_refs = {json.loads(row['manifest_json'])['source_ref'] for row in state['snapshots']}
        wanted = [
            entry for entry in decoded['fixture_inventory'] if entry['source_ref'] in source_refs
        ]
        frozen = validate_inventory(wanted)
        _ensure(
            {entry['source_ref'] for entry in frozen} == source_refs,
            PermissionError('private_review_fixture_unavailable'),
        )
        self.fixtures(owner, sorted(source_refs), frozen_inventory=frozen)
        current = [{field: row[field] for field in TARGET_FIELDS} for row in state['targets']]
        bound = sorted(decoded['targets'], key=lambda row: row['id'])
        _ensure(current == bound, IM.ConflictError(_TARGET_CHANGED))
        return {row['id']: self.skills.observe(owner, row)[0] for row in state['targets']}

    def _fixture_facts(self, brain, state, artifact_bytes):
        """Every fixture of the case as exact text, within the private review byte budget."""
        facts = []
        total = artifact_bytes
        for row in state['snapshots']:
            described = json.loads(row['manifest_json'])
            body = self.blobs.read(brain, row['fixture_hash'])
            total += len(body)
            _ensure(total <= MAX_PRIVATE_REVIEW_BYTES, AssetUnavailable('private_review_too_large'))
            fact = {field: described[field] for field in _FIXTURE_FACTS}
            fact['fixture_hash'] = row['fixture_hash']
            fact['byte_size'] = len(body)
            fact['text'] = _text(body)
            facts.append(fact)
        return facts

    def artifact(self, owner, trial_id, attempt):
        brain = _brain(owner)
        identifier(trial_id)
        valid_attempt = type(attempt) is int and 1 <= attempt < 2**63
        _ensure(valid_attempt, ValueError('invalid_trial_attempt'))
        _ensure(IM._schema_version(self.store) >= 3, PermissionError('trial_product_unavailable'))
        from cryptography import fernet

        try:
            with self._reading() as db:
                state = self._artifact_state(db, owner, trial_id, attempt)
                decoded = HostContextRecords(self.assets)._decode(state['context'])
                authorize_case(
                    db,
                    brain,
                    state['request'],
                    decoded['fixture_inventory'],
                    blobs=self.blobs,
                    baseline_content=decoded['capture']['baseline_context']['content'],
                )
            seen = self._source_observation(owner, state, decoded)
            # The existing exact reader of encrypted products, with its own hash and size checks.
            product_bytes = TrialProducts(TrialStore(self.assets)).artifact(
                owner, trial_id, attempt
            )
            stored = state['artifact']
            same_bytes = (
                hashlib.sha256(product_bytes).hexdigest() == stored['content_hash']
                and len(product_bytes) == stored['byte_size']
            )
            _ensure(same_bytes, AssetUnavailable(_ARTIFACT_CHANGED))
            facts = self._fixture_facts(brain, state, len(product_bytes))
            _ensure(self._source_observation(owner, state, decoded) == seen, _changed())
            with self._reading() as db:
                again = self._artifact_state(db, owner, trial_id, attempt)
                _ensure(again == state, _changed())
            return {
                'trial_id': trial_id,
                'attempt': attempt,
                'artifact': _exact(product_bytes),
                'task': state['case']['task'],
                'contract': IC.public_contract(state['contract']),
                'fixtures': facts,
            }
        except fernet.InvalidToken as error:
            raise AssetUnavailable(_BLOB_UNAVAILABLE) from error
