"""Baseline and candidate views derived from the host, published atomically in the shared store."""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import time
from contextlib import closing

import improvement_comparison_plans as comparison_plans
import improvement_experiments as experiments
import improvement_semantic_review as semantic_review
import improvement_store as IM
import improvement_trial_records as records
import improvement_trial_selection as trial_selection
import improvement_view_history as view_history
import improvement_view_protocol as view_protocol
from improvement_view_sources import ResolvedView, capture_sources

VARIANTS = ('baseline', 'candidate')
_VIEW_SCHEMA = 7
_FREEZE_EVENT = 'comparison_views_freeze'
# Candidate columns copied onto each view row, and asset fields copied onto each asset row.
_BASE_COLUMNS = ('base_revision_id', 'base_hash', 'base_generation')
_ASSET_COLUMNS = (
    'canonical_ref',
    'before_hash',
    'content_hash',
    'identity',
    'authority_hash',
    'origin',
)
_FROZEN_VIEWS = 'SELECT 1 FROM improvement_comparison_views WHERE comparison_id=? AND brain_id=?'
_STARTED_TRIALS = (
    'SELECT 1 FROM improvement_experiment_trial_links WHERE comparison_id=? AND brain_id=?'
)
_BUMP_GENERATION = (
    'UPDATE improvement_experiments SET generation=generation+1,updated_at=? '
    'WHERE id=? AND brain_id=? AND generation=?'
)
_COMPARISON_KIND = (
    'SELECT experiment_id,kind FROM improvement_comparisons WHERE id=? AND brain_id=?'
)
_COMPARISON_EXPERIMENT = (
    'SELECT experiment_id FROM improvement_comparisons WHERE id=? AND brain_id=?'
)


def _view_row(snapshot, brain, comparison_id, variant, view_id, digest, created):
    candidate = snapshot.candidate
    row = {
        'id': view_id,
        'brain_id': brain,
        'experiment_id': snapshot.experiment['id'],
        'target_id': candidate['target_id'],
        'context_id': candidate['context_id'],
        'comparison_id': comparison_id,
        'variant': variant,
        'candidate_id': candidate['id'],
    }
    row.update((column, candidate[column]) for column in _BASE_COLUMNS)
    row['source_authority_hash'] = snapshot.observed['source_authority_hash']
    row['semantic_receipt_id'] = snapshot.evidence['receipt_id']
    row['manifest_hash'] = row['manifest_blob_hash'] = digest
    row['created_at'] = created
    return row


def _asset_row(manifest, brain, view_id):
    first = manifest['assets'][0]
    row = {'view_id': view_id, 'brain_id': brain, 'position': 0, 'asset_id': first['id']}
    row.update((column, first[column]) for column in _ASSET_COLUMNS)
    return row


def _conflict(code: str):
    raise IM.ConflictError(code)


def _unavailable(code: str):
    raise PermissionError(code)


def _insert_row(db, table, row):
    columns = ','.join(row)
    marks = ','.join('?' * len(row))
    db.execute('INSERT INTO %s(%s) VALUES(%s)' % (table, columns, marks), tuple(row.values()))


def _require_unbound(db, brain, comparison_id):
    """Refuse when this comparison already has frozen views or a started trial."""
    scope = (comparison_id, brain)
    if db.execute(_FROZEN_VIEWS, scope).fetchone():
        _conflict('comparison_views_already_frozen')
    if db.execute(_STARTED_TRIALS, scope).fetchone():
        _conflict('comparison_runtime_already_started')


def _binding_proof(snapshot, metadata):
    """What the binding blob of a comparison must say, rebuilt from the live sources."""
    baseline = snapshot.manifests()['baseline']
    return dict(
        version=1,
        evidence_class='technical',
        brain_id=snapshot.candidate['brain_id'],
        comparison_id=snapshot.comparison['id'],
        comparison_hash=baseline['comparison_hash'],
        definition_hash=snapshot.experiment['definition_hash'],
        source_authority_hash=snapshot.observed['source_authority_hash'],
        semantic=baseline['semantic'],
        views=metadata['views'],
    )


