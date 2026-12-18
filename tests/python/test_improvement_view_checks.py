"""Synthetic, untrusted trial records drive the shape and binding checks of a v4 view trial.

Nothing here proves native behaviour or answer quality: the records are hand made, so the tests only
confirm each check reads the right field and fails when that field drifts from the bound view.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import hashlib
import tempfile
import unittest
from pathlib import Path

import improvement_sandbox as SB
import improvement_claude as native
import improvement_store as IM
from improvement_comparison_results import _NATIVE_CHECKS
import test_improvement_trial_checks as fixtures
import test_improvement_view_trial_protocol as protocol

# Checks a well formed v4 record must pass outright.
BINDING_CHECKS = ('materialization', 'workspace_binding', 'installation', 'asset_installation')
# Checks that only observe the run, so a synthetic record cannot settle them.
OBSERVATIONAL_CHECKS = ('actual_reasoning', 'asset_observed_use')
# Which record carries the effective view, and the check that notices when it is tampered with.
VIEW_HOLDERS = (('manifest', 'materialization'), ('receipt', 'installation'))
SESSION_ID = 'synthetic-view-session'


def _sha256_text(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _tampered_view_value(field):
    return 'foreign-view' if field == 'view_id' else 'c' * 64


class ViewRecordVerificationsTests(unittest.TestCase):
    def _build_trial(self, variant='baseline'):
        """Upgrade the generic trial-check records to a v4 view trial of the given arm."""
        trial = fixtures.TrialChecksTests()
        trial.setUp()
        view_request = protocol.request(variant)
        candidate_hash = trial.request['pins']['candidate_bundle_hash']
        trial.request.update(
            version=4,
            variant=variant,
            lineage=view_request['lineage'] | {'arm_hash': candidate_hash},
            view=view_request['view'],
        )

        manifest = trial.manifest
        manifest.update(version=2, effective_view=copy.deepcopy(trial.request['view']))
        if variant == 'candidate':
            manifest['bundle_hash'] = candidate_hash
            manifest['assets'][0]['id'] = trial.request['lineage']['candidate_id']

        workspace = trial.workspace
        workspace.update(input_hash=IM._hash(manifest), effective_hash=SB._effective_hash(manifest))

        receipt = trial.receipt
        receipt.update(
            version=2,
            effective_view=copy.deepcopy(trial.request['view']),
            input_hash=workspace['input_hash'],
            effective_hash=workspace['effective_hash'],
            bundle_hash=manifest['bundle_hash'],
        )
        receipt['asset_revisions'][0]['id'] = manifest['assets'][0]['id']
        prompt_hash = _sha256_text(SB.trial_system_prompt(manifest))
        receipt.update(expected_system_prompt_hash=prompt_hash, system_prompt_hash=prompt_hash)

        trial.rebuild_packets()
        return trial

    def _verdict(self, trial, check_name):
        return trial.check()[check_name]['verdict']

    def test_full_v4_records_preserve_all_eighteen_checks_and_observational_unknowns(self):
        for variant in ('baseline', 'candidate'):
            results = self._build_trial(variant).check()
            self.assertEqual(set(results), set(_NATIVE_CHECKS))
            for check_name in BINDING_CHECKS:
                self.assertEqual(
                    results[check_name]['verdict'], 'pass', (variant, check_name, results)
                )
            for check_name in OBSERVATIONAL_CHECKS:
                self.assertEqual(results[check_name]['verdict'], 'unknown')

    def test_changed_view_receipt_or_legacy_runtime_is_explicitly_rejected(self):
        # Any drift in the view identity, wherever it is recorded, must fail the matching check.
        for field in ('view_id', 'view_hash', 'binding_hash'):
            for holder, check_name in VIEW_HOLDERS:
                trial = self._build_trial()
                getattr(trial, holder)['effective_view'][field] = _tampered_view_value(field)
                trial.rebuild_packets()
                self.assertEqual(self._verdict(trial, check_name), 'fail', (field, holder))

        # A v1 receipt predates views, so it cannot vouch for the installation.
        legacy_receipt = self._build_trial()
        legacy_receipt.receipt.pop('effective_view')
        legacy_receipt.receipt['version'] = 1
        legacy_receipt.rebuild_packets()
        self.assertEqual(self._verdict(legacy_receipt, 'installation'), 'fail')

        # Likewise a v1 request without view or lineage is not a valid execution record.
        legacy_request = self._build_trial()
        legacy_request.request.pop('view')
        legacy_request.request.pop('lineage')
        legacy_request.request['version'] = 1
        self.assertEqual(self._verdict(legacy_request, 'execution_records'), 'fail')

        # The candidate arm must install the candidate it names, not some other asset.
        wrong_asset = self._build_trial('candidate')
        wrong_asset.manifest['assets'][0]['id'] = 'foreign-candidate'
        self.assertEqual(self._verdict(wrong_asset, 'materialization'), 'fail')

    def test_profile_receipt_is_derived_from_actual_v2_workspace(self):
        trial = self._build_trial('candidate')
        engine_keys = ('provider', 'model', 'reasoning', 'cli_path', 'sdk_version')
        with tempfile.TemporaryDirectory(prefix='view-native-binding-') as folder:
            workspaces = SB.TrialWorkspace(Path(folder) / 'workspaces')
            voucher = workspaces.prepare('actual-bound-view', 1, trial.manifest)
            profile = native.TrialProfile(
                {key: trial.request['engine_config'][key] for key in engine_keys},
                SB.FixtureBroker(trial.manifest['case']['fixtures'], trial.manifest['grant_hash']),
                SB.trial_system_prompt(trial.manifest),
            )
            profile.bind_installation(trial.manifest, voucher, trial.capability)

            receipt = profile.installation_receipt(SESSION_ID)
            self.assertEqual(receipt['version'], 2)
            self.assertEqual(receipt['effective_view'], trial.request['view'])
            self.assertEqual(receipt['input_hash'], voucher['input_hash'])
            self.assertIsNone(receipt['actual_reasoning'])
            self.assertEqual(receipt['asset_revisions'][0]['observed_use'], 'unknown')

            # Editing the returned copy must not leak back into the profile's next receipt.
            receipt['effective_view']['view_hash'] = 'c' * 64
            self.assertEqual(
                profile.installation_receipt(SESSION_ID)['effective_view'],
                trial.request['view'],
            )
            workspaces.cleanup('actual-bound-view', 1)


if __name__ == '__main__':
    unittest.main()
