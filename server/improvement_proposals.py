"""The owned proposal workflow, with at most one repair, over the real native role rows and the
A staging rows."""

import asyncio
import time
from contextlib import closing

import improvement_store as IM
from improvement_experiments import _generation, _identifier
from improvement_generation_protocol import input_bytes, parse_generation_output
from improvement_improver_inputs import ImproverInputs
from improvement_operation_adapter import ClaudeOperationAdapter
from improvement_operation_schema import TERMINAL, assert_installed
from improvement_trial_records import _brain
from improvement_trial_runner import _settled_call
from improvement_role_workflow import RoleWorkflow

_GENERATE = 'proposal_generate'
_GENERATE_START = 'proposal_generate_start'
_SEALED_QUERY = (
    'SELECT 1 FROM improvement_experiment_selections' ' WHERE experiment_id=? AND brain_id=?'
)
_SLOTS_QUERY = (
    'SELECT id,ordinal FROM improvement_skill_candidates'
    ' WHERE experiment_id=? AND brain_id=? ORDER BY ordinal'
)
_TRACE_QUERY = (
    'SELECT * FROM improvement_trial_observations'
    ' WHERE trial_id=? AND brain_id=? AND attempt=? ORDER BY sequence'
)
_PUBLICATION_ROW = 'INSERT INTO improvement_proposal_publications VALUES(?,?,?,?,?,?)'
_GENERATED_ROW = 'INSERT INTO improvement_generated_candidates VALUES(?,?,?,?,?,?,?)'
_BUMP_GENERATION = (
    'UPDATE improvement_experiments SET generation=generation+1,updated_at=?'
    ' WHERE id=? AND brain_id=?'
)
# What a malformed generation output can raise while it is parsed.
_UNPARSEABLE = (ValueError, TypeError, PermissionError, KeyError, UnicodeError, RecursionError)


def _product_query(table: str) -> str:
    return f'SELECT * FROM improvement_trial_{table} WHERE trial_id=? AND brain_id=? AND attempt=?'


def _rows(db, query, args) -> list:
    return [dict(found) for found in db.execute(query, args)]


def _one(db, query, args):
    found = db.execute(query, args).fetchone()
    return None if found is None else dict(found)


def _conflict(code: str):
    raise IM.ConflictError(code)


def _repair_request(data, product) -> dict:
    """The input of the single structural repair of an invalid generation."""
    parent = product['row']
    return {
        'version': 1,
        'kind': 'authorized_structural_repair',
        'authorized_input': data,
        'candidate_limit': data['candidate_limit'],
        'invalid_output': product['raw'],
        'invalid_artifact_hash': product['report']['artifact']['hash'],
        'validation_code': 'invalid_generation_structure',
        'parent_operation_id': parent['id'],
        'parent_result_id': product['record']['id'],
    }


def _operation_request(experiment, context, definition, kind, parent, input_hash) -> dict:
    return {
        'version': 1,
        'experiment_id': experiment,
        'context_id': context,
        'definition_hash': definition,
        'kind': kind,
        'role': 'improver',
        'purpose': 'improve_propose',
        'candidate_id': None,
        'parent_id': parent,
        'input_hash': input_hash,
    }


def _scoped(brain, event_key, *more) -> str:
    return IM._hash([brain, event_key, *more])