class EffectiveViews:
    def __init__(self, plans, semantic) -> None:
        same_store = (
            type(plans) is comparison_plans.ExperimentPlans
            and type(semantic) is semantic_review.SemanticReview
            and semantic.plans is plans
            and semantic.store is plans.store
            and semantic.assets is plans.assets
        )
        if not same_store:
            raise TypeError('concrete_same_store_view_dependencies_required')
        self.plans = plans
        self.semantic = semantic
        self.assets = plans.assets
        self.store = plans.store
        self.blobs = plans.blobs

    def _available(self) -> bool:
        return IM._schema_version(self.store) >= _VIEW_SCHEMA

    @staticmethod
    def _metadata(connection, brain, comparison_id):
        """The published view metadata of a comparison, or None (read by other modules too)."""
        return view_history.metadata(connection, brain, comparison_id)

    def read_existing(self, principal, comparison_id) -> dict | None:
        brain = records._brain(principal)
        experiments._identifier(comparison_id)
        if not self._available():
            return None
        with closing(self.store._conn()) as db:
            return self._metadata(db, brain, comparison_id)

    @staticmethod
    def _insert_view(connection, row, asset) -> None:
        """One view row plus its asset row; a separate step so a failure can land in between."""
        _insert_row(connection, 'improvement_effective_views', row)
        _insert_row(connection, 'improvement_effective_view_assets', asset)

    # Kept on the class as well: callers rebuild a proof through a views object.
    _proof = staticmethod(_binding_proof)

    def _write_json(self, brain, value) -> str:
        stored = self.blobs.write(brain, IM._json(value).encode('utf-8'))
        if stored != IM._hash(value):
            _conflict('comparison_view_blob_changed')
        return stored

    def freeze_comparison(
        self, principal, comparison_id, *, expected_generation, event_key
    ) -> dict:
        brain = records._brain(principal)
        experiments._identifier(comparison_id)
        experiments._generation(expected_generation)
        payload = dict(comparison_id=comparison_id, expected_generation=expected_generation)
        try:
            return self._freeze_current(
                principal,
                comparison_id,
                expected_generation=expected_generation,
                event_key=event_key,
            )
        except (IM.ConflictError, PermissionError):
            # An identical event running alongside may commit after the first cold replay check
            # and before this caller captured its sources and generation. Replaying history
            # grants neither new work nor access to private sources.
            if self._available():
                with closing(self.store._conn()) as db:
                    earlier = self.assets._replay(db, brain, event_key, _FREEZE_EVENT, payload)
                if earlier is not None:
                    return earlier
            raise

    def _still_same(self, snapshot, principal, comparison_id, generation, **where) -> None:
        """Capture the sources again and refuse if anything moved since `snapshot`."""
        again = capture_sources(
            self.plans, self.semantic, principal, comparison_id, generation, **where
        )
        if again != snapshot:
            _conflict('comparison_view_authority_changed')

    def _freeze_current(self, principal, comparison_id, *, expected_generation, event_key) -> dict:
        brain = records._brain(principal)
        experiments._identifier(comparison_id)
        experiments._generation(expected_generation)
        payload = dict(comparison_id=comparison_id, expected_generation=expected_generation)
        if not self._available():
            _unavailable('comparison_views_unavailable')
        with closing(self.store._conn()) as db:
            earlier = self.assets._replay(db, brain, event_key, _FREEZE_EVENT, payload)
            if earlier is not None:
                return earlier
            _require_unbound(db, brain, comparison_id)
        snapshot = capture_sources(
            self.plans, self.semantic, principal, comparison_id, expected_generation
        )
        created_at = time.time()
        rows, asset_rows = {}, {}
        for variant, manifest in snapshot.manifests().items():
            view_id = 'ivw_' + secrets.token_hex(12)
            manifest_digest = self._write_json(brain, manifest)
            rows[variant] = _view_row(
                snapshot, brain, comparison_id, variant, view_id, manifest_digest, created_at
            )
            asset_rows[variant] = _asset_row(manifest, brain, view_id)
        views = {
            variant: {'view_id': row['id'], 'manifest_hash': row['manifest_hash']}
            for variant, row in rows.items()
        }
        binding_hash = self._write_json(brain, _binding_proof(snapshot, {'views': views}))
        self._still_same(snapshot, principal, comparison_id, expected_generation)
        with self.store._Tx(self.store) as db:
            earlier = self.assets._replay(db, brain, event_key, _FREEZE_EVENT, payload)
            if earlier is not None:
                return earlier
            _require_unbound(db, brain, comparison_id)
            self._still_same(snapshot, principal, comparison_id, expected_generation, connection=db)
            for variant in VARIANTS:
                self._insert_view(db, rows[variant], asset_rows[variant])
            binding = {
                'comparison_id': comparison_id,
                'brain_id': brain,
                'base_view_id': rows['baseline']['id'],
                'candidate_view_id': rows['candidate']['id'],
                'semantic_receipt_id': snapshot.evidence['receipt_id'],
                'binding_hash': binding_hash,
                'binding_blob_hash': binding_hash,
                'created_at': created_at,
            }
            _insert_row(db, 'improvement_comparison_views', binding)
            self._still_same(snapshot, principal, comparison_id, expected_generation, connection=db)
            bump = (time.time(), snapshot.experiment['id'], brain, expected_generation)
            if db.execute(_BUMP_GENERATION, bump).rowcount != 1:
                _conflict('comparison_view_generation_changed')
            outcome = dict(
                self._metadata(db, brain, comparison_id), generation=expected_generation + 1
            )
            self.assets._event(db, principal, event_key, _FREEZE_EVENT, payload, outcome)
            return outcome

    def load_current(self, principal, comparison_id, variant) -> ResolvedView:
        return self._load_current(principal, comparison_id, variant)[0]

    def resolve_request(
        self, principal, value, *, connection, require_link, trial_id=None
    ) -> tuple:
        import improvement_view_trial_protocol as trial_protocol

        request = trial_protocol.validate_request_v4(value)
        brain = records._brain(principal)
        comparison_id = request['lineage']['comparison_id']
        published = self._metadata(connection, brain, comparison_id)
        if published is None:
            _unavailable('comparison_views_unavailable')
        chosen = published['views'][request['variant']]
        bound = dict(
            view_id=chosen['view_id'],
            view_hash=chosen['manifest_hash'],
            binding_hash=published['binding_hash'],
        )
        if request['view'] != bound:
            _conflict('comparison_view_request_changed')
        comparison = connection.execute(_COMPARISON_KIND, (comparison_id, brain)).fetchone()
        if comparison is None or request['pins']['experiment_id'] != comparison['experiment_id']:
            _unavailable('comparison_view_request_unavailable')
        kind = comparison['kind']
        if kind == 'tuning' and request.get('qualification_id'):
            _unavailable('unexpected_qualification_claim')
        if kind == 'final':
            import improvement_view_qualification_history as qualification_history

            qualification_history.qualification_metadata(connection, brain, request)
        view, lineage = self._load_current(
            principal,
            comparison_id,
            request['variant'],
            request=request,
            connection=connection,
            require_link=require_link,
            trial_id=trial_id,
        )
        if kind == 'final':
            import improvement_view_qualification as view_qualification

            checker = view_qualification.ViewQualification(self.plans, self)
            checker.validate_current(connection, principal, request, lineage)
        return view, lineage

    def _verified_manifests(self, brain, metadata, expected):
        """Raw manifest bytes per variant, each matching its recorded hash and the live sources."""
        raw_by_variant = {}
        for variant in VARIANTS:
            recorded = metadata['views'][variant]['manifest_hash']
            raw = self.blobs.read(brain, recorded)
            manifest = view_protocol.view_manifest(json.loads(raw))
            intact = (
                hashlib.sha256(raw).hexdigest() == recorded
                and view_protocol.view_hash(manifest) == recorded
            )
            if not intact or manifest != expected[variant]:
                _conflict('comparison_view_manifest_changed')
            raw_by_variant[variant] = raw
        return raw_by_variant

    def _current_lineage(self, db, brain, request, require_link, trial_id, manifest):
        """The request's lineage, current, whose view manifest must equal `manifest`."""
        import improvement_view_lineage as view_lineage

        found = view_lineage.load_view_lineage(
            db,
            brain,
            request,
            blobs=self.blobs,
            current=True,
            require_link=require_link,
            trial_id=trial_id,
        )
        if found['view']['manifest'] != manifest:
            _conflict('comparison_view_request_changed')
        return found

    @trial_selection._bounded_binary_reads
    def _load_current(
        self,
        principal,
        comparison_id,
        variant,
        *,
        request=None,
        connection=None,
        require_link=False,
        trial_id=None,
    ):
        brain = records._brain(principal)
        experiments._identifier(comparison_id)
        if type(variant) is not str or variant not in VARIANTS:
            raise ValueError('invalid_view_variant')
        published = self.read_existing(principal, comparison_id)
        if published is None:
            _unavailable('comparison_views_unavailable')
        with closing(self.store._conn()) as source_db:
            found = source_db.execute(_COMPARISON_EXPERIMENT, (comparison_id, brain)).fetchone()
            experiment = self.plans.records._row(source_db, brain, found['experiment_id'])
            generation = experiment['generation']
            view_history.require_publication(source_db, brain, published, generation)
        live = capture_sources(self.plans, self.semantic, principal, comparison_id, generation)
        binding = published['binding_hash']
        proof = json.loads(self.blobs.read(brain, binding))
        if IM._hash(proof) != binding or proof != _binding_proof(live, published):
            _conflict('comparison_view_binding_changed')
        expected = live.manifests()
        raw_by_variant = self._verified_manifests(brain, published, expected)
        lineage = None
        if request is not None:
            lineage = self._current_lineage(
                connection, brain, request, require_link, trial_id, expected[variant]
            )
        # Files and grants are captured afresh after every manifest and lineage blob read.
        self._still_same(live, principal, comparison_id, generation)
        chosen = published['views'][variant]
        side = 'before' if variant == 'baseline' else 'after'
        view = ResolvedView(
            chosen['view_id'],
            comparison_id,
            binding,
            chosen['manifest_hash'],
            raw_by_variant[variant],
            live.proposal[side],
            live.observational_unknowns,
        )
        return view, lineage


def _closed_cleanly(lifetime) -> bool:
    closing_task = lifetime._closing
    return (
        lifetime._closed is True
        and isinstance(closing_task, asyncio.Future)
        and closing_task.done()
        and not closing_task.cancelled()
        and closing_task.exception() is None
    )


def _retired(views):
    """Whether these views' lifetime has really closed; no readiness flag from a caller is taken."""
    import improvement_trial_service as service_module

    if (
        type(views) is not EffectiveViews
        or type(views.semantic) is not semantic_review.SemanticReview
    ):
        return False
    service = views.semantic.execution.trial_service
    same_owner = (
        type(service) is service_module.OwnerTrialService
        and service.host is views.plans.host
        and service.assets is views.assets
        and service.trials.store is views.store
        and service.trials.workspace.root == views.plans.admission.trials.workspace.root
    )
    return same_owner and all(map(_closed_cleanly, (views.semantic, service)))
