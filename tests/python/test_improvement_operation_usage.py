"""Role work (improver, semantic reviewer) is tracked by operation, not by Trial.

These tests walk an operation identity through the turn context, the call ledger and
the usage store, and check that it never leaks into the solver/Trial accounting.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import unittest

# Imported first on purpose: it points the state directories at a temp folder before
# any server module below is loaded.
import test_improvement_usage as fixtures
import improvement_usage as IU
import resonance_store as RS
import turn_context as TC
import usage_index as UI
import usage_store as US
from agent_ledger import CallLedger

EXPERIMENT = 'experiment-1'
CLI_PROVIDER = 'anthropic-cli'
UNPRICED_MODEL = 'unpriced-selected-model'
NATIVE_SOURCE = 'improvement-native-v1'
ROLES = ('improver', 'semantic_reviewer')

# Each entry turns an otherwise valid operation identity into one the context must reject:
# Trial/team fields mixed in, a purpose that does not fit the role, a bad attempt number,
# a path-like id, or flags that only the host may set.
REJECTED_CHANGES = (
    {'trial_id': None},
    {'team_id': None},
    {'case_id': 'invented-case'},
    {'repeat': 1},
    {'task_id': 'team-task'},
    {'turn_id': 'team-turn'},
    {'purpose': 'improve_probe'},
    {'role': 'solver'},
    {'purpose': 'improve_evaluate'},
    {'attempt': True},
    {'attempt': 0},
    {'attempt': 3},
    {'operation_id': '../outside'},
    {'execution_id': 'improvement_trial:invented'},
    {'learning_origin': 'production'},
    {'native_ready': True},
    {'cli_session_new': True},
)


def operation_identity(operation='operation-1', *, role='improver', **changes):
    """A well formed operation identity; keyword overrides replace or add fields."""
    if role == 'semantic_reviewer':
        purpose = 'improve_evaluate'
    else:
        purpose = 'improve_propose'
    identity = dict(
        experiment_id=EXPERIMENT,
        operation_id=operation,
        attempt=1,
        execution_id=f'improvement_operation:{operation}',
        role=role,
        purpose=purpose,
        learning_origin='compose',
    )
    identity.update(changes)
    return identity


def record_cli_usage(identity, request, tokens_in, tokens_out):
    """Write one CLI detail usage row tagged with the given execution identity."""
    US.record(
        CLI_PROVIDER,
        UNPRICED_MODEL,
        tokens_in,
        tokens_out,
        execution=identity,
        source_id=NATIVE_SOURCE,
        event_id=request,
        request_id=request,
        event_kind='cli_detail',
    )


class TurnContextIdentityTests(unittest.TestCase):
    def _context_copy_from_worker_thread(self):
        async def snapshot():
            return await asyncio.to_thread(TC.current)

        return asyncio.run(snapshot())

    def test_bound_identity_round_trips_through_key_and_thread_copy(self):
        for role in ROLES:
            with self.subTest(role=role):
                identity = operation_identity(role=role)
                self.assertEqual(TC.execution_metadata(identity), identity)
                bound = TC.bind(TC.make('improvement', execution=identity))
                try:
                    issued = TC.issue_key()
                    self.assertEqual(TC.resolve_key(issued)['execution'], identity)
                    # A thread gets its own copy: editing it must not reach the live context.
                    seen = self._context_copy_from_worker_thread()
                    self.assertEqual(seen['execution'], identity)
                    seen['execution']['operation_id'] = 'forged-operation'
                    self.assertEqual(TC.current()['execution'], identity)
                finally:
                    TC.reset(bound)
                self.assertIsNone(TC.resolve_key(issued))

    def test_empty_operation_id_is_not_read_as_team_or_solver(self):
        team_like = {'operation_id': None, 'team_id': 'team-1', 'turn_id': 'turn-1'}
        self.assertIsNone(TC.execution_metadata(team_like))
        solver_like = {'operation_id': '', **fixtures.execution()}
        self.assertIsNone(TC.execution_metadata(solver_like))

    def test_each_foreign_or_forged_field_is_rejected(self):
        for changes in REJECTED_CHANGES:
            with self.subTest(changes=changes):
                self.assertIsNone(TC.execution_metadata(operation_identity(**changes)))

    def test_native_session_id_kept_only_when_safe(self):
        with_session = operation_identity(cli_session_id='actual-session-1', cli_session_new=True)
        self.assertEqual(TC.execution_metadata(with_session), with_session)
        escaping = operation_identity(cli_session_id='../foreign', cli_session_new=True)
        self.assertIsNone(TC.execution_metadata(escaping))


class _IsolatedUsageStore(unittest.TestCase):
    """Borrows the isolated store directory set up by the Trial usage tests."""

    def setUp(self):
        borrowed = fixtures.ImprovementUsageTests()
        borrowed.setUp()
        self.addCleanup(borrowed.doCleanups)
        self.f = borrowed
        self.root = borrowed.root


class LedgerPurposeTests(_IsolatedUsageStore):
    def test_each_role_reserves_its_own_purpose(self):
        ledger = CallLedger(RS.GoalStore(self.root / 'resonance.sqlite3'))
        for role in ROLES:
            identity = operation_identity(operation=f'{role}-operation', role=role)
            reserved = ledger.reserve(
                purpose=identity['purpose'],
                brain_id='brain-1',
                context_ref=f'improvement:{EXPERIMENT}',
                reason_ref=identity['execution_id'] + ':attempt:1',
                mirror_ref=identity['execution_id'],
                attempt=1,
                obligation=True,
            )
            row = ledger.get(reserved)
            got = (row['purpose'], row['mirror_ref'], row['status'])
            self.assertEqual(got, (identity['purpose'], identity['execution_id'], 'reserved'))
            self.assertTrue(ledger.refund(reserved))


class OperationUsageIndexTests(_IsolatedUsageStore):
    def _log(self, operation, tokens_in, tokens_out, role='improver'):
        identity = operation_identity(operation, role=role)
        record_cli_usage(identity, f'request:{operation}', tokens_in, tokens_out)

    def _events(self, *args, **kwargs):
        rows, _ = UI.improvement_events(EXPERIMENT, *args, **kwargs)
        return rows

    def test_filter_by_operation_keeps_roles_and_solver_apart(self):
        self._log('proposal-1', 30, 4)
        self._log('review-1', 11, 2, role='semantic_reviewer')
        record_cli_usage(fixtures.execution(), 'solver-request', 7, 1)

        proposal = [
            (row['execution']['operation_id'], row['in'], row['out'])
            for row in self._events(operation_id='proposal-1')
        ]
        self.assertEqual(proposal, [('proposal-1', 30, 4)])
        review = [
            (row['execution']['role'], row['in']) for row in self._events(operation_id='review-1')
        ]
        self.assertEqual(review, [('semantic_reviewer', 11)])
        # Without an operation filter only the solver's Trial row is returned.
        trials = [row['execution']['trial_id'] for row in self._events()]
        self.assertEqual(trials, ['trial-1'])
        with self.assertRaises(ValueError):
            UI.improvement_events(EXPERIMENT, 'trial-1', operation_id='proposal-1')

    def test_usage_summary_dedupes_replays_and_leaves_trials_empty(self):
        usage_of = getattr(IU, 'operation_usage', None)
        self.assertTrue(callable(usage_of), 'Actual per-operation usage is absent')
        # The same request id twice is a replay and counts once.
        for _ in range(2):
            self._log('proposal-1', 30, 4)
        self._log('review-1', 11, 2, role='semantic_reviewer')

        summary = usage_of(EXPERIMENT, 'proposal-1')
        totals = (summary['tokens_in'], summary['tokens_out'], summary['attempts'])
        self.assertEqual(totals, (30, 4, 1))
        self.assertEqual(summary['operation_id'], 'proposal-1')
        self.assertIsNone(summary['money']['reported_usd'])
        trial_view = (
            IU.trial_usage(EXPERIMENT)['tokens_in'],
            IU.trial_usage(EXPERIMENT)['attempts'],
        )
        self.assertEqual(trial_view, (None, 0))

    def test_telemetry_errors_counted_per_operation_not_per_trial(self):
        errors_for = getattr(US, 'operation_telemetry_errors', None)
        self.assertTrue(
            callable(errors_for), 'Operation-specific telemetry failure signal is absent'
        )
        US.note_telemetry_error(operation_identity('proposal-1'))
        US.note_telemetry_error(operation_identity('review-1', role='semantic_reviewer'))
        self.assertEqual(errors_for(EXPERIMENT, 'proposal-1'), 1)
        self.assertEqual(errors_for(EXPERIMENT, 'review-1'), 1)
        self.assertEqual(US.improvement_telemetry_errors(EXPERIMENT), 0)


if __name__ == '__main__':
    unittest.main()
