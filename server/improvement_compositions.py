"""The compose workflow: one owned run of the native composer role over the candidate store.

The pinned Harness² renderer itself lives in OperationProfile. This service brings no executor,
account, ledger or qualification power of its own. Whatever it composes is only a draft: the
semantic, owner, bundle, tuning and final checks still have to pass independently before use.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
import contextlib

import improvement_compose_candidates as candidates
import improvement_compose_protocol as protocol
import improvement_experiments as experiments
import improvement_generation_protocol as generation_protocol
import improvement_operation_schema as operation_schema
import improvement_store as IM
from improvement_compose_permissions import ComposePermissions, operation_permission
from improvement_operation_adapter import ClaudeOperationAdapter
from improvement_qualification_records import require_product_store
import improvement_trial_records as trial_records
import improvement_trial_runner as trial_runner
from improvement_role_workflow import RoleWorkflow

_EVENT_KIND = 'compose_generate'
_START_KIND = 'compose_generate_start'
_DRAFT_HASHES = ('content_hash', 'patch_hash', 'provenance_hash')
# Anything parse_compose_output may raise on a malformed product.
_PARSE_FAILURES = (ValueError, TypeError, PermissionError, KeyError, UnicodeError, RecursionError)
_BUMP_GENERATION = (
    'UPDATE improvement_experiments SET generation=generation+1,updated_at=? '
    'WHERE id=? AND brain_id=?'
)


def _keyed(prefix: str, parts) -> str:
    return prefix + IM._hash(parts)


def _ensure(condition, code: str) -> None:
    """Raise the conflict `code` unless `condition` holds."""
    if not condition:
        raise IM.ConflictError(code)


def _operation_request(authorization, data) -> dict:
    return dict(
        version=2,
        experiment_id=authorization['experiment_id'],
        context_id=authorization['context_id'],
        definition_hash=data['definition_hash'],
        kind='compose',
        role='composer',
        purpose='improve_compose',
        candidate_id=None,
        parent_id=None,
        input_hash=authorization['input_hash'],
        compose_authorization_id=authorization['authorization_id'],
    )


def _admission_scope(brain, payload, event_key, authorization) -> str:
    return IM._hash(
        dict(
            version=1,
            kind='compose_generation_admission',
            brain_id=brain,
            request_hash=IM._hash(payload),
            event_key_hash=IM._hash(event_key),
            input_hash=authorization['input_hash'],
            basis_hash=authorization['basis_hash'],
        )
    )


def _insert_row(db, table: str, values: dict) -> None:
    columns = tuple(values)
    placeholders = ','.join('?' * len(columns))
    sql = f'INSERT INTO {table} ({",".join(columns)}) VALUES({placeholders})'
    db.execute(sql, tuple(values.values()))


def _valid_event_key(event_key) -> bool:
    return type(event_key) is str and 8 <= len(event_key) <= 160


class ComposerService(RoleWorkflow):
    _product_kinds = frozenset(['compose'])

    def __init__(self, execution, tasks) -> None:
        super().__init__(execution, tasks)
        self.permissions = ComposePermissions(execution.plans, owner=self)

    @staticmethod
    def _start_key(brain: str, event_key: str) -> str:
        return _keyed('compose-start-', [brain, event_key])

    # --- small shared steps ---------------------------------------------------------------

    def _writing(self):
        return self.store._Tx(self.store)

    def _reading(self):
        return contextlib.closing(self.store._conn())

    def _permission(self, db, principal, payload, **extra):
        return self.permissions.current(db, principal, payload['authorization_id'], **extra)

    def _answered(self, db, brain, payload, event_key):
        return self.assets._replay(db, brain, event_key, _EVENT_KIND, payload)

    def _earlier_answer(self, db, principal, brain, payload, event_key):
        """The recorded answer for this event, or the operation an earlier attempt started."""
        finished = self._answered(db, brain, payload, event_key)
        if finished is not None:
            return {'replay': finished}
        start = self._start_key(brain, event_key)
        started = self.assets._replay(db, brain, start, _START_KIND, payload)
        if started is None:
            return None
        operation = self.execution._row(db, principal, started['operation_id'])
        recorded = {**started, 'status': 'operation_recorded'}
        recorded['operation_status'] = operation['status']
        return {'replay': recorded}

    # --- phase 1: admission ----------------------------------------------------------------

    def _verify_native(self, principal, brain, payload, event_key, current):
        """Refuse unless the operation engine speaks input format 2 and its native runtime is
        really available under this exact admission."""
        import improvement_native_formats as formats

        host_context = current['prepared'][1]
        pin = host_context['engine_config']
        if formats.input_version(pin, 'operation') != 2:
            raise ValueError('compose_native_input2_required')

        def still_admitted(db, joined):
            self._open()
            self.plans.host._snapshot_observe(principal, host_context)
            _ensure(
                self._permission(db, principal, payload) == current, 'compose_admission_changed'
            )
            return 'allow'

        adapter = ClaudeOperationAdapter(pin)
        scope = _admission_scope(brain, payload, event_key, current['authorization'])
        adapter.bind_native_authority(
            self.assets, principal, scope_hash=scope, current=still_admitted
        )
        verified = adapter.verify()
        if type(verified) is not dict or verified.get('supported') is not True:
            raise ValueError('operation_native_unavailable')

    def _begin(self, principal, payload: dict, event_key: str) -> dict:
        brain = trial_records._brain(principal)
        require_product_store(self.assets, principal)
        with self._reading() as db:
            earlier = self._earlier_answer(db, principal, brain, payload, event_key)
            if earlier is not None:
                return earlier
            current = self._permission(db, principal, payload)
        grant = current['authorization']
        generation = payload['expected_generation']
        _ensure(
            grant['experiment_generation'] == generation,
            'compose_permission_generation_changed',
        )
        self._open()
        self._verify_native(principal, brain, payload, event_key, current)
        self._open()
        with self._writing() as db:
            earlier = self._earlier_answer(db, principal, brain, payload, event_key)
            if earlier is not None:
                return earlier
            _ensure(
                self._permission(db, principal, payload) == current, 'compose_admission_changed'
            )
            admitted = current['data']
            operation = self.execution.records._create_in(
                db,
                principal,
                _operation_request(grant, admitted),
                grant['input_hash'],
                expected_generation=generation,
                event_key=_keyed('compose-operation-', [brain, event_key]),
            )
            started = dict(
                authorization_id=grant['authorization_id'],
                experiment_id=grant['experiment_id'],
                operation_id=operation['operation_id'],
                input_hash=grant['input_hash'],
                generation=generation + 1,
            )
            start = self._start_key(brain, event_key)
            self.assets._event(db, principal, start, _START_KIND, payload, started)
            created = self.execution._row(db, principal, started['operation_id'])
            after = self._permission(db, principal, payload, operation=created)
            _ensure(
                after['data'] == admitted and after['authorization'] == grant,
                'compose_admission_changed',
            )
            self._open()
            return dict(started, data=admitted)

    # --- phase 2: results --------------------------------------------------------------------

    def _product(self, db, principal, operation_id):
        found = super()._product(db, principal, operation_id)
        if found['report']['version'] == 2:
            return found
        raise PermissionError('compose_native_result2_required')

    def _outcome(self, principal, payload: dict, event_key: str, identifier, status: str) -> dict:
        brain = trial_records._brain(principal)
        with self._writing() as db:
            require_product_store(self.assets, principal, connection=db)
            recorded = self._answered(db, brain, payload, event_key)
            if recorded is not None:
                return recorded
            operation = self.execution._row(db, principal, identifier)
            _ensure(
                operation['kind'] == 'compose' and operation['status'] in operation_schema.TERMINAL,
                'compose_operation_incomplete',
            )
            experiment = self.plans.records._row(db, brain, operation['experiment_id'])
            answer = dict(
                authorization_id=payload['authorization_id'],
                experiment_id=operation['experiment_id'],
                operation_id=identifier,
                status=status,
                candidates=[],
                generation=experiment['generation'],
                business_proof=False,
            )
            self.assets._event(db, principal, event_key, _EVENT_KIND, payload, answer)
            require_product_store(self.assets, principal, connection=db)
            return answer

    def _publish(
        self, principal, payload: dict, event_key: str, begun: dict, product: dict
    ) -> dict:
        brain = trial_records._brain(principal)
        authoring = self.plans.authoring
        with self._writing() as db:
            require_product_store(self.assets, principal, connection=db)
            recorded = self._answered(db, brain, payload, event_key)
            if recorded is not None:
                return recorded
            self._open()
            operation = self.execution._row(db, principal, begun['operation_id'])
            current = self._permission(db, principal, payload, operation=operation)
            grant = current['authorization']
            _ensure(
                current['data'] == begun['data']
                and product['row']['id'] == operation['id']
                and product['row']['input_hash'] == grant['input_hash']
                and self._product(db, principal, operation['id']) == product,
                'compose_product_changed',
            )
            output = protocol.parse_compose_output(product['raw'], current['data'])
            keep_base = output['keep_base']
            identifier = 'icomp_' + secrets.token_hex(12)
            stamp = time.time()
            document = candidates.decisions_document(identifier, grant, product, output)
            decisions = self.blobs.write(brain, generation_protocol.input_bytes(document))
            authoring_state = current['snapshot']['authoring']
            observed, raw = authoring.observe(principal, authoring_state['target'])
            draft = None
            if not keep_base:
                draft = candidates.prepare(
                    authoring,
                    db,
                    principal,
                    authoring_state,
                    observed,
                    raw,
                    output,
                    composition_id=identifier,
                    event_key=event_key,
                    stamp=stamp,
                )
            publication = dict(
                id=identifier,
                brain_id=brain,
                experiment_id=grant['experiment_id'],
                operation_id=operation['id'],
                result_id=product['record']['id'],
                authorization_id=grant['authorization_id'],
                input_hash=grant['input_hash'],
                basis_hash=grant['basis_hash'],
                output_hash=product['record']['blob_hash'],
                decisions_hash=decisions,
                decisions_blob_hash=decisions,
                outcome='keep_base' if keep_base else 'candidate',
                candidate_id=None if draft is None else draft['id'],
            )
            for name in _DRAFT_HASHES:
                publication[name] = None if draft is None else draft[name]
            publication['created_at'] = stamp
            _insert_row(db, 'improvement_compositions', publication)
            staged = (
                []
                if draft is None
                else [candidates.insert(authoring, db, principal, identifier, draft)]
            )
            answer = dict(
                authorization_id=grant['authorization_id'],
                experiment_id=grant['experiment_id'],
                operation_id=operation['id'],
                result_id=product['record']['id'],
                composition_id=identifier,
                status='keep_base' if keep_base else 'candidate_staged',
                candidates=staged,
                generation=begun['generation'] + 1,
                business_proof=False,
            )
            self.assets._event(db, principal, event_key, _EVENT_KIND, payload, answer)
            self._product_fence(db, principal, product)
            if draft is not None:
                proposal = authoring.records._row(db, brain, draft['id'])
                authoring.read_proposal(db, principal, proposal, authoring_state, observed, raw)
            # Every event, blob, product and source read, and the last source observation, is
            # done by now; what follows is only the SQL compare-and-set on product, input,
            # consent and domain.
            final = self._permission(db, principal, payload, operation=operation)
            _ensure(final == current, 'compose_publication_changed')
            self._product_fence(db, principal, product)
            self.permissions.inputs._fence(db, principal, final['snapshot'])
            request = json.loads(operation['request_json'])
            operation_permission(db, self.assets, principal, request, operation=operation)
            self._open()
            db.execute(_BUMP_GENERATION, (stamp, grant['experiment_id'], brain))
            return answer

    # --- the whole run -------------------------------------------------------------------------

    async def _compose(self, principal, payload: dict, event_key: str):
        begun = await trial_runner._settled_call(self._begin, principal, payload, event_key)
        replayed = begun.get('replay')
        if replayed is not None:
            return replayed
        operation_id = begun['operation_id']
        brain = trial_records._brain(principal)

        async def settle(status):
            return await trial_runner._settled_call(
                self._outcome, principal, payload, event_key, operation_id, status
            )

        try:
            self._open()
            native_key = _keyed('compose-native-', [brain, event_key])
            await self.tasks.start(
                principal, operation_id, expected_generation=1, event_key=native_key
            )
            joined = await self.tasks.join(principal, operation_id)
            self._open()
            failure, product = await self._usable_product(principal, operation_id, joined, begun)
            if failure is not None:
                return await settle(failure)
            return await trial_runner._settled_call(
                self._publish, principal, payload, event_key, begun, product
            )
        finally:
            if self._closed:
                await self._cancel_unfinished(principal, operation_id, brain)

    async def _usable_product(self, principal, operation_id, joined, begun):
        """(None, product) when the run produced a parseable product, else (status, None) with
        the outcome status that ends the run instead."""
        if joined['status'] != 'completed':
            return 'native_incomplete', None
        try:
            product = await trial_runner._settled_call(self._read_product, principal, operation_id)
        except PermissionError:
            return 'native_incomplete', None
        try:
            protocol.parse_compose_output(product['raw'], begun['data'])
        except _PARSE_FAILURES:
            return 'invalid_output', None
        return None, product

    async def _cancel_unfinished(self, principal, operation_id, brain):
        """On shutdown, cancel the composer operation unless it already reached an end state."""
        operation = await asyncio.to_thread(self.execution.get, principal, operation_id)
        if operation['status'] in operation_schema.TERMINAL:
            return
        await trial_runner._settled_call(
            self.execution.cancel,
            principal,
            operation_id,
            expected_generation=operation['generation'],
            event_key=_keyed('compose-close-', [brain, operation_id]),
        )

    async def compose(
        self, principal, authorization_id: str, *, expected_generation: int, event_key: str
    ) -> dict:
        self._bind()
        self._open()
        experiments._identifier(authorization_id)
        experiments._generation(expected_generation)
        if not _valid_event_key(event_key):
            raise ValueError('invalid_event_key')
        payload = dict(authorization_id=authorization_id, expected_generation=expected_generation)

        def run():
            return self._compose(principal, payload, event_key)

        return await self._run_owned(principal, authorization_id, event_key, payload, run)
