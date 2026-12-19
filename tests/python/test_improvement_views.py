"""View manifest validation and hashing, on plain metadata only.

The manifests built here are sample shapes; they grant nothing at runtime.
`manifest` is imported by the composed protocol test.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import importlib
import importlib.util
import unittest

import improvement_store as IM

SKILL_REF = 'skills/reconcile/SKILL.md'
BASE_HASH = 'a' * 64
TARGET_IDENTITY = 'b' * 64
AUTHORITY_HASH = 'e' * 64

# Fields a caller might try to smuggle in; none belongs in a manifest.
FORBIDDEN_MANIFEST_KEYS = (
    'native_ready',
    'semantic_ok',
    'owner_approved',
    'view_id',
    'view_hash',
    'manifest_blob_hash',
)

NON_CANONICAL_SKILL_PATHS = (
    '../skills/reconcile/SKILL.md',
    '.claude/skills/reconcile/SKILL.md',
    'agents/reconcile.md',
    'skills/CON/SKILL.md',
    'skills/con/SKILL.md',
    'skills/com1/SKILL.md',
    'skills/reconcile/helper.py',
)


def manifest(variant='baseline'):
    """A valid manifest for one side; the candidate carries new body bytes."""
    is_baseline = variant == 'baseline'
    target = {
        'target_id': 'target_view',
        'base_revision_id': 'revision_base',
        'base_hash': BASE_HASH,
        'base_generation': 1,
        'canonical_ref': SKILL_REF,
        'identity': TARGET_IDENTITY,
        'protected_hash': 'd' * 64,
        'ownership': 'user_protected',
    }
    primary_asset = {
        'id': 'revision_base' if is_baseline else 'candidate_view',
        'canonical_ref': SKILL_REF,
        'before_hash': BASE_HASH,
        'content_hash': BASE_HASH if is_baseline else 'c' * 64,
        'identity': TARGET_IDENTITY,
        'authority_hash': AUTHORITY_HASH,
        'origin': variant,
    }
    semantic = {
        'receipt_id': 'semantic_view',
        'binding_hash': 'f' * 64,
        'assessment_hash': '0' * 64,
        'dependency_hash': '1' * 64,
        'owner_event_key': None,
    }
    return {
        'version': 1,
        'evidence_class': 'technical',
        'brain_id': 'synthetic-brain',
        'experiment_id': 'experiment_view',
        'context_id': 'context_view',
        'context_generation': 1,
        'comparison_id': 'comparison_view',
        'comparison_hash': '1' * 64,
        'definition_hash': '2' * 64,
        'arm_ordinal': 1,
        'arm_hash': '3' * 64,
        'candidate_id': 'candidate_view',
        'variant': variant,
        'target': target,
        'engine_config_hash': '4' * 64,
        'baseline_context_hash': '5' * 64,
        'contract_hash': '6' * 64,
        'case_set_hash': '7' * 64,
        'grant_hash': '8' * 64,
        'scope_hash': '9' * 64,
        'policy_version': 0,
        'source_authority_hash': AUTHORITY_HASH,
        'semantic': semantic,
        'assets': [primary_asset],
    }


def manifest_with_asset(**changes):
    value = manifest()
    value['assets'][0].update(changes)
    return value


class ViewProtocolTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_view_protocol'),
            'The exact immutable view protocol is absent',
        )
        self.protocol = importlib.import_module('improvement_view_protocol')

    def expect_rejected(self, value):
        with self.assertRaises((ValueError, TypeError)):
            self.protocol.view_manifest(value)

    def test_each_variant_validates_to_a_detached_copy_with_its_own_hash(self):
        variant_hashes = []
        for variant in ('baseline', 'candidate'):
            original = manifest(variant)
            validated = self.protocol.view_manifest(original)
            self.assertEqual(validated, original)
            self.assertEqual(self.protocol.view_hash(original), IM._hash(validated))
            variant_hashes.append(self.protocol.view_hash(original))
            validated['assets'][0]['content_hash'] = 'f' * 64
            self.assertNotEqual(
                validated, original, 'Validation returned a mutable alias of its input'
            )
        self.assertNotEqual(*variant_hashes)

    def test_key_order_is_ignored_but_source_authority_is_hashed(self):
        original = manifest()
        reordered = {key: original[key] for key in reversed(original)}
        reordered['target'] = dict(reversed(list(original['target'].items())))
        self.assertEqual(self.protocol.view_hash(original), self.protocol.view_hash(reordered))
        new_authority = copy.deepcopy(original)
        new_authority['source_authority_hash'] = 'f' * 64
        new_authority['assets'][0]['authority_hash'] = 'f' * 64
        self.assertNotEqual(
            self.protocol.view_hash(original), self.protocol.view_hash(new_authority)
        )

    def test_runtime_flags_and_self_identity_fields_are_refused(self):
        for key in FORBIDDEN_MANIFEST_KEYS:
            with self.subTest(key=key):
                self.expect_rejected({**manifest(), key: True})

    def test_every_field_is_required_and_unknown_versions_or_classes_fail(self):
        for key in manifest():
            incomplete = manifest()
            del incomplete[key]
            with self.subTest(key=key):
                self.expect_rejected(incomplete)
        for key, bad in (
            ('version', True),
            ('version', 2),
            ('evidence_class', 'business'),
            ('variant', 'live'),
        ):
            self.expect_rejected({**manifest(), key: bad})

    def test_counters_must_be_plain_integers_within_range(self):
        for key in ('context_generation', 'policy_version', 'arm_ordinal'):
            for bad in (True, 1.0, -1, 2**63):
                with self.subTest(key=key, bad=bad):
                    self.expect_rejected({**manifest(), key: bad})
        self.expect_rejected({**manifest(), 'arm_ordinal': 4})
        bad_generation = manifest()
        bad_generation['target']['base_generation'] = True
        self.expect_rejected(bad_generation)

    def test_hash_fields_need_exact_lowercase_sha256(self):
        for bad in ('A' * 64, 'a' * 63, '', None, True):
            self.expect_rejected({**manifest(), 'comparison_hash': bad})
            bad_semantic = manifest()
            bad_semantic['semantic']['assessment_hash'] = bad
            self.expect_rejected(bad_semantic)

    def test_the_single_body_asset_cannot_grow_or_carry_inline_content(self):
        for assets in ([], [manifest()['assets'][0]] * 2):
            self.expect_rejected({**manifest(), 'assets': assets})
        self.expect_rejected(manifest_with_asset(content='Unpinned new instructions.'))

    def test_only_a_canonical_user_owned_skill_file_can_be_targeted(self):
        for path in NON_CANONICAL_SKILL_PATHS:
            off_path = manifest()
            off_path['target']['canonical_ref'] = path
            off_path['assets'][0]['canonical_ref'] = path
            with self.subTest(path=path):
                self.expect_rejected(off_path)
        for ownership in ('system', 'pack_managed', True):
            foreign_owner = manifest()
            foreign_owner['target']['ownership'] = ownership
            self.expect_rejected(foreign_owner)

    def test_asset_must_agree_with_the_target_and_its_variant(self):
        mismatches = (
            ('id', 'other_revision'),
            ('canonical_ref', 'skills/other/SKILL.md'),
            ('before_hash', 'f' * 64),
            ('identity', 'f' * 64),
            ('authority_hash', 'f' * 64),
            ('origin', 'candidate'),
            ('content_hash', 'f' * 64),
        )
        for key, bad in mismatches:
            with self.subTest(key=key):
                self.expect_rejected(manifest_with_asset(**{key: bad}))
        candidate_on_base = manifest('candidate')
        candidate_on_base['assets'][0]['id'] = candidate_on_base['target']['base_revision_id']
        self.expect_rejected(candidate_on_base)

    def test_owner_event_key_is_bounded_data_not_an_approval_switch(self):
        reviewed = manifest()
        reviewed['semantic']['owner_event_key'] = 'owner-reviewed-exact-view'
        self.assertEqual(self.protocol.view_manifest(reviewed), reviewed)
        for bad in (True, {}, '', 'x' * 7, 'x' * 161, 'x' * 201):
            reviewed['semantic']['owner_event_key'] = bad
            self.expect_rejected(reviewed)

    def test_identifiers_are_length_limited_and_cannot_be_paths(self):
        for bad in ('../other', '', 'x' * 129, True):
            self.expect_rejected({**manifest(), 'candidate_id': bad})
        self.expect_rejected({**manifest(), 'brain_id': 'x' * 1001})


if __name__ == '__main__':
    unittest.main()
