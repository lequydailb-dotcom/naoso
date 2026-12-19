"""Every role entry point asks for the live grant again during native preflight.

Covered entry points: experiment resume, proposal generation, semantic review and the
infrastructure retry. In each case the policy is switched off while native verification is in
progress; the outer service must then give up before it writes an operation, an attempt or an
agent call, and no native query goes out.
"""

from _paths import ROOT, SERVER  # noqa: F401

from contextlib import closing
from contextlib import contextmanager
import unittest
from unittest.mock import patch

import improvement_claude
import improvement_operation_adapter
import test_improvement_experiment_service as experiment_service_cases
import test_improvement_proposals as proposal_cases
import test_improvement_semantic_review as semantic_review_cases
import test_improvement_operation_retry as operation_retry_cases

TRIAL_ADAPTER = improvement_claude.ClaudeTrialAdapter
OPERATION_ADAPTER = improvement_operation_adapter.ClaudeOperationAdapter
# Rows in these tables would mean the service went past preflight.
COUNTED_TABLES = ('improvement_operations', 'improvement_operation_attempts', 'agent_calls')
DENIAL_TEXT = 'engineering_observed_current_authority_denial'
EXPIRED_TEXT = 'engineering_expired_retry_refused'


def table_sizes(assets):
    sizes = []
    with closing(assets.store._conn()) as conn:
        for table in COUNTED_TABLES:
            sizes.append(conn.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0])
    return tuple(sizes)


def boundary_of(adapter, *, trial_adapter):
    # The trial adapter holds the boundary itself; operation adapters keep it on _native.
    holder = adapter if trial_adapter else adapter._native
    return holder._native_boundary


def grant_revoked_during_verify(test, assets, principal, *, trial_adapter=False):
    """Build a verify() that sees 'allow', switches the policy off, then sees the refusal."""
    sizes_before = table_sizes(assets)
    store = assets.store

    def fake_verify(adapter):
        boundary = boundary_of(adapter, trial_adapter=trial_adapter)
        test.assertIsNotNone(boundary, 'actual role/resume preflight must bind current authority')
        test.assertIs(boundary.assets, assets)
        test.assertIs(boundary.principal, principal)
        test.assertEqual(table_sizes(assets), sizes_before)
        with store._Tx(store) as tx:
            test.assertEqual(boundary.current(tx, None), 'allow')

        assets.set_policy(
            principal, 'off', expected_version=0, event_key='native-role-policy-revoked'
        )
        with store._Tx(store) as tx, test.assertRaises(PermissionError):
            boundary.current(tx, None)
        # Give up exactly here. Nothing has been spawned, and the real service still does
        # the cleanup it always does after a failed verification.
        raise PermissionError(DENIAL_TEXT)

    return fake_verify


@contextmanager
def refused_before_any_write(test, adapter_class, assets, principal, **options):
    """Run the body with the revoking verifier and check that no counted row appeared."""
    sizes_before = table_sizes(assets)
    fake_verify = grant_revoked_during_verify(test, assets, principal, **options)
    with patch.object(adapter_class, 'verify', fake_verify):
        with test.assertRaisesRegex(PermissionError, DENIAL_TEXT):
            yield
    test.assertEqual(table_sizes(assets), sizes_before)


def borrowing(source, *method_names):
    """Class decorator: take single methods from a fixture class without inheriting its tests."""

    def attach(cls):
        for method_name in method_names:
            setattr(cls, method_name, getattr(source, method_name))
        return cls

    return attach


SERVICE_HELPERS = ('setUp', 'factory', 'prepare', 'adapter', 'body_patch', 'service')


