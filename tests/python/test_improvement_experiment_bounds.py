"""The experiment snapshot SQL at full size: row counts, bounded UNIONs, a limit per class.

These rows are structure only. They claim no execution and no lineage, which the small-scale
integration tests (lineage, calls, workspaces) cover. That way the size checks stay honest
without running 18000 models or faking real Trial evidence.

composed_bounds borrows setUp, load, snapshot and connection from this class.
"""

from _paths import ROOT, SERVER  # noqa: F401

import sqlite3
import unittest

from improvement_store import ConflictError
from improvement_execution_limits import (
    MAX_COMPARISON_TRIALS as COMPARISON_CAP,
    MAX_PREPARATION_TRIALS as PREPARATION_CAP,
    MAX_ROLE_OPERATIONS as ROLE_CAP,
    MAX_TRIAL_ATTEMPTS as ATTEMPT_CAP,
    MAX_TRIALS as TRIAL_CAP,
)
from improvement_experiment_service import ExperimentService

BRAIN = 'brain'
EXPERIMENT = 'experiment'
REQUEST = 'a' * 64
ATTEMPTS = (1, 2)

# Just the columns the snapshot query reads.
MINIMAL_SCHEMA = """
    CREATE TABLE improvement_schema(id INTEGER PRIMARY KEY,version INTEGER);
    INSERT INTO improvement_schema VALUES(1,6);
    CREATE TABLE improvement_trials(id TEXT,brain_id TEXT,status TEXT,generation INTEGER,attempt INTEGER,request_hash TEXT);
    CREATE TABLE improvement_experiment_trial_links(trial_id TEXT,brain_id TEXT,experiment_id TEXT,request_hash TEXT,cell_position INTEGER,comparison_id TEXT);
    CREATE TABLE improvement_preparation_trial_links(trial_id TEXT,brain_id TEXT,experiment_id TEXT,request_hash TEXT,cell_position INTEGER,preparation_id TEXT);
    CREATE TABLE improvement_trial_attempts(trial_id TEXT,brain_id TEXT,attempt INTEGER,status TEXT,call_id INTEGER,engine_at REAL);
    CREATE TABLE agent_calls(id INTEGER,status TEXT,engine_at REAL,brain_id TEXT,purpose TEXT,reason_ref TEXT,mirror_ref TEXT,attempt INTEGER,context_ref TEXT);
    CREATE TABLE improvement_operations(id TEXT,brain_id TEXT,experiment_id TEXT);
    CREATE TABLE improvement_operation_attempts(operation_id TEXT,brain_id TEXT,attempt INTEGER);
"""
# A changed value per agent_calls column that must stop the call counting as this trial's.
FOREIGN_CALL_VALUES = [
    ('purpose', 'interactive'),
    ('mirror_ref', 'improvement_trial:another_trial'),
    ('context_ref', 'improvement:another_experiment'),
    ('attempt', 9),
    ('reason_ref', 'improvement_trial:trial_0:attempt:2'),
]


def trial(n):
    return f'trial_{n}'


def call_number(n, attempt):
    return 2 * n + attempt


def trial_rows(count):
    return [(trial(n), BRAIN, 'cancelled', 2, 2, REQUEST) for n in range(count)]


def link_rows(numbers, kind):
    start = numbers.start
    return [(trial(n), BRAIN, EXPERIMENT, REQUEST, n - start, kind) for n in numbers]


def attempt_rows(count):
    rows = []
    for n in range(count):
        for attempt in ATTEMPTS:
            rows.append((trial(n), BRAIN, attempt, 'cancelled', call_number(n, attempt), None))
    return rows


def call_rows(count):
    rows = []
    for n in range(count):
        for attempt in ATTEMPTS:
            reason = f'improvement_trial:{trial(n)}:attempt:{attempt}'
            mirror = f'improvement_trial:{trial(n)}'
            rows.append(
                (
                    call_number(n, attempt),
                    'refunded',
                    None,
                    BRAIN,
                    'improve_probe',
                    reason,
                    mirror,
                    attempt,
                    'improvement:experiment',
                )
            )
    return rows


class ExperimentBoundsTests(unittest.TestCase):
    def setUp(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript(MINIMAL_SCHEMA)
        self.connection = db

    def fill(self, table, rows):
        if not rows:
            return
        marks = ','.join('?' for _ in rows[0])
        self.connection.executemany(f'INSERT INTO {table} VALUES({marks})', rows)

    def load(self, comparison=COMPARISON_CAP, preparation=PREPARATION_CAP):
        """Cancelled trials with two refunded attempts each.

        Trials below `comparison` are comparison cells and the remainder preparation cells.
        """
        count = comparison + preparation
        self.fill('improvement_trials', trial_rows(count))
        self.fill(
            'improvement_experiment_trial_links', link_rows(range(0, comparison), 'comparison')
        )
        self.fill(
            'improvement_preparation_trial_links',
            link_rows(range(comparison, count), 'preparation'),
        )
        self.fill('improvement_trial_attempts', attempt_rows(count))
        self.fill('agent_calls', call_rows(count))

    def snapshot(self):
        return ExperimentService._snapshot(None, self.connection, BRAIN, EXPERIMENT)

    def refused(self):
        with self.assertRaises(ConflictError):
            self.snapshot()

    def test_the_full_scope_holds_18000_distinct_trials_and_all_36000_attempts(self):
        self.load()
        trial_links, attempts, *roles = self.snapshot()
        self.assertEqual(len(trial_links), TRIAL_CAP)
        self.assertEqual(len({row['trial_id'] for row in trial_links}), TRIAL_CAP)
        self.assertEqual(len(attempts), ATTEMPT_CAP)
        prepared = [row for row in trial_links if 'preparation_id' in row]
        self.assertEqual(len(prepared), PREPARATION_CAP)
        self.assertEqual(tuple(roles), ([], []))

    def test_one_comparison_cell_cannot_be_traded_for_an_extra_preparation_cell(self):
        # The total matches a full load, yet preparation sits one above its own cap.
        self.load(comparison=COMPARISON_CAP - 1, preparation=PREPARATION_CAP + 1)
        self.refused()

    def test_too_many_comparisons_are_refused_even_inside_the_combined_total(self):
        self.load(comparison=COMPARISON_CAP + 1, preparation=PREPARATION_CAP - 1)
        self.refused()

    def test_an_extra_attempt_or_extra_roles_are_refused_rather_than_cut_off(self):
        self.load()
        db = self.connection
        db.execute(
            "INSERT INTO improvement_trial_attempts VALUES('trial_0','brain',3,'cancelled',1,NULL)"
        )
        self.refused()
        db.execute('DELETE FROM improvement_trial_attempts WHERE attempt=3')

        roles = [(f'role_{n}', BRAIN, EXPERIMENT) for n in range(ROLE_CAP + 1)]
        self.fill('improvement_operations', roles)
        self.refused()

    def test_a_call_with_another_purpose_or_execution_does_not_count(self):
        self.load(comparison=1, preparation=1)
        db = self.connection
        for column, foreign in FOREIGN_CALL_VALUES:
            kept = db.execute(f'SELECT {column} FROM agent_calls WHERE id=1').fetchone()[0]
            db.execute(f'UPDATE agent_calls SET {column}=? WHERE id=1', (foreign,))
            with self.subTest(field=column):
                self.refused()
            db.execute(f'UPDATE agent_calls SET {column}=? WHERE id=1', (kept,))


if __name__ == '__main__':
    unittest.main()
