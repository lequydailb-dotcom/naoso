"""Version 5 manifests describe a native baseline run with no paired effective view.

The view must not be made up: brokers that need one refuse, and read correlators can
only answer 'unknown'.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import unittest

import improvement_sandbox as SB
from improvement_skill_asset_broker import SkillAssetBroker
from improvement_read_outcome_broker import PinnedReadOutcomeBroker
from improvement_skill_asset_proof import correlate_asset_reads
from improvement_read_outcome_proof import correlate_read_outcomes
import test_improvement_read_outcome_broker as broker_fixture

REVIEWER_RULES = 'Retain exact owner rules.\n'


def baseline(version=5):
    """The fixture bundle at the given version, minus its effective view."""
    manifest = broker_fixture.manifest(version)
    manifest.pop('effective_view')
    return manifest


def _set_on(keys, **changes):
    """Return an edit that updates the dict reached by following keys inside a manifest."""

    def edit(manifest):
        target = manifest
        for key in keys:
            target = target[key]
        target.update(changes)

    return edit


def _duplicate_first_asset(manifest):
    manifest['assets'].append(copy.deepcopy(manifest['assets'][0]))


class NativeBaselineManifestTests(unittest.TestCase):
    def test_baseline_five_has_exact_real_bundle_fields_without_effective_view(self):
        version_one = baseline(1)
        native = baseline()
        checked = SB._manifest(native)
        self.assertEqual(checked, native)
        # Same fields and content as version 1; only the version number differs ...
        self.assertEqual(set(native), set(version_one))
        self.assertEqual({**native, 'version': 1}, version_one)
        # ... which changes the manifest hash but not the prompt or the effective hash.
        self.assertNotEqual(SB._hash(native), SB._hash(version_one))
        self.assertEqual(
            SB.trial_system_prompt(native).encode(), SB.trial_system_prompt(version_one).encode()
        )
        self.assertEqual(SB._effective_hash(native), SB._effective_hash(version_one))
        # The validated result is a copy, not a view onto the caller's dict.
        native['assets'][0]['content'] = 'external mutation'
        self.assertEqual(checked['assets'][0]['content'], broker_fixture.SKILL_CONTENT)

    def test_baseline_accepts_the_real_multi_asset_bundle_without_single_view_constraint(self):
        manifest = baseline()
        reviewer = {
            'id': 'agent-revision',
            'path': 'agents/reviewer.md',
            'content': REVIEWER_RULES,
            'hash': broker_fixture.sha(REVIEWER_RULES),
        }
        manifest['assets'].append(reviewer)
        self.assertEqual(SB._manifest(manifest), manifest)
        prompt = SB.trial_system_prompt(manifest)
        self.assertIn('agents/reviewer.md', prompt)
        self.assertIn(reviewer['content'].strip(), prompt)

    def test_baseline_five_refuses_invented_view_and_unknown_fields(self):
        invented_fields = (
            {'effective_view': broker_fixture.manifest(4)['effective_view']},
            {'native_verified': True},
            {'provider_accepted': True},
        )
        for extra in invented_fields:
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                SB._manifest({**baseline(), **extra})

    def test_baseline_five_rechecks_every_protected_content_and_fixture_pin(self):
        tampering = [
            _set_on(('assets', 0), content='unhashed mutation'),
            _set_on(('assets', 0), path='../outside.md'),
            _duplicate_first_asset,
            _set_on(('baseline_context',), content='unhashed context'),
            _set_on(('public_contract',), hash='0' * 64),
            _set_on(('case', 'fixtures', 0), hash='0' * 64),
            _set_on((), grant_hash='not-a-digest'),
            _set_on((), learning_origin='live'),
        ]
        for tamper in tampering:
            manifest = baseline()
            tamper(manifest)
            with self.subTest(mutate=tamper), self.assertRaises(ValueError):
                SB._manifest(manifest)

    def test_paired_view_brokers_refuse_baseline_and_correlators_cannot_claim_read_use(self):
        manifest = baseline()
        work_area = {
            'trial_id': 'baseline-trial',
            'attempt': 1,
            'input_hash': SB._hash(manifest),
        }
        for broker_class in (SkillAssetBroker, PinnedReadOutcomeBroker):
            with self.subTest(broker=broker_class), self.assertRaises(ValueError):
                broker_class(manifest, **work_area)
        for correlate in (correlate_asset_reads, correlate_read_outcomes):
            self.assertEqual(correlate(manifest, work_area, [])['verdict'], 'unknown')

    def test_future_or_boolean_versions_remain_unsupported(self):
        for version in (True, False, 0, 6, '5'):
            with self.subTest(version=version), self.assertRaises(ValueError):
                SB._manifest(baseline(version))


if __name__ == '__main__':
    unittest.main()
