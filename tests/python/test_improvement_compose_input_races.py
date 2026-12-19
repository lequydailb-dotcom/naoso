"""Compose inputs: late tampering with the real store or domain must block publication.

These are controlled corruptions of an already-settled synthetic run. Nothing here claims a native
or lifecycle proof.
"""

from _paths import ROOT, SERVER  # noqa: F401

import json
import unittest
from contextlib import ExitStack, closing
from unittest.mock import patch

import improvement_store as IM  # noqa: F401
import test_improvement_compose_inputs as fixtures

SETTLED_TRIAL = 'it_technical_comparison_0'
PROJECTION_KIND = 'body_compose_projection'


def is_projection(raw_blob):
    return json.loads(raw_blob).get('kind') == PROJECTION_KIND


class LateStoreTamperingTests(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.ComposeInputTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)

    def build_within(self, *contexts):
        """Run the fixture build with every context entered in order (patches, then the guard)."""
        with ExitStack() as stack:
            for context in contexts:
                stack.enter_context(context)
            self.case.build()

    def test_call_marked_interrupted_after_projection_blocks_publication(self):
        # The stored call row is corrupted on purpose; this is not a legal state change and
        # not a made-up engine or account observation.
        real_write = self.case.assets.blobs.write
        interrupted_calls = []

        def write_then_interrupt(brain, raw):
            digest = real_write(brain, raw)
            if is_projection(raw) and not interrupted_calls:
                with self.case.store._Tx(self.case.store) as db:
                    call_id = db.execute(
                        'SELECT call_id FROM improvement_trial_attempts WHERE trial_id=?',
                        (SETTLED_TRIAL,),
                    ).fetchone()[0]
                    db.execute("UPDATE agent_calls SET status='interrupted' WHERE id=?", (call_id,))
                interrupted_calls.append(call_id)
            return digest

        self.build_within(
            patch.object(self.case.assets.blobs, 'write', side_effect=write_then_interrupt),
            self.assertRaises(fixtures.DENIED),
        )
        self.assertEqual(len(interrupted_calls), 1)
        self.case.assert_no_publication()

    def test_qualification_marker_slipped_into_final_event_rolls_everything_back(self):
        real_event = self.case.assets._event
        injected = []
        fake_hash = 'b' * 64

        def event_with_marker(db, principal, key, operation, payload, result):
            if operation == 'compose_input':
                real_event(
                    db,
                    principal,
                    'native-qualification:' + fake_hash,
                    'native_qualification_session',
                    {'run_hash': fake_hash},
                    {'unanchored_refusal_control': True},
                )
                injected.append(True)
            return real_event(db, principal, key, operation, payload, result)

        self.build_within(
            patch.object(self.case.assets, '_event', side_effect=event_with_marker),
            self.assertRaisesRegex(PermissionError, 'qualification_store_anchor_required'),
        )
        self.assertEqual(injected, [True])
        self.case.assert_no_publication()
        with closing(self.case.store._conn()) as db:
            leftover = db.execute(
                'SELECT count(*) FROM improvement_events WHERE operation=?',
                ('native_qualification_session',),
            ).fetchone()[0]
        self.assertEqual(leftover, 0)

    def test_policy_hash_changing_after_projection_blocks_publication(self):
        # The policy observer only shifts once real encrypted input bytes exist; no repository
        # file or native qualification is forged.
        real_write = self.case.assets.blobs.write
        real_policy = self.case.service.reports._policy
        projected = []

        def write_and_note(brain, raw):
            digest = real_write(brain, raw)
            if is_projection(raw):
                projected.append(True)
            return digest

        def drifting_policy(value):
            seen = real_policy(value)
            if not projected:
                return seen
            return {**seen, 'source_hash': 'f' * 64}

        self.build_within(
            patch.object(self.case.assets.blobs, 'write', side_effect=write_and_note),
            patch.object(self.case.service.reports, '_policy', side_effect=drifting_policy),
            self.assertRaises(fixtures.DENIED),
        )
        self.assertEqual(projected, [True])
        self.case.assert_no_publication()


class ComposeInputsConstructorTests(unittest.TestCase):
    def test_plain_object_is_rejected_as_compose_plans(self):
        from improvement_compose_inputs import ComposeInputs

        with self.assertRaisesRegex(TypeError, 'concrete_compose_plans_required'):
            ComposeInputs(object())


if __name__ == '__main__':
    unittest.main()
