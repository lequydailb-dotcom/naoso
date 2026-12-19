"""Host-side trial context: what the host itself observed, stored encrypted, plus a source grant
the owner can revoke. Nothing in here trusts a claim made by trial JSON."""

from __future__ import annotations

import hashlib
import inspect
import json
import secrets
import time
from contextlib import closing
from datetime import datetime, timezone

import improvement_cases as IC
import improvement_store as IM
from evidence_store import redact
from improvement_blobs import MAX_ASSET_BYTES
from improvement_claude import ClaudeTrialAdapter
from improvement_trial_records import HostContextRecords, MAX_BINDING_BYTES, _brain

TARGET_FIELDS = (
    'id',
    'generation',
    'kind',
    'canonical_ref',
    'identity',
    'source_hash',
    'protected_hash',
    'ownership',
)

# The parts of a stored binding that a fresh observation must reproduce exactly.
_OBSERVED_KEYS = ('capture', 'engine_config', 'targets', 'fixture_inventory')
_OWNED_TARGETS = frozenset({'user_protected', 'user_managed'})
_SOURCE_FIELDS = {'ref', 'root', 'relative', 'required', 'present', 'identity', 'hash'}
_SNAPSHOT_MANIFEST_KEYS = (
    'source_ref',
    'source_version',
    'timezone',
    'data_period',
    'cutoff',
    'schema',
    'redaction',
    'sufficient_source',
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_sync_callable(fn) -> bool:
    """A plain callable: neither a coroutine function nor an object whose __call__ is one."""
    if not callable(fn) or inspect.iscoroutinefunction(fn):
        return False
    return not inspect.iscoroutinefunction(getattr(fn, '__call__', None))


def _check_baseline(baseline) -> None:
    IC._fields(baseline, {'content', 'hash', 'coverage'})
    text = baseline['content']
    if not isinstance(text, str) or not text.strip():
        raise ValueError('invalid_host_context')
    encoded = text.encode('utf-8')
    if len(encoded) > MAX_ASSET_BYTES or baseline['hash'] != _sha256(encoded):
        raise ValueError('invalid_host_context')
    if baseline['coverage'] != 'complete':
        raise PermissionError('trial_context_incomplete')


def _check_sources(sources) -> None:
    if not (isinstance(sources, list) and 1 <= len(sources) <= 1000):
        raise ValueError('invalid_host_context_sources')
    seen = set()
    for source in sources:
        IC._fields(source, _SOURCE_FIELDS)
        IC._text(source['ref'], 256)
        IC._text(source['root'], 4000)
        IC.output_path(source['relative'])
        flags_ok = type(source['required']) is bool and type(source['present']) is bool
        if source['ref'] in seen or not flags_ok:
            raise ValueError('invalid_host_context_sources')
        seen.add(source['ref'])
        if source['present']:
            IC._digest(source['hash'])
            IC._digest(source['identity'])
            continue
        if source['required'] or source['hash'] is not None or source['identity'] is not None:
            raise ValueError('invalid_host_context_sources')


def _capture(value):
    """Freeze and validate what the context doc callback returned."""
    doc = IC._frozen(value)
    is_v2 = isinstance(doc, dict) and type(doc.get('version')) is int and doc['version'] == 2
    if is_v2:
        from improvement_trial_semantics import validate_capture

        doc = validate_capture(doc)
        if doc['baseline_context']['coverage'] != 'complete':
            raise PermissionError('trial_context_incomplete')
        return doc
    IC._fields(doc, {'version', 'surface', 'plan_hash', 'sources', 'baseline_context'})
    version_ok = type(doc['version']) is int and doc['version'] == 1
    surface = doc['surface']
    if not version_ok or not isinstance(surface, dict) or not surface:
        raise ValueError('invalid_host_context')
    IC._digest(doc['plan_hash'])
    _check_baseline(doc['baseline_context'])
    _check_sources(doc['sources'])
    if redact(doc) != doc:
        raise ValueError('insufficient_source: trial_input_contains_credentials')
    return doc


def _valid_create_request(experiment_id, surface, target_ids, source_refs) -> bool:
    if not isinstance(experiment_id, str) or not IC._ID.fullmatch(experiment_id):
        return False
    if not isinstance(surface, dict) or not surface:
        return False
    if not isinstance(target_ids, list) or not 1 <= len(target_ids) <= 100:
        return False
    for item in target_ids:
        if not isinstance(item, str) or not IC._ID.fullmatch(item):
            return False
    if len(set(target_ids)) != len(target_ids):
        return False
    if not isinstance(source_refs, list) or not 1 <= len(source_refs) <= 1000:
        return False
    for ref in source_refs:
        if not isinstance(ref, str) or not ref.strip() or len(ref) > 256:
            return False
    return len(set(source_refs)) == len(source_refs)


def _observed_part(bound) -> dict:
    return {key: bound[key] for key in _OBSERVED_KEYS}


def _context_overlaps_targets(sources, targets) -> bool:
    """Whether a non-discovery context source points at one of the target files.

    A target's body belongs to the variant bundle, never to the shared fixed baseline."""
    target_paths = {target['canonical_ref'].casefold() for target in targets}
    for source in sources:
        path = source.get('relative') or source.get('locator', {}).get('relative', '')
        if path.casefold() in target_paths and source.get('role') != 'discovery':
            return True
    return False


class HostContextStore(HostContextRecords):
    def __init__(
        self, assets, *, context_capture, selected_engine, target_observer, fixture_observer
    ):
        callbacks = (context_capture, selected_engine, target_observer, fixture_observer)
        if not all(_is_sync_callable(fn) for fn in callbacks):
            raise ValueError('host_trial_dependencies_required')
        self.assets = assets
        self.store = assets.store
        self.blobs = assets.blobs
        self.context_capture = context_capture
        self.selected_engine = selected_engine
        self.target_observer = target_observer
        self.fixture_observer = fixture_observer
        self._views = None
        revalidate = getattr(context_capture, 'revalidate', None)
        if revalidate is not None and not _is_sync_callable(revalidate):
            raise ValueError('host_trial_dependencies_required')

    def bind_views(self, views):
        from improvement_views import EffectiveViews, _retired

        same_store = (
            type(views) is EffectiveViews
            and views.assets is self.assets
            and views.store is self.store
            and views.plans.host is self
        )
        if not same_store:
            raise TypeError('concrete_same_store_views_required')
        previous = self._views
        if previous is not None and previous is not views and not _retired(previous):
            raise IM.ConflictError('view_resolver_already_bound')
        self._views = views

    def _targets(self, conn, brain_id, identifiers):
        """Live, owner-held target rows reduced to TARGET_FIELDS, in the order asked."""
        picked = []
        for target_id in identifiers:
            target = self.assets._target(conn, brain_id, target_id)
            if target['status'] != 'live' or target['ownership'] not in _OWNED_TARGETS:
                raise IM.ConflictError('trial_live_target_changed')
            picked.append({field: target[field] for field in TARGET_FIELDS})
        return picked

    def _existing(self, conn, principal, payload):
        stored = conn.execute(
            'SELECT * FROM improvement_trial_contexts WHERE brain_id=? AND experiment_id=?',
            (_brain(principal), payload['experiment_id']),
        ).fetchone()
        if stored is None:
            return None
        if stored['request_hash'] != IM._hash(payload):
            raise IM.ConflictError('trial_context_identity_conflict')
        return self._public(conn, stored)

    def _capture_now(self, principal, surface, targets, frozen_capture, revalidate):
        """Ask the host for the context again; with a frozen capture, revalidate against it."""
        if frozen_capture is None or revalidate is None:
            fresh = self.context_capture(principal, IC._frozen(surface), IC._frozen(targets))
        else:
            fresh = revalidate(
                principal,
                IC._frozen(surface),
                IC._frozen(targets),
                frozen_capture=IC._frozen(frozen_capture),
            )
        return _capture(fresh)

    def _observed_targets(self, principal, identifiers, expected):
        seen = IC._frozen(self.target_observer(principal, identifiers))
        if not isinstance(seen, list) or len(seen) != len(expected):
            raise IM.ConflictError('trial_live_target_changed')
        for target in seen:
            IC._fields(target, TARGET_FIELDS)
        seen.sort(key=lambda target: target['id'])
        if seen != expected:
            raise IM.ConflictError('trial_live_target_changed')
        return seen

    def _observed_engine(self):
        engine = IC._frozen(self.selected_engine())
        ClaudeTrialAdapter(engine)  # checks the shape only: no process, login or model call
        if engine['provider'] != 'anthropic-cli' or engine['engine_id'] != 'claude-sdk':
            raise ValueError('unsupported_trial_configuration')
        return engine

    def _observe(
        self,
        principal,
        surface,
        expected_targets,
        source_refs,
        frozen_inventory=None,
        frozen_capture=None,
    ):
        """Observe targets, engine, context and fixtures as they are right now, and refuse any
        overlap between the shared context and what the trial is allowed to vary or read."""
        from improvement_trial_sources import validate_inventory

        identifiers = [target['id'] for target in expected_targets]
        targets = self._observed_targets(principal, identifiers, expected_targets)
        engine = self._observed_engine()
        revalidate = getattr(self.context_capture, 'revalidate', None)
        capture = self._capture_now(principal, surface, targets, frozen_capture, revalidate)
        pinned = None if frozen_inventory is None else IC._frozen(frozen_inventory)
        inventory = validate_inventory(
            self.fixture_observer(principal, list(source_refs), frozen_inventory=pinned)
        )
        if set(source_refs) != {entry['source_ref'] for entry in inventory}:
            raise PermissionError('trial_fixture_scope_unavailable')

        fixture_hashes = set()
        for entry in inventory:
            fixture_hashes.add(entry['source_hash'])
            fixture_hashes.add(entry['fixture_hash'])
        present = [source for source in capture['sources'] if source['present']]
        context_hashes = {source['hash'] for source in present}
        # SQL projections are hashed as canonical JSON, so also hash their exact text: a fixture
        # that repeats the projection is caught the same way a copied file would be.
        for source in present:
            projection = source.get('projection')
            if source.get('role') == 'protected' and isinstance(projection, str):
                context_hashes.add(_sha256(projection.encode('utf-8')))
        if fixture_hashes & context_hashes:
            raise ValueError('trial_case_context_overlap')
        if frozen_inventory is not None and inventory != frozen_inventory:
            raise IM.ConflictError('trial_fixture_permission_changed')
        if _context_overlaps_targets(capture['sources'], targets):
            raise ValueError('trial_target_context_overlap')
        baseline_text = capture['baseline_context']['content']
        for target in targets:
            body = self.blobs.read(_brain(principal), target['source_hash'])
            body = body.decode('utf-8', errors='strict')
            if body and body in baseline_text:
                raise ValueError('trial_target_context_overlap')

        if frozen_capture is not None:
            # Decrypting the targets can take long enough for a protected source or fixture to
            # change after it was observed, so look at the real sources once more.
            again = self._capture_now(principal, surface, targets, frozen_capture, revalidate)
            again_inventory = validate_inventory(
                self.fixture_observer(
                    principal, list(source_refs), frozen_inventory=IC._frozen(inventory)
                )
            )
            if again != capture or again_inventory != inventory:
                raise IM.ConflictError('trial_host_authority_changed')
        if IC._frozen(self.target_observer(principal, identifiers)) != targets:
            raise IM.ConflictError('trial_host_authority_changed')
        if IC._frozen(self.selected_engine()) != engine:
            raise IM.ConflictError('trial_host_authority_changed')
        return {
            'capture': capture,
            'engine_config': engine,
            'targets': targets,
            'fixture_inventory': inventory,
        }

    def _settled(self, conn, principal, brain_id, event_key, payload):
        """The stored answer when this event already ran, or when the experiment already has a
        context (that answer is then recorded under this event too). None means go on."""
        earlier = self.assets._replay(conn, brain_id, event_key, 'trial_context_create', payload)
        if earlier is not None:
            return earlier
        stored = self._existing(conn, principal, payload)
        if stored is not None:
            self.assets._event(conn, principal, event_key, 'trial_context_create', payload, stored)
        return stored

    def _enabled_policy(self, conn, brain_id):
        policy = self.assets._policy(conn, brain_id)
        if policy['mode'] == 'off':
            raise PermissionError('improvement_disabled')
        return policy

    def create(self, principal, experiment_id, surface, target_ids, *, source_refs, event_key):
        brain_id = _brain(principal)
        if not _valid_create_request(experiment_id, surface, target_ids, source_refs):
            raise ValueError('invalid_host_context_request')
        payload = IC._frozen(
            {
                'experiment_id': experiment_id,
                'surface': surface,
                'target_ids': sorted(target_ids),
                'source_refs': sorted(source_refs),
            }
        )
        IM.ensure(self.store)
        with self.store._Tx(self.store) as conn:
            settled = self._settled(conn, principal, brain_id, event_key, payload)
            if settled is not None:
                return settled
            policy = self._enabled_policy(conn, brain_id)
            targets = self._targets(conn, brain_id, payload['target_ids'])

        # Slow observation happens outside any transaction, then is repeated inside the write.
        observed = self._observe(principal, payload['surface'], targets, payload['source_refs'])
        capture = observed['capture']

        with self.store._Tx(self.store) as conn:
            settled = self._settled(conn, principal, brain_id, event_key, payload)
            if settled is not None:
                return settled
            now_policy = self._enabled_policy(conn, brain_id)
            if (
                now_policy != policy
                or self._targets(conn, brain_id, payload['target_ids']) != targets
            ):
                raise IM.ConflictError('trial_host_authority_changed')
            repeat = self._observe(
                principal,
                capture['surface'],
                targets,
                payload['source_refs'],
                observed['fixture_inventory'],
                observed['capture'],
            )
            if repeat != observed:
                raise IM.ConflictError('trial_host_authority_changed')
            return self._store_context(
                conn, principal, brain_id, experiment_id, event_key, payload, policy, observed
            )

    def _store_context(
        self, conn, principal, brain_id, experiment_id, event_key, payload, policy, observed
    ):
        capture = observed['capture']
        targets = observed['targets']
        scope = dict(
            version=1,
            brain_id=brain_id,
            experiment_id=experiment_id,
            surface=capture['surface'],
            target_ids=payload['target_ids'],
            source_plan_hash=capture['plan_hash'],
            source_refs=payload['source_refs'],
        )
        grant = dict(
            version=1,
            scope_hash=IM._hash(scope),
            sources=capture['sources'],
            targets=targets,
            engine_config_hash=IM._hash(observed['engine_config']),
            baseline_context_hash=IM._hash(capture['baseline_context']),
            policy_version=policy['version'],
            actor=principal.by,
            fixture_inventory=observed['fixture_inventory'],
        )
        sealed = IM._json(dict(observed, scope=scope, grant=grant)).encode('utf-8')
        if len(sealed) > MAX_BINDING_BYTES:
            raise ValueError('insufficient_source: trial_context_too_large')
        chunk_hashes = []
        for start in range(0, len(sealed), MAX_ASSET_BYTES):
            chunk_hashes.append(self.blobs.write(brain_id, sealed[start : start + MAX_ASSET_BYTES]))
        context_id = 'ic_' + secrets.token_hex(12)
        generations = {target['id']: target['generation'] for target in targets}
        row_values = (
            context_id,
            brain_id,
            experiment_id,
            IM._hash(payload),
            IM._hash(capture['baseline_context']),
            _sha256(sealed),
            IM._json(chunk_hashes),
            IM._hash(scope),
            IM._hash(grant),
            IM._hash(observed['engine_config']),
            policy['version'],
            IM._json(generations),
            time.time(),
        )
        conn.execute(
            'INSERT INTO improvement_trial_contexts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)', row_values
        )
        conn.execute(
            "INSERT INTO improvement_trial_context_grants VALUES(?,?,1,'active',NULL)",
            (context_id, brain_id),
        )
        created = self._public(conn, self._row(conn, brain_id, experiment_id))
        self.assets._event(conn, principal, event_key, 'trial_context_create', payload, created)
        return created

    def _bound(self, conn, principal, request, *, allow_unlinked=False):
        ctx_row, bound, _proof = self._bound_with_lineage(
            conn, principal, request, allow_unlinked=allow_unlinked
        )
        return ctx_row, bound

    def _lineage_proof(self, conn, principal, brain_id, request, need_link):
        """Lineage proof for the request's protocol version (2, 3 or 4), or None for older ones."""
        version = request.get('version')
        if version == 4:
            if self._views is None:
                raise PermissionError('view_resolver_unavailable')
            _view, proof = self._views.resolve_request(
                principal, request, connection=conn, require_link=need_link
            )
            return proof
        if version == 3:
            from improvement_preparation_lineage import load_preparation_lineage

            return load_preparation_lineage(
                conn, brain_id, request, blobs=self.blobs, current=True, require_link=need_link
            )
        if version == 2:
            if request.get('variant') != 'baseline':
                raise PermissionError('experiment_candidate_execution_unavailable')
            from improvement_experiment_lineage import load_lineage

            proof = load_lineage(
                conn, brain_id, request, blobs=self.blobs, current=True, require_link=need_link
            )
            if proof['comparison']['kind'] != 'tuning':
                raise PermissionError('experiment_final_execution_unavailable')
            return proof
        return None

    def _binding_drifted(self, conn, brain_id, request, ctx_row, bound, policy) -> bool:
        pins = request['pins']
        for key in ('scope_hash', 'grant_hash', 'engine_config_hash', 'policy_version'):
            if pins[key] != ctx_row[key]:
                return True
        if request['baseline_context_hash'] != ctx_row['context_hash']:
            return True
        if policy['version'] != ctx_row['policy_version']:
            return True
        generations = request['target_generations']
        if generations != json.loads(ctx_row['target_generations_json']):
            return True
        if self._targets(conn, brain_id, sorted(generations)) != bound['targets']:
            return True
        return request['engine_config'] != bound['engine_config']

    def _bound_with_lineage(self, conn, principal, request, *, allow_unlinked=False):
        brain_id = _brain(principal)
        from improvement_experiment_lineage import require_experiment_version

        require_experiment_version(conn, brain_id, request)
        proof = self._lineage_proof(conn, principal, brain_id, request, not allow_unlinked)
        ctx_row = self._row(conn, brain_id, request['pins']['experiment_id'])
        if self._grant(conn, ctx_row)['status'] != 'active':
            raise PermissionError('trial_source_grant_revoked')
        policy = self._enabled_policy(conn, brain_id)
        bound = self._decode(ctx_row)
        if self._binding_drifted(conn, brain_id, request, ctx_row, bound, policy):
            raise IM.ConflictError('trial_host_binding_drift')
        from improvement_trial_sources import authorize_case

        authorize_case(
            conn,
            brain_id,
            request,
            bound['fixture_inventory'],
            blobs=self.blobs,
            baseline_content=bound['capture']['baseline_context']['content'],
        )
        version = request.get('version')
        if version == 2 or version == 4:
            from improvement_experiment_lineage import current_fences

            current_fences(conn, brain_id, proof)
        elif version == 3:
            from improvement_preparation_lineage import current_preparation_fences

            current_preparation_fences(conn, brain_id, proof)
        return ctx_row, bound, proof

    def context_loader(self, principal, request):
        frozen = IC._frozen(request)
        with closing(self.store._conn()) as conn:
            bound = self._bound(conn, principal, frozen)[1]
            return bound['capture']['baseline_context']

    def _snapshot_binding(self, conn, principal, experiment_id, source_ref):
        ctx_row = self._row(conn, _brain(principal), experiment_id)
        if self._grant(conn, ctx_row)['status'] != 'active':
            raise PermissionError('trial_source_grant_revoked')
        policy = self._enabled_policy(conn, ctx_row['brain_id'])
        bound = self._decode(ctx_row)
        if policy['version'] != ctx_row['policy_version']:
            raise IM.ConflictError('trial_host_binding_drift')
        in_scope = source_ref in bound['scope']['source_refs']
        if not in_scope or source_ref not in {
            entry['source_ref'] for entry in bound['fixture_inventory']
        }:
            raise PermissionError('trial_fixture_scope_unavailable')
        pinned_ids = sorted(json.loads(ctx_row['target_generations_json']))
        if self._targets(conn, ctx_row['brain_id'], pinned_ids) != bound['targets']:
            raise IM.ConflictError('trial_host_binding_drift')
        return ctx_row, bound

    def _reobserve(self, principal, bound, targets):
        return self._observe(
            principal,
            bound['capture']['surface'],
            targets,
            bound['scope']['source_refs'],
            bound['fixture_inventory'],
            bound['capture'],
        )

    def _snapshot_observe(self, principal, bound):
        if self._reobserve(principal, bound, bound['targets']) != _observed_part(bound):
            raise IM.ConflictError('trial_host_authority_changed')

    def capture_snapshot(self, principal, experiment_id, source_ref, *, event_key):
        """Snapshot one fixture the host is bound to, as it is now. The caller supplies neither
        bytes nor grants.

        Replaying the same event hands back the stored metadata without touching any source,
        even after the grant was revoked, and never renews authority or revives a grant. A new
        event needs authority that is current right now, and its association is committed in
        one transaction with the immutable CaseStore snapshot and that snapshot's own event.
        """
        from improvement_trial_file_sources import BrainFileFixtures

        brain_id = _brain(principal)
        request_ok = (
            isinstance(experiment_id, str)
            and IC._ID.fullmatch(experiment_id)
            and isinstance(source_ref, str)
            and source_ref.strip()
            and len(source_ref) <= 256
        )
        if not request_ok:
            raise ValueError('invalid_host_snapshot_request')
        if type(self.fixture_observer) is not BrainFileFixtures:
            raise ValueError('concrete_brain_file_fixtures_required')
        if IM._schema_version(self.store) < 3:
            raise PermissionError('trial_context_unavailable')
        payload = {'experiment_id': experiment_id, 'source_ref': source_ref}
        with closing(self.store._conn()) as conn:
            self._row(conn, brain_id, experiment_id)
            earlier = self.assets._replay(
                conn, brain_id, event_key, 'trial_snapshot_capture', payload
            )
            if earlier is not None:
                return earlier
            ctx_row, bound = self._snapshot_binding(conn, principal, experiment_id, source_ref)
        self._snapshot_observe(principal, bound)
        entry = next(
            item for item in bound['fixture_inventory'] if item['source_ref'] == source_ref
        )
        captured = self.fixture_observer.capture(
            principal, source_ref, expected_entry=IC._frozen(entry)
        )
        IC._fields(captured, {'manifest', 'raw', 'fixture'})
        wanted_manifest = {'version': 1, 'freshness': 'current'}
        wanted_manifest.update((key, entry[key]) for key in _SNAPSHOT_MANIFEST_KEYS)
        raw_bytes, fixture_bytes = captured['raw'], captured['fixture']
        matches = (
            captured['manifest'] == wanted_manifest
            and isinstance(raw_bytes, bytes)
            and isinstance(fixture_bytes, bytes)
            and _sha256(raw_bytes) == entry['source_hash']
            and _sha256(fixture_bytes) == entry['fixture_hash']
        )
        if not matches:
            raise IM.ConflictError('trial_fixture_capture_mismatch')
        from improvement_trial_sources import _exclude_baseline_body

        baseline_bytes = bound['capture']['baseline_context']['content'].encode('utf-8')
        _exclude_baseline_body(raw_bytes, baseline_bytes)
        _exclude_baseline_body(fixture_bytes, baseline_bytes)
        manifest = dict(captured['manifest'])
        manifest['grant_hash'] = ctx_row['grant_hash']
        manifest['captured_at'] = datetime.now(timezone.utc).isoformat()
        inner_key = 'host-snapshot-' + IM._hash([experiment_id, source_ref, event_key])
        with self.store._Tx(self.store) as conn:
            earlier = self.assets._replay(
                conn, brain_id, event_key, 'trial_snapshot_capture', payload
            )
            if earlier is not None:
                return earlier
            latest_row, latest_binding = self._snapshot_binding(
                conn, principal, experiment_id, source_ref
            )
            if latest_row['id'] != ctx_row['id'] or latest_binding != bound:
                raise IM.ConflictError('trial_host_binding_drift')
            stored = IC.CaseStore(self.assets)._put_snapshot_in(
                conn, principal, manifest, raw_bytes, fixture_bytes, event_key=inner_key
            )
            # Check again after the blobs are published: if a source changed while it was being
            # encrypted, no authorized association may be written for the stale fixture.
            self._snapshot_observe(principal, bound)
            self._snapshot_binding(conn, principal, experiment_id, source_ref)
            outcome = dict(stored)
            outcome.update(
                context_id=ctx_row['id'], experiment_id=experiment_id, source_ref=source_ref
            )
            self.assets._event(
                conn, principal, event_key, 'trial_snapshot_capture', payload, outcome
            )
            return outcome

    def live_guard(self, principal, request):
        frozen = IC._frozen(request)
        with closing(self.store._conn()) as conn:
            ctx_row, bound = self._bound(conn, principal, frozen)
            targets = self._targets(conn, ctx_row['brain_id'], sorted(frozen['target_generations']))
        if targets != bound['targets']:
            raise IM.ConflictError('trial_host_authority_changed')
        if self._reobserve(principal, bound, targets) != _observed_part(bound):
            raise IM.ConflictError('trial_host_authority_changed')
        # Source or config reads may have been slow: check revocation and policy once more.
        with closing(self.store._conn()) as conn:
            _row, final_binding, proof = self._bound_with_lineage(conn, principal, frozen)
        if proof is not None:
            # That bound pass decrypted fixtures and context. Look at the real sources after it,
            # then refresh the SQL fences without reading a blob again.
            self._snapshot_observe(principal, final_binding)
            if frozen.get('version') == 3:
                from improvement_preparation_lineage import (
                    current_preparation_fences as refresh_fences,
                )
            else:
                from improvement_experiment_lineage import current_fences as refresh_fences
            with closing(self.store._conn()) as conn:
                refresh_fences(conn, _brain(principal), proof)
        guard = {key: ctx_row[key] for key in ('scope_hash', 'grant_hash', 'engine_config_hash')}
        guard['baseline_context_hash'] = ctx_row['context_hash']
        guard['target_generations'] = frozen['target_generations']
        return guard