@borrowing(experiment_service_cases.ExperimentServiceTests, 'asyncSetUp', 'blocked', 'current')
class ExperimentResume(unittest.IsolatedAsyncioTestCase):
    async def test_resume_of_blocked_experiment_rechecks_grant_and_stays_blocked(self):
        before = self.blocked()
        with refused_before_any_write(
            self, TRIAL_ADAPTER, self.assets, self.owner, trial_adapter=True
        ):
            await self.service.resume(
                self.owner,
                'association-experiment',
                expected_generation=before['generation'],
                event_key='native-owner-resume',
            )
        # Nothing moved: same phase, same generation.
        after = self.current()
        self.assertEqual(after['phase'], 'blocked')
        self.assertEqual(self.current()['generation'], before['generation'])


@borrowing(proposal_cases.ProposalTests, *SERVICE_HELPERS, 'generate')
class ProposalGeneration(unittest.IsolatedAsyncioTestCase):
    async def test_proposal_preflight_rechecks_grant_before_any_role_or_call(self):
        generator = await self.service()
        with refused_before_any_write(self, OPERATION_ADAPTER, self.assets, self.owner):
            await self.generate(generator)


@borrowing(semantic_review_cases.SemanticReviewTests, *SERVICE_HELPERS, 'review')
class SemanticReview(unittest.IsolatedAsyncioTestCase):
    async def test_semantic_preflight_rechecks_grant_and_leaves_no_history(self):
        reviewer = await self.service()
        with refused_before_any_write(self, OPERATION_ADAPTER, self.assets, self.owner):
            await self.review(reviewer)
        candidate_id = self.candidate['candidate_id']
        self.assertEqual(reviewer.history(self.owner, candidate_id), [])


class InfrastructureRetry(unittest.TestCase):
    def setUp(self):
        fixture = operation_retry_cases.OperationRetryTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.execution = fixture.execution
        self.principal = fixture.owner

    def request_retry(self, failed, event_key):
        return self.execution.retry(
            self.principal,
            failed['operation_id'],
            expected_generation=failed['generation'],
            event_key=event_key,
        )

    def test_retry_preflight_rechecks_grant_and_keeps_the_first_attempt(self):
        failed = self.fixture.capacity_failure()
        assets = self.execution.assets
        with refused_before_any_write(self, OPERATION_ADAPTER, assets, self.principal):
            self.request_retry(failed, 'native-owner-infra-retry')
        stored = self.execution.get(self.principal, failed['operation_id'])
        self.assertEqual(stored['attempt'], 1)

    def test_deadline_passed_after_last_source_look_turns_allow_into_refusal(self):
        import improvement_operation_retry as retry_module
        import improvement_store as store_module

        failed = self.fixture.capacity_failure()
        deadline = failed['deadline_at']
        host = self.execution.host
        store = self.execution.store
        sizes_before = table_sizes(self.execution.assets)
        clock = {'now': deadline - 1}
        genuine_observe = host._snapshot_observe

        def fake_verify(adapter):
            boundary = boundary_of(adapter, trial_adapter=False)
            self.assertIsNotNone(boundary)
            looks = []

            def observe_and_advance_clock(*args, **kwargs):
                result = genuine_observe(*args, **kwargs)
                looks.append(True)
                # Right after the second (and last) look at the source, time runs out.
                if len(looks) == 2:
                    clock['now'] = deadline + 1
                return result

            frozen_clock = patch.object(retry_module.time, 'time', side_effect=lambda: clock['now'])
            counted_observe = patch.object(
                host, '_snapshot_observe', side_effect=observe_and_advance_clock
            )
            with frozen_clock, counted_observe, store._Tx(store) as tx:
                with self.assertRaisesRegex(
                    store_module.ConflictError, 'operation_retry_unavailable'
                ):
                    boundary.current(tx, None)
            self.assertEqual(len(looks), 2)
            raise PermissionError(EXPIRED_TEXT)

        with patch.object(OPERATION_ADAPTER, 'verify', fake_verify):
            with self.assertRaisesRegex(PermissionError, EXPIRED_TEXT):
                self.request_retry(failed, 'native-expiring-infra-retry')
        self.assertEqual(table_sizes(self.execution.assets), sizes_before)


if __name__ == '__main__':
    unittest.main()
