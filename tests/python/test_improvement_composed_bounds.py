"""Size limits of the stop/drain scope once compose exists; nothing is executed or readied.

The in-memory table fixture from experiment_bounds only supplies SQL rows. The real
OperationRecords parser still reads each request; no operation, provider or
qualification step runs.
"""

from _paths import ROOT, SERVER  # noqa: F401

import unittest
from types import SimpleNamespace

import improvement_store as IM
from improvement_experiment_service import ExperimentService
from improvement_operation_records import OperationRecords
import test_improvement_experiment_bounds as bounds_fixture

REQUEST_HASH = 'a' * 64

# Columns the operation parser needs that the minimal fixture schema leaves out.
OPERATION_COLUMNS = (
    ('request_json', 'TEXT'),
    ('request_hash', 'TEXT'),
    ('context_id', 'TEXT'),
    ('kind', 'TEXT'),
    ('role', 'TEXT'),
    ('purpose', 'TEXT'),
    ('candidate_id', 'TEXT'),
    ('parent_id', 'TEXT'),
    ('input_hash', 'TEXT'),
    ('input_blob_hash', 'TEXT'),
    ('status', 'TEXT'),
    ('generation', 'INTEGER'),
    ('attempt', 'INTEGER'),
    ('created_at', 'REAL'),
)
COPIED_FROM_REQUEST = (
    'context_id',
    'kind',
    'role',
    'purpose',
    'candidate_id',
    'parent_id',
    'input_hash',
)
# Index order matters: six fit (propose, repair, compose, three reviewers), the seventh
# (a fourth reviewer) is one too many.
ROLE_SEQUENCE = [
    ('propose', 'improver', 'improve_propose'),
    ('repair', 'improver', 'improve_propose'),
    ('compose', 'composer', 'improve_compose'),
] + [('semantic', 'semantic_reviewer', 'improve_evaluate')] * 4


def operation_request(position):
    kind, role, purpose = ROLE_SEQUENCE[position]
    request = {
        'version': 2 if kind == 'compose' else 1,
        'experiment_id': 'experiment',
        'context_id': 'context',
        'definition_hash': 'b' * 64,
        'kind': kind,
        'role': role,
        'purpose': purpose,
        'candidate_id': 'candidate_' + str(position) if kind == 'semantic' else None,
        'parent_id': 'operation_0' if kind == 'repair' else None,
        'input_hash': REQUEST_HASH,
    }
    if kind == 'compose':
        request['compose_authorization_id'] = 'synthetic_sql_consent'
    return request


def pending_operation_row(position):
    request = operation_request(position)
    return {
        'id': 'operation_' + str(position),
        'brain_id': 'brain',
        'experiment_id': 'experiment',
        'request_json': IM._json(request),
        'request_hash': IM._hash(request),
        **{column: request[column] for column in COPIED_FROM_REQUEST},
        'input_blob_hash': REQUEST_HASH,
        'status': 'pending',
        'generation': 1,
        'attempt': 0,
        'created_at': 1.0,
    }


class ComposedBoundsTests(unittest.TestCase):
    def tables(self):
        tables = bounds_fixture.ExperimentBoundsTests()
        tables.setUp()
        self.addCleanup(tables.doCleanups)
        return tables

    def test_halt_scope_keeps_all_three_tuning_comparisons_and_selected_last(self):
        tables = self.tables()
        tables.load(comparison=16000, preparation=2000)
        try:
            links, attempts, roles, role_attempts = tables.snapshot()
        except IM.ConflictError:
            self.fail('Valid three tuning plus selected-final scope is refused before drain')
        self.assertEqual(len(links), 18000)
        self.assertEqual(len({link['trial_id'] for link in links}), 18000)
        self.assertEqual(len(attempts), 36000)
        self.assertEqual((roles, role_attempts), ([], []))

        # One more linked trial goes over the limit.
        tables.connection.execute(
            "INSERT INTO improvement_experiment_trial_links VALUES('extra','brain','experiment',?,0,'extra')",
            (REQUEST_HASH,),
        )
        tables.connection.execute(
            "INSERT INTO improvement_trials VALUES('extra','brain','cancelled',2,0,?)",
            (REQUEST_HASH,),
        )
        with self.assertRaises(IM.ConflictError):
            tables.snapshot()

    def test_halt_scope_reads_six_roles_without_truncation_and_refuses_seventh(self):
        connection = self.tables().connection
        for column, column_type in OPERATION_COLUMNS:
            connection.execute(
                'ALTER TABLE improvement_operations ADD COLUMN ' + column + ' ' + column_type
            )

        def insert_operation(position):
            row = pending_operation_row(position)
            columns = ','.join(row)
            placeholders = ','.join('?' for _ in row)
            connection.execute(
                f'INSERT INTO improvement_operations({columns}) VALUES({placeholders})',
                tuple(row.values()),
            )

        for position in range(6):
            insert_operation(position)
        # The real parser reads these pending rows; with zero attempts nothing would
        # ever be handed to an executor.
        service = SimpleNamespace(execution=SimpleNamespace(records=OperationRecords))
        try:
            snapshot = ExperimentService._snapshot(service, connection, 'brain', 'experiment')
        except IM.ConflictError:
            self.fail('Propose, repair, compose and three reviewers cannot all reach drain')
        self.assertEqual(
            [role['id'] for role in snapshot[2]],
            ['operation_' + str(position) for position in range(6)],
        )
        self.assertEqual(snapshot[3], [])

        insert_operation(6)
        with self.assertRaises(IM.ConflictError):
            ExperimentService._snapshot(service, connection, 'brain', 'experiment')


if __name__ == '__main__':
    unittest.main()
