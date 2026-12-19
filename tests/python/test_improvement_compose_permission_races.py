"""Consent and source changes that land at the last moment, on real host SQL and Fernet.

Each race happens inside the permission service's final checks; the grant must never
come back as active. No query is sent.
"""

from _paths import ROOT, SERVER  # noqa: F401

import json
import time
import unittest
from unittest.mock import patch

import test_improvement_compose_permissions as permissions

REVOKE_GRANT_SQL = (
    "UPDATE improvement_compose_grants SET status='revoked',generation=2,revoked_at=? "
    'WHERE authorization_id=?'
)
LATE_SOURCE_EDIT = b'\nLate owner protected-source control.\n'


def revoke_grant(connection, authorization_id):
    connection.execute(REVOKE_GRANT_SQL, (time.time(), authorization_id))


class ComposePermissionRaceTests(unittest.TestCase):
    def setUp(self):
        self.consent = permissions.ComposePermissionTests()
        self.consent.setUp()
        self.addCleanup(
            lambda: self.assertTrue(self.consent.doCleanups(), 'Actual fixture cleanup failed')
        )
        self.service = self.consent.service

    def read_current_in_transaction(self, authorization_id):
        """Ask for the active grant inside one host transaction; it must be denied."""
        with (
            self.assertRaises(permissions.DENIED),
            self.consent.store._Tx(self.consent.store) as connection,
        ):
            self.service.current(connection, self.consent.owner, authorization_id)

    def test_revoke_inside_last_source_guard_refuses_active_and_rolls_back_its_control(self):
        granted = self.consent.authorize()
        grant_id = granted['authorization_id']
        real_fence = self.service._fence
        revocations = []

        def fence_then_revoke(connection, principal, *args, **kwargs):
            result = real_fence(connection, principal, *args, **kwargs)
            revoke_grant(connection, grant_id)
            revocations.append(True)
            return result

        events_before = self.consent.rows('improvement_events')
        with patch.object(self.service, '_fence', side_effect=fence_then_revoke):
            self.read_current_in_transaction(grant_id)
        self.assertEqual(revocations, [True])
        # The revoke ran in the refused transaction, so it was rolled back too.
        self.assertEqual(self.service.get(self.consent.owner, grant_id), granted)
        self.assertEqual(self.consent.rows('improvement_events'), events_before)

    def test_source_drift_after_actual_encrypted_guard_write_cannot_publish_consent(self):
        real_write = self.consent.assets.blobs.write
        protected_file = self.consent.f.host_files.protected
        original_source = protected_file.read_bytes()
        guard_blobs = []

        def write_then_edit_source(brain, raw):
            blob_hash = real_write(brain, raw)
            content = json.loads(raw)
            if type(content) is dict and content.get('kind') == 'compose_permission_guard':
                # The guard blob is on disk; now change the source it vouched for.
                protected_file.write_bytes(original_source + LATE_SOURCE_EDIT)
                guard_blobs.append(blob_hash)
            return blob_hash

        try:
            with (
                patch.object(
                    self.consent.assets.blobs, 'write', side_effect=write_then_edit_source
                ),
                self.assertRaises(permissions.DENIED),
            ):
                self.consent.authorize()
            self.assertEqual(len(guard_blobs), 1)
            self.assertEqual(self.consent.rows('improvement_compose_authorizations'), [])
            self.assertEqual(self.consent.rows('improvement_compose_grants'), [])
            self.assertEqual(self.consent.authorization_events(), [])
            self.assertEqual(len(self.consent.f.input_events()), 1)
            self.assertEqual(self.consent.rows('improvement_operations'), [])
        finally:
            protected_file.write_bytes(original_source)

    def test_revoke_during_tail_policy_read_cannot_escape_the_last_sql_fence(self):
        granted = self.consent.authorize()
        grant_id = granted['authorization_id']
        reports = self.service.inputs.reports
        real_capture = self.service._capture
        real_policy = reports._policy
        capture_calls = []
        revocations = []

        def capture_with_late_revoke(connection, principal, *args, **kwargs):
            capture_calls.append(True)
            if len(capture_calls) != 2:
                return real_capture(connection, principal, *args, **kwargs)

            # On the second capture, revoke the grant while the policy is being read.
            def policy_then_revoke(value):
                result = real_policy(value)
                if not revocations:
                    revoke_grant(connection, grant_id)
                    revocations.append(True)
                return result

            with patch.object(reports, '_policy', side_effect=policy_then_revoke):
                return real_capture(connection, principal, *args, **kwargs)

        with (
            patch.object(self.service, '_capture', side_effect=capture_with_late_revoke),
            self.assertRaises(permissions.DENIED),
            self.consent.store._Tx(self.consent.store) as connection,
        ):
            self.service.current(connection, self.consent.owner, grant_id)
            self.fail(
                'Current returned active consent after actual grant revoked during its tail policy read'
            )
        self.assertEqual(revocations, [True])
        self.assertEqual(self.service.get(self.consent.owner, grant_id), granted)


if __name__ == '__main__':
    unittest.main()
