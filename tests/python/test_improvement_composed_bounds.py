"""How big the stop/drain scope may grow now that compose exists. Nothing runs or gets readied.

The in-memory tables of experiment_bounds give only SQL rows. Each request still goes through the
real OperationRecords parser, while no operation, provider or qualification step is started.
"""

from _paths import ROOT, SERVER  # noqa: F401

import unittest
from types import SimpleNamespace

from improvement_store import ConflictError, _hash, _json
from improvement_experiment_service import ExperimentService
from improvement_operation_records import OperationRecords
import test_improvement_experiment_bounds as bounds_fixture

INPUT = 'a' * 64
# Operation columns the parser reads that the small fixture schema does not create.
EXTRA_COLUMNS = {
    'request_json': 'TEXT',
    'request_hash': 'TEXT',
    'context_id': 'TEXT',
    'kind': 'TEXT',
    'role': 'TEXT',
    'purpose': 'TEXT',
    'candidate_id': 'TEXT',
    'parent_id': 'TEXT',
    'input_hash': 'TEXT',
    'input_blob_hash': 'TEXT',
    'status': 'TEXT',
    'generation': 'INTEGER',
    'attempt': 'INTEGER',
    'created_at': 'REAL',
}
MIRRORED = ['context_id', 'kind', 'role', 'purpose', 'candidate_id', 'parent_id', 'input_hash']
REVIEWER = ('semantic', 'semantic_reviewer', 'improve_evaluate')
# Order matters. Six roles fit (propose, repair, compose and three reviewers); a fourth
# reviewer in seventh place is one too many.
ROLES = [
    ('propose', 'improver', 'improve_propose'),
    ('repair', 'improver', 'improve_propose'),
    ('compose', 'composer', 'improve_compose'),
    REVIEWER,
    REVIEWER,
    REVIEWER,
    REVIEWER,
]


def request_for(index):
    kind, role, purpose = ROLES[index]
    body = dict(
        version=2 if kind == 'compose' else 1,
        experiment_id='experiment',
        context_id='context',
        definition_hash='b' * 64,
        kind=kind,
        role=role,
        purpose=purpose,
        candidate_id=f'candidate_{index}' if kind == 'semantic' else None,
        parent_id='operation_0' if kind == 'repair' else None,
        input_hash=INPUT,
    )
    if purpose == 'improve_compose':
        body['compose_authorization_id'] = 'synthetic_sql_consent'
    return body


def pending_row(index):
    body = request_for(index)
    row = dict(
        id=f'operation_{index}',
        brain_id='brain',
        experiment_id='experiment',
        request_json=_json(body),
        request_hash=_hash(body),
    )
    row.update((name, body[name]) for name in MIRRORED)
    row.update(input_blob_hash=INPUT, status='pending', generation=1, attempt=0, created_at=1.0)
    return row


class ComposedBoundsTests(unittest.TestCase):
    def fresh_tables(self):
        bench = bounds_fixture.ExperimentBoundsTests()
        bench.setUp()
        self.addCleanup(bench.doCleanups)
        return bench

    def scope_or_fail(self, read, reason):
        """The scope `read` returns; a ConflictError there fails the test with `reason`."""
        try:
            return read()
        except ConflictError:
            self.fail(reason)

    def test_stop_scope_fits_three_tuning_comparisons_plus_the_selected_final(self):
        bench = self.fresh_tables()
        bench.load(comparison=16000, preparation=2000)
        trial_links, trial_attempts, role_rows, role_attempt_rows = self.scope_or_fail(
            bench.snapshot, 'Three tuning comparisons and the selected final must fit the drain'
        )
        self.assertEqual(len(trial_links), 18000)
        self.assertEqual(len({entry['trial_id'] for entry in trial_links}), 18000)
        self.assertEqual(len(trial_attempts), 36000)
        self.assertEqual((role_rows, role_attempt_rows), ([], []))

        # A single extra linked trial pushes the scope past its limit.
        db = bench.connection
        db.execute(
            "INSERT INTO improvement_experiment_trial_links VALUES('extra','brain','experiment',?,0,'extra')",
            (INPUT,),
        )
        db.execute(
            "INSERT INTO improvement_trials VALUES('extra','brain','cancelled',2,0,?)", (INPUT,)
        )
        with self.assertRaises(ConflictError):
            bench.snapshot()

    def test_stop_scope_reads_six_roles_whole_and_refuses_a_seventh(self):
        db = self.fresh_tables().connection
        for name, sql_type in EXTRA_COLUMNS.items():
            db.execute(f'ALTER TABLE improvement_operations ADD COLUMN {name} {sql_type}')

        def add(index):
            row = pending_row(index)
            names = ','.join(row)
            marks = ','.join('?' * len(row))
            db.execute(
                f'INSERT INTO improvement_operations({names}) VALUES({marks})', list(row.values())
            )

        def read_scope():
            return ExperimentService._snapshot(owner, db, 'brain', 'experiment')

        for n in range(6):
            add(n)
        # The real parser reads the pending rows. With no attempts, nothing would ever reach
        # an executor.
        owner = SimpleNamespace(execution=SimpleNamespace(records=OperationRecords))
        scope = self.scope_or_fail(
            read_scope, 'Propose, repair, compose and three reviewers must all fit the drain'
        )
        self.assertEqual([entry['id'] for entry in scope[2]], [f'operation_{i}' for i in range(6)])
        self.assertEqual(scope[3], [])

        add(6)
        with self.assertRaises(ConflictError):
            read_scope()


if __name__ == '__main__':
    unittest.main()
