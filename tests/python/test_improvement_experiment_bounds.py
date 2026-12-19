"""Experiment snapshot SQL at full size: row counts, bounded UNIONs and per-class limits.

The rows here are bare structure. They claim no execution and no lineage; that small
scale integration (lineage, calls, workspaces) has its own tests. This keeps the size
checks honest without running 18000 models or faking production Trial evidence.

composed_bounds borrows setUp, load, snapshot and connection from this class.
"""

from _paths import ROOT, SERVER  # noqa: F401

import sqlite3
import unittest

import improvement_store as IM
from improvement_execution_limits import (
    MAX_COMPARISON_TRIALS,
    MAX_PREPARATION_TRIALS,
    MAX_TRIALS,
    MAX_TRIAL_ATTEMPTS,
    MAX_ROLE_OPERATIONS,
)
from improvement_experiment_service import ExperimentService

BRAIN = 'brain'
EXPERIMENT = 'experiment'
REQUEST_HASH = 'a' * 64
ATTEMPTS_PER_TRIAL = (1, 2)

# Only the columns the snapshot query reads.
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


def _trial_id(number):
    return f'trial_{number}'


def _call_id(number, attempt):
    return number * 2 + attempt


def _call_row(number, attempt):
    return (
        _call_id(number, attempt),
        'refunded',
        None,
        BRAIN,
        'improve_probe',
        f'improvement_trial:trial_{number}:attempt:{attempt}',
        f'improvement_trial:trial_{number}',
        attempt,
        'improvement:experiment',
    )


class ExperimentBoundsTests(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(':memory:')
        self.connection.row_factory = sqlite3.Row
        self.addCleanup(self.connection.close)
        self.connection.executescript(MINIMAL_SCHEMA)

    def insert(self, table, rows):
        placeholders = ','.join('?' * len(rows[0]))
        self.connection.executemany(f'INSERT INTO {table} VALUES({placeholders})', rows)

    def load(self, comparison=MAX_COMPARISON_TRIALS, preparation=MAX_PREPARATION_TRIALS):
        """Fill the tables with cancelled trials, each with two refunded attempts.

        Trials 0..comparison-1 are comparison cells; the rest are preparation cells.
        """
        total = comparison + preparation
        numbers = range(total)
        self.insert(
            'improvement_trials',
            [(_trial_id(n), BRAIN, 'cancelled', 2, 2, REQUEST_HASH) for n in numbers],
        )
        link_ranges = (
            ('improvement_experiment_trial_links', range(0, comparison), 'comparison'),
            ('improvement_preparation_trial_links', range(comparison, total), 'preparation'),
        )
        for table, members, cell_kind in link_ranges:
            if not members:
                continue
            first = members.start
            self.insert(
                table,
                [
                    (_trial_id(n), BRAIN, EXPERIMENT, REQUEST_HASH, n - first, cell_kind)
                    for n in members
                ],
            )
        self.insert(
            'improvement_trial_attempts',
            [
                (_trial_id(n), BRAIN, attempt, 'cancelled', _call_id(n, attempt), None)
                for n in numbers
                for attempt in ATTEMPTS_PER_TRIAL
            ],
        )
        self.insert(
            'agent_calls',
            [_call_row(n, attempt) for n in numbers for attempt in ATTEMPTS_PER_TRIAL],
        )

    def snapshot(self):
        return ExperimentService._snapshot(None, self.connection, BRAIN, EXPERIMENT)

    def test_exact_full_scope_includes_18000_distinct_attempts_and_all_36000_attempts(self):
        self.load()
        links, attempts, *role_parts = self.snapshot()
        self.assertEqual(len(links), MAX_TRIALS)
        self.assertEqual(len({link['trial_id'] for link in links}), MAX_TRIALS)
        self.assertEqual(len(attempts), MAX_TRIAL_ATTEMPTS)
        self.assertEqual(sum('preparation_id' in link for link in links), MAX_PREPARATION_TRIALS)
        self.assertEqual(tuple(role_parts), ([], []))

    def test_separate_scope_limits_cannot_trade_one_comparison_cell_for_preparation(self):
        # Same total as the full load, but preparation is one over its own limit.
        self.load(comparison=MAX_COMPARISON_TRIALS - 1, preparation=MAX_PREPARATION_TRIALS + 1)
        with self.assertRaises(IM.ConflictError):
            self.snapshot()

    def test_comparison_overflow_rejects_even_when_total_is_within_combined_limit(self):
        self.load(comparison=MAX_COMPARISON_TRIALS + 1, preparation=MAX_PREPARATION_TRIALS - 1)
        with self.assertRaises(IM.ConflictError):
            self.snapshot()

    def test_additional_attempt_and_additional_role_records_reject_instead_of_truncating(self):
        self.load()
        self.connection.execute(
            "INSERT INTO improvement_trial_attempts VALUES('trial_0','brain',3,'cancelled',1,NULL)"
        )
        with self.assertRaises(IM.ConflictError):
            self.snapshot()
        self.connection.execute('DELETE FROM improvement_trial_attempts WHERE attempt=3')

        one_too_many_roles = range(MAX_ROLE_OPERATIONS + 1)
        self.insert(
            'improvement_operations', [(f'role_{n}', BRAIN, EXPERIMENT) for n in one_too_many_roles]
        )
        with self.assertRaises(IM.ConflictError):
            self.snapshot()

    def test_actual_call_scope_cannot_be_replaced_by_another_purpose_or_execution(self):
        self.load(comparison=1, preparation=1)
        foreign_values = (
            ('purpose', 'interactive'),
            ('mirror_ref', 'improvement_trial:another_trial'),
            ('context_ref', 'improvement:another_experiment'),
            ('attempt', 9),
            ('reason_ref', 'improvement_trial:trial_0:attempt:2'),
        )
        for column, foreign in foreign_values:
            original = self.connection.execute(
                'SELECT ' + column + ' FROM agent_calls WHERE id=1'
            ).fetchone()[0]
            self.connection.execute(
                'UPDATE agent_calls SET ' + column + '=? WHERE id=1', (foreign,)
            )
            with self.subTest(field=column), self.assertRaises(IM.ConflictError):
                self.snapshot()
            self.connection.execute(
                'UPDATE agent_calls SET ' + column + '=? WHERE id=1', (original,)
            )


if __name__ == '__main__':
    unittest.main()