class ProposalService(RoleWorkflow):
    _product_kinds = frozenset({'propose', 'repair'})

    def __init__(self, execution_service, task_runner):
        super().__init__(execution_service, task_runner)
        self.inputs = ImproverInputs(self.plans)

    @staticmethod
    def _start_key(brain, key):
        return 'proposal-start-' + _scoped(brain, key)

    # ---- Fences -----------------------------------------------------------------------------
    def _experiment_fence(self, db, brain, value, generation):
        records = self.plans.records
        row = records._row(db, brain, value['experiment_id'])
        moved = (
            row['phase'] != 'proposing'
            or row['generation'] != generation
            or row['definition_hash'] != IM._hash(value)
        )
        if moved:
            _conflict('proposal_experiment_changed')
        records._bound_in(db, brain, value, value['context_generation'])
        self.inputs._holdout(db, brain, value['case_set_id'])
        if db.execute(_SEALED_QUERY, (row['id'], brain)).fetchone():
            _conflict('experiment_sealed')
        return row

    def _evidence_fence(self, db, brain, state):
        pairs = zip(state['completion']['result_refs'], state['evidence'])
        for pointer, kept in pairs:
            trial = (pointer['trial_id'], brain, pointer['attempt'])
            if _rows(db, _TRACE_QUERY, trial) != kept['trace']:
                _conflict('proposal_tuning_trace_changed')
            for table in ('artifacts', 'receipts'):
                if _one(db, _product_query(table), trial) != kept[table]:
                    _conflict('proposal_tuning_product_changed')

    def _fence(self, db, owner, state, generation, *, candidates=None):
        """The last check, SQL only, made after the final slow native, blob or source read."""
        self._open()
        assert_installed(db)
        brain = _brain(owner)
        row = self._experiment_fence(db, brain, state['prepared'][0], generation)
        preparation = self.inputs.preparation._completion_snapshot(db, brain, state['preparation'])
        if preparation != (state['links'], state['attempts']):
            _conflict('proposal_preparation_changed')
        wanted = state['candidates'] if candidates is None else candidates
        if _rows(db, _SLOTS_QUERY, (row['id'], brain)) != wanted:
            _conflict('proposal_slots_changed')
        self._evidence_fence(db, brain, state)

    def _inputs_unchanged(self, db, owner, payload, state, binding):
        expected = payload['expected_generation']
        fresh = self.inputs._snapshot(db, owner, payload['experiment_id'], expected)
        if fresh != state:
            _conflict('proposal_input_changed')
        self.plans.host._snapshot_observe(owner, binding)
        self._fence(db, owner, state, expected)

    def _earlier(self, db, brain, event_key, payload):
        """(finished replay, recorded start): the first found ends the lookup."""
        done = self.assets._replay(db, brain, event_key, _GENERATE, payload)
        if done is not None:
            return done, None
        start_key = self._start_key(brain, event_key)
        return None, self.assets._replay(db, brain, start_key, _GENERATE_START, payload)

    # ---- Starting ---------------------------------------------------------------------------
    def _first_look(self, owner, payload, event_key):
        """A replay to return as it is, or the input state to build the proposal from."""
        brain = _brain(owner)
        with closing(self.store._conn()) as db:
            done, started = self._earlier(db, brain, event_key, payload)
            if done is not None:
                return {'replay': done}, None
            if started is not None:
                # A request that was interrupted, or is history, gives no authority to resume.
                row = self.execution._row(db, owner, started['operation_id'])
                recorded = {
                    **started,
                    'status': 'operation_recorded',
                    'operation_status': row['status'],
                }
                return {'replay': recorded}, None
            assert_installed(db)
            state = self.inputs._snapshot(
                db, owner, payload['experiment_id'], payload['expected_generation']
            )
            return None, state

    def _admit_native(self, owner, payload, event_key, state, built):
        binding = state['prepared'][1]

        def native_current(db, joined):
            for _pass in range(2):
                self._open()
                self._inputs_unchanged(db, owner, payload, state, binding)
            return 'allow'

        scope = {
            'version': 1,
            'kind': 'proposal_generation_admission',
            'brain_id': _brain(owner),
            'event_key_hash': IM._hash(event_key),
            'request_hash': IM._hash(payload),
            'authority_hash': IM._hash([state['prepared'][0], built['input_hash']]),
        }
        native = ClaudeOperationAdapter(binding['engine_config'])
        native.bind_native_authority(
            self.assets, owner, scope_hash=IM._hash(scope), current=native_current
        )
        verdict = native.verify()
        if type(verdict) is not dict or verdict.get('supported') is not True:
            raise ValueError('operation_native_unavailable')
        self.plans.host._snapshot_observe(owner, binding)

    def _record_start(self, owner, payload, event_key, state, built):
        brain = _brain(owner)
        expected = payload['expected_generation']
        with self.store._Tx(self.store) as db:
            done, started = self._earlier(db, brain, event_key, payload)
            if done is not None:
                return {'replay': done}
            if started is not None:
                return {'replay': {**started, 'status': 'operation_recorded'}}
            self._inputs_unchanged(db, owner, payload, state, state['prepared'][1])
            request = _operation_request(
                payload['experiment_id'],
                built['data']['context_id'],
                built['data']['definition_hash'],
                'propose',
                None,
                built['input_hash'],
            )
            operation = self.execution.records._create_in(
                db,
                owner,
                request,
                built['input_blob_hash'],
                expected_generation=expected,
                event_key='proposal-operation-' + _scoped(brain, event_key),
            )['operation_id']
            moved_to = expected + 1
            start = {
                'experiment_id': payload['experiment_id'],
                'operation_id': operation,
                'input_hash': built['input_hash'],
                'generation': moved_to,
            }
            self.assets._event(
                db,
                owner,
                self._start_key(brain, event_key),
                _GENERATE_START,
                payload,
                start,
            )
            return {
                'state': state,
                'data': built['data'],
                'operation_id': operation,
                'generation': moved_to,
            }

    def _begin(self, owner, payload, event_key):
        replay, state = self._first_look(owner, payload, event_key)
        if replay is not None:
            return replay
        built = self.inputs.build(
            owner, payload['experiment_id'], expected_generation=payload['expected_generation']
        )
        self._open()
        self._admit_native(owner, payload, event_key, state, built)
        return self._record_start(owner, payload, event_key, state, built)

    # ---- The one repair ---------------------------------------------------------------------
    def _repair(self, owner, opened, product, event_key):
        self._open()
        state = opened['state']
        brain, value = _brain(owner), state['prepared'][0]
        repair = _repair_request(opened['data'], product)
        stored = self.blobs.write(brain, input_bytes(repair))
        self.plans.host._snapshot_observe(owner, state['prepared'][1])
        parent = product['row']['id']
        with self.store._Tx(self.store) as db:
            self._product_fence(db, owner, product)
            self._fence(db, owner, state, opened['generation'])
            request = _operation_request(
                value['experiment_id'],
                value['context_id'],
                IM._hash(value),
                'repair',
                parent,
                stored,
            )
            operation = self.execution.records._create_in(
                db,
                owner,
                request,
                stored,
                expected_generation=opened['generation'],
                event_key='proposal-repair-' + _scoped(brain, event_key),
            )['operation_id']
            basis = {
                'operation_id': operation,
                'result_id': product['record']['id'],
                'artifact_hash': repair['invalid_artifact_hash'],
                'input_hash': stored,
            }
            self.assets._event(
                db,
                owner,
                'proposal-repair-basis-' + _scoped(brain, event_key),
                'proposal_repair_basis',
                {'parent_id': parent},
                basis,
            )
            return operation, opened['generation'] + 1

    # ---- Endings ----------------------------------------------------------------------------
    def _finish(self, db, owner, payload, event_key, result):
        earlier = self.assets._replay(db, _brain(owner), event_key, _GENERATE, payload)
        if earlier is None:
            self.assets._event(db, owner, event_key, _GENERATE, payload, result)
            return result
        return earlier

    def _outcome(self, owner, payload, event_key, identifier, status):
        with self.store._Tx(self.store) as db:
            if self.execution._row(db, owner, identifier)['status'] not in TERMINAL:
                _conflict('proposal_operation_incomplete')
            empty = {
                'experiment_id': payload['experiment_id'],
                'operation_id': identifier,
                'status': status,
                'candidates': [],
            }
            return self._finish(db, owner, payload, event_key, empty)

    @staticmethod
    def _expected_input(opened, product, basis):
        """The input the product must have been made from, or a conflict."""
        made = product['row']
        if made['kind'] == 'propose' and basis is None:
            if made['id'] != opened['operation_id']:
                _conflict('proposal_input_changed')
            return opened['data']
        if made['kind'] != 'repair' or basis is None:
            return _conflict('proposal_input_changed')
        first = basis['row']
        chained = (
            first['kind'] == 'propose'
            and first['id'] == opened['operation_id']
            and made['parent_id'] == first['id']
            and first['input_hash'] == IM._hash(opened['data'])
        )
        if not chained:
            _conflict('proposal_input_changed')
        return _repair_request(opened['data'], basis)

    def _products_fence(self, db, owner, product, basis):
        self._product_fence(db, owner, product)
        if basis is not None:
            self._product_fence(db, owner, basis)

    def _stage_all(self, db, owner, payload, event_key, state, batch, seen):
        observed, raw = seen
        brain = _brain(owner)
        staged = []
        for index, patch in enumerate(batch.get('patches', []), 1):
            staged.append(
                self.plans.authoring._stage_in(
                    db,
                    owner,
                    payload['experiment_id'],
                    patch,
                    event_key='generated-candidate-' + _scoped(brain, event_key, index),
                    state=state['authoring'],
                    observed=observed,
                    raw=raw,
                )
            )
        return staged

    def _write_publication(self, db, experiment, brain, product, batch, staged):
        made, record = product['row']['id'], product['record']['id']
        db.execute(
            _PUBLICATION_ROW, (experiment, brain, made, record, IM._hash(batch), time.time())
        )
        for item in staged:
            values = (
                experiment,
                brain,
                item['ordinal'],
                item['candidate_id'],
                made,
                record,
                time.time(),
            )
            db.execute(_GENERATED_ROW, values)
        db.execute(_BUMP_GENERATION, (time.time(), experiment, brain))

    def _publish(self, owner, payload, event_key, opened, product, batch, basis=None):
        state, brain = opened['state'], _brain(owner)
        wanted_input = self._expected_input(opened, product, basis)
        if product['row']['input_hash'] != IM._hash(wanted_input):
            _conflict('proposal_input_changed')
        binding = state['prepared'][1]
        self.plans.host._snapshot_observe(owner, binding)
        seen = self.plans.authoring.observe(owner, state['authoring']['target'])
        with self.store._Tx(self.store) as db:
            earlier = self.assets._replay(db, brain, event_key, _GENERATE, payload)
            if earlier is not None:
                return earlier
            self._fence(db, owner, state, opened['generation'])
            self._products_fence(db, owner, product, basis)
            if self._product(db, owner, product['row']['id']) != product:
                _conflict('proposal_product_changed')
            # Parsed again from the fenced product; the caller's parse is not trusted.
            parsed = parse_generation_output(product['raw'], opened['data'])
            staged = self._stage_all(db, owner, payload, event_key, state, parsed, seen)
            slots = state['candidates'] + [
                {'id': item['candidate_id'], 'ordinal': item['ordinal']} for item in staged
            ]
            self.plans.host._snapshot_observe(owner, binding)
            self._fence(db, owner, state, opened['generation'], candidates=slots)
            self._products_fence(db, owner, product, basis)
            experiment = payload['experiment_id']
            self._write_publication(db, experiment, brain, product, parsed, staged)
            published = {
                'experiment_id': experiment,
                'operation_id': product['row']['id'],
                'result_id': product['record']['id'],
                'status': 'proposals_staged' if staged else 'not_a_target_defect',
                'candidates': staged,
                'batch_hash': IM._hash(parsed),
                'generation': opened['generation'] + 1,
                'native_verdict': product['report']['verdict'],
                'business_proof': False,
            }
            return self._finish(db, owner, payload, event_key, published)

    # ---- The run ----------------------------------------------------------------------------
    async def _cancel_if_left(self, owner, identifier):
        # A slow admission may have committed after the snapshot tasks.close took.
        row = await asyncio.to_thread(self.execution.get, owner, identifier)
        if row['status'] in TERMINAL:
            return
        await _settled_call(
            self.execution.cancel,
            owner,
            identifier,
            expected_generation=row['generation'],
            event_key='proposal-close-' + IM._hash([_brain(owner), identifier]),
        )

    async def _run_native(self, owner, identifier, event_key, repair):
        self._open()
        await self.tasks.start(
            owner,
            identifier,
            expected_generation=1,
            event_key='proposal-native-' + _scoped(_brain(owner), event_key, repair),
        )
        result = await self.tasks.join(owner, identifier)
        self._open()
        return result['status'] == 'completed'

    async def _generate(self, owner, payload, event_key):
        opened = await _settled_call(self._begin, owner, payload, event_key)
        if 'replay' in opened:
            return opened['replay']
        operation, invalid = opened['operation_id'], None

        async def ending(status):
            return await _settled_call(self._outcome, owner, payload, event_key, operation, status)

        try:
            for second_try in (False, True):
                if not await self._run_native(owner, operation, event_key, second_try):
                    return await ending('native_incomplete')
                product = await _settled_call(self._read_product, owner, operation)
                try:
                    parsed = parse_generation_output(product['raw'], opened['data'])
                except _UNPARSEABLE:
                    if second_try:
                        return await ending('invalid_output')
                    invalid = product
                    operation, opened['generation'] = await _settled_call(
                        self._repair, owner, opened, product, event_key
                    )
                else:
                    return await _settled_call(
                        self._publish, owner, payload, event_key, opened, product, parsed, invalid
                    )
        finally:
            if self._closed:
                await self._cancel_if_left(owner, operation)

    async def generate(self, principal, experiment_id, *, expected_generation, event_key):
        self._bind()
        self._open()
        _brain(principal)
        _identifier(experiment_id)
        _generation(expected_generation)
        if type(event_key) is not str or not 8 <= len(event_key) <= 160:
            raise ValueError('invalid_event_key')
        payload = {'experiment_id': experiment_id, 'expected_generation': expected_generation}

        def factory():
            return self._generate(principal, payload, event_key)

        return await self._run_owned(principal, experiment_id, event_key, payload, factory)
