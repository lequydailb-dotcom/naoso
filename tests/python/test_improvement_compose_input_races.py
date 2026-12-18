"""Late tampering with the real store while compose inputs are being built.

Each test changes stored state or the domain right after the projection is written and checks
that no input gets published. These are negative controls only: nothing here proves native
qualification or any lifecycle step.
"""

from _paths import ROOT, SERVER  # noqa: F401

import json
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_store as IM  # noqa: F401
import test_improvement_compose_inputs as scaffolds

PROJECTION_KIND = 'body_compose_projection'
FIRST_ATTEMPT_CALL = (
    "SELECT call_id FROM improvement_trial_attempts WHERE trial_id='it_technical_comparison_0'"
)
QUALIFICATION_EVENTS = (
    "SELECT count(*) FROM improvement_events WHERE operation='native_qualification_session'"
)


def is_projection(raw):
    return json.loads(raw).get('kind') == PROJECTION_KIND


class ComposeInputRaceTests(unittest.TestCase):
    def setUp(self):
        self.f = scaffolds.ComposeInputTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)

    def test_actual_call_status_corruption_after_projection_prevents_input_publication(self):
        # The stored row of an already settled synthetic call is corrupted on purpose. This is
        # not a legal transition and not a made-up engine or account observation.
        real_write = self.f.assets.blobs.write
        corrupted_calls = []

        def write_then_corrupt(brain, raw):
            digest = real_write(brain, raw)
            if is_projection(raw) and not corrupted_calls:
                with self.f.store._Tx(self.f.store) as connection:
                    call_id = connection.execute(FIRST_ATTEMPT_CALL).fetchone()[0]
                    connection.execute(
                        "UPDATE agent_calls SET status='interrupted' WHERE id=?", (call_id,)
                    )
                corrupted_calls.append(call_id)
            return digest

        with (
            patch.object(self.f.assets.blobs, 'write', side_effect=write_then_corrupt),
            self.assertRaises(scaffolds.DENIED),
        ):
            self.f.build()
        self.assertEqual(len(corrupted_calls), 1)
        self.f.assert_no_publication()

    def test_domain_marker_added_in_final_event_rolls_back_input_and_exposures(self):
        real_event = self.f.assets._event
        injected = []
        forged_run = 'b' * 64

        def event_with_marker(connection, principal, key, operation, payload, result):
            if operation == 'compose_input':
                # Slip an unanchored qualification event into the same transaction.
                real_event(
                    connection,
                    principal,
                    'native-qualification:' + forged_run,
                    'native_qualification_session',
                    {'run_hash': forged_run},
                    {'unanchored_refusal_control': True},
                )
                injected.append(True)
            return real_event(connection, principal, key, operation, payload, result)

        with (
            patch.object(self.f.assets, '_event', side_effect=event_with_marker),
            self.assertRaisesRegex(PermissionError, 'qualification_store_anchor_required'),
        ):
            self.f.build()
        self.assertEqual(injected, [True])
        self.f.assert_no_publication()
        # The injected event went down with the rollback.
        with closing(self.f.store._conn()) as connection:
            self.assertEqual(connection.execute(QUALIFICATION_EVENTS).fetchone()[0], 0)

    def test_policy_identity_drift_after_projection_prevents_input_publication(self):
        # Only the policy observer changes, and only once real encrypted input bytes exist.
        # No repository file and no native qualification is forged.
        real_write = self.f.assets.blobs.write
        real_policy = self.f.service.reports._policy
        projection_written = []

        def write_and_note(brain, raw):
            digest = real_write(brain, raw)
            if is_projection(raw):
                projection_written.append(True)
            return digest

        def drifting_policy(value):
            observed = real_policy(value)
            if not projection_written:
                return observed
            return {**observed, 'source_hash': 'f' * 64}

        with (
            patch.object(self.f.assets.blobs, 'write', side_effect=write_and_note),
            patch.object(self.f.service.reports, '_policy', side_effect=drifting_policy),
            self.assertRaises(scaffolds.DENIED),
        ):
            self.f.build()
        self.assertEqual(projection_written, [True])
        self.f.assert_no_publication()


class ComposeInputDependencyTests(unittest.TestCase):
    def test_host_input_requires_concrete_existing_plans(self):
        from improvement_compose_inputs import ComposeInputs

        with self.assertRaisesRegex(TypeError, 'concrete_compose_plans_required'):
            ComposeInputs(object())


if __name__ == '__main__':
    unittest.main()
