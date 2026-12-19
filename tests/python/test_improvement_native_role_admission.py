"""Resume, proposal, semantic review and retry all re-check the live grant at preflight.

Each scenario revokes the policy while native verification is running and expects the
outer service to stop without creating an operation, an attempt or an agent call. No
native query is ever sent.
"""

from _paths import ROOT, SERVER  # noqa: F401

from contextlib import closing
from contextlib import contextmanager
import unittest
from unittest.mock import patch

from improvement_claude import ClaudeTrialAdapter
from improvement_operation_adapter import ClaudeOperationAdapter
import test_improvement_experiment_service as resume_fixture
import test_improvement_proposals as proposal_fixture
import test_improvement_semantic_review as semantic_fixture
import test_improvement_operation_retry as retry_fixture

WATCHED_TABLES = ('improvement_operations', 'improvement_operation_attempts', 'agent_calls')
OBSERVED_DENIAL = 'engineering_observed_current_authority_denial'


def row_counts(assets):
    with closing(assets.store._conn()) as connection:
        return tuple(
            connection.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]
            for table in WATCHED_TABLES
        )


def revoked_verifier(test, assets, account_owner, *, attempt_run=False):
    """A verify() stand-in that confirms the grant, revokes it, then sees the denial."""
    counts_at_start = row_counts(assets)

    def verify(adapter):
        if attempt_run:
            boundary = adapter._native_boundary
        else:
            boundary = adapter._native._native_boundary
        test.assertIsNotNone(boundary, 'actual role/resume preflight must bind current authority')
        test.assertIs(boundary.assets, assets)
        test.assertIs(boundary.principal, account_owner)
        test.assertEqual(row_counts(assets), counts_at_start)
        with assets.store._Tx(assets.store) as connection:
            test.assertEqual(boundary.current(connection, None), 'allow')

        assets.set_policy(
            account_owner, 'off', expected_version=0, event_key='native-role-policy-revoked'
        )
        with assets.store._Tx(assets.store) as connection:
            with test.assertRaises(PermissionError):
                boundary.current(connection, None)
        # Stop right at the denial: no process exists yet, and the real service
        # still runs its usual cleanup for a failed verification.
        raise PermissionError(OBSERVED_DENIAL)

    return verify


@contextmanager
def denied_at_preflight(test, adapter_class, assets, account_owner, **verifier_options):
    counts_at_start = row_counts(assets)
    verifier = revoked_verifier(test, assets, account_owner, **verifier_options)
    with patch.object(adapter_class, 'verify', verifier):
        with test.assertRaisesRegex(PermissionError, OBSERVED_DENIAL):
            yield
    test.assertEqual(row_counts(assets), counts_at_start)


def _borrow(target, source, names):
    # Copy fixture methods one by one; inheriting would also re-run the fixture's tests.
    for name in names:
        setattr(target, name, getattr(source, name))


class ResumeAuthorityTests(unittest.IsolatedAsyncioTestCase):
    async def test_blocked_experiment_resume_rechecks_active_authority_without_transition_or_call(
        self,
    ):
        blocked = self.blocked()
        with denied_at_preflight(
            self, ClaudeTrialAdapter, self.assets, self.owner, attempt_run=True
        ):
            await self.service.resume(
                self.owner,
                'association-experiment',
                expected_generation=blocked['generation'],
                event_key='native-owner-resume',
            )
        # Still blocked at the same generation.
        self.assertEqual(self.current()['phase'], 'blocked')
        self.assertEqual(self.current()['generation'], blocked['generation'])


class ProposalAuthorityTests(unittest.IsolatedAsyncioTestCase):
    async def test_proposal_preflight_rechecks_actual_snapshot_before_role_or_call_creation(self):
        proposals = await self.service()
        with denied_at_preflight(self, ClaudeOperationAdapter, self.assets, self.owner):
            await self.generate(proposals)


class SemanticAuthorityTests(unittest.IsolatedAsyncioTestCase):
    async def test_semantic_preflight_rechecks_proposal_source_before_role_or_call_creation(self):
        reviews = await self.service()
        with denied_at_preflight(self, ClaudeOperationAdapter, self.assets, self.owner):
            await self.review(reviews)
        self.assertEqual(reviews.history(self.owner, self.candidate['candidate_id']), [])


_ROLE_HELPERS = ('setUp', 'factory', 'prepare', 'adapter', 'body_patch', 'service')
_borrow(
    ResumeAuthorityTests,
    resume_fixture.ExperimentServiceTests,
    ('asyncSetUp', 'blocked', 'current'),
)
_borrow(ProposalAuthorityTests, proposal_fixture.ProposalTests, _ROLE_HELPERS + ('generate',))
_borrow(SemanticAuthorityTests, semantic_fixture.SemanticReviewTests, _ROLE_HELPERS + ('review',))


class RetryAuthorityTests(unittest.TestCase):
    def setUp(self):
        self.retries = retry_fixture.OperationRetryTests()
        self.retries.setUp()
        self.addCleanup(self.retries.doCleanups)
        self.execution = self.retries.execution
        self.account_owner = self.retries.owner

    def retry(self, failed, event_key):
        return self.execution.retry(
            self.account_owner,
            failed['operation_id'],
            expected_generation=failed['generation'],
            event_key=event_key,
        )

    def test_retry_preflight_rechecks_initial_eligible_attempt_without_second_call(self):
        failed = self.retries.capacity_failure()
        with denied_at_preflight(
            self, ClaudeOperationAdapter, self.execution.assets, self.account_owner
        ):
            self.retry(failed, 'native-owner-infra-retry')
        operation = self.execution.get(self.account_owner, failed['operation_id'])
        self.assertEqual(operation['attempt'], 1)

    def test_retry_deadline_crossing_last_source_observation_refuses_image_allow(self):
        import improvement_operation_retry as retry
        import improvement_store as IM

        failed = self.retries.capacity_failure()
        counts_at_start = row_counts(self.execution.assets)
        now = [failed['deadline_at'] - 1]
        real_observe = self.execution.host._snapshot_observe

        def verify_across_deadline(adapter):
            boundary = adapter._native._native_boundary
            self.assertIsNotNone(boundary)
            observed = []

            def observe_then_tick(*args, **kwargs):
                snapshot = real_observe(*args, **kwargs)
                observed.append(True)
                # The clock passes the deadline right after the second (last) look.
                if len(observed) == 2:
                    now[0] = failed['deadline_at'] + 1
                return snapshot

            with (
                patch.object(retry.time, 'time', side_effect=lambda: now[0]),
                patch.object(
                    self.execution.host, '_snapshot_observe', side_effect=observe_then_tick
                ),
            ):
                with self.execution.store._Tx(self.execution.store) as connection:
                    with self.assertRaisesRegex(IM.ConflictError, 'operation_retry_unavailable'):
                        boundary.current(connection, None)
            self.assertEqual(len(observed), 2)
            raise PermissionError('engineering_expired_retry_refused')

        with patch.object(ClaudeOperationAdapter, 'verify', verify_across_deadline):
            with self.assertRaisesRegex(PermissionError, 'engineering_expired_retry_refused'):
                self.retry(failed, 'native-expiring-infra-retry')
        self.assertEqual(row_counts(self.execution.assets), counts_at_start)


if __name__ == '__main__':
    unittest.main()
