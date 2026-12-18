"""The view manifest protocol on its own: shape, identity hash and strict validation.

The manifests built here are plain metadata. Passing validation grants nothing
at runtime; it only proves which fields a view identity is made of.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import importlib
import importlib.util
import unittest

import improvement_store as IM

SKILL_REF = 'skills/reconcile/SKILL.md'
BASE_HASH = 'a' * 64
CANDIDATE_HASH = 'c' * 64


def manifest(variant='baseline'):
    """A valid view manifest for one variant of a single protected skill."""
    target = {
        'target_id': 'target_view',
        'base_revision_id': 'revision_base',
        'base_hash': BASE_HASH,
        'base_generation': 1,
        'canonical_ref': SKILL_REF,
        'identity': 'b' * 64,
        'protected_hash': 'd' * 64,
        'ownership': 'user_protected',
    }
    is_baseline = variant == 'baseline'
    body = {
        'id': 'revision_base' if is_baseline else 'candidate_view',
        'canonical_ref': target['canonical_ref'],
        'before_hash': target['base_hash'],
        'content_hash': target['base_hash'] if is_baseline else CANDIDATE_HASH,
        'identity': target['identity'],
        'authority_hash': 'e' * 64,
        'origin': variant,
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
        'source_authority_hash': 'e' * 64,
        'semantic': {
            'receipt_id': 'semantic_view',
            'binding_hash': 'f' * 64,
            'assessment_hash': '0' * 64,
            'dependency_hash': '1' * 64,
            'owner_event_key': None,
        },
        'assets': [body],
    }


def manifest_with(section, field, value, variant='baseline'):
    """A manifest with one nested field changed; section is 'target', 'semantic' or 'asset'."""
    changed = manifest(variant)
    container = changed['assets'][0] if section == 'asset' else changed[section]
    container[field] = value
    return changed


# Fields that describe runtime state or the view's own id, never part of the manifest.
FORBIDDEN_TOP_LEVEL_FIELDS = (
    'native_ready',
    'semantic_ok',
    'owner_approved',
    'view_id',
    'view_hash',
    'manifest_blob_hash',
)

REFUSED_SKILL_PATHS = (
    '../skills/reconcile/SKILL.md',
    '.claude/skills/reconcile/SKILL.md',
    'agents/reconcile.md',
    'skills/CON/SKILL.md',
    'skills/con/SKILL.md',
    'skills/com1/SKILL.md',
    'skills/reconcile/helper.py',
)

# Each asset field changed so it no longer matches the baseline target.
MISMATCHED_ASSET_FIELDS = (
    ('id', 'other_revision'),
    ('canonical_ref', 'skills/other/SKILL.md'),
    ('before_hash', 'f' * 64),
    ('identity', 'f' * 64),
    ('authority_hash', 'f' * 64),
    ('origin', 'candidate'),
    ('content_hash', 'f' * 64),
)


class ViewProtocolTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_view_protocol'),
            'The exact immutable view protocol is absent',
        )
        self.protocol = importlib.import_module('improvement_view_protocol')

    def reject(self, value):
        with self.assertRaises((ValueError, TypeError)):
            self.protocol.view_manifest(value)

    # Identity -------------------------------------------------------------------

    def test_both_variants_have_exact_stable_independent_identity(self):
        view_hashes = []
        for variant in ('baseline', 'candidate'):
            original = manifest(variant)
            validated = self.protocol.view_manifest(original)
            self.assertEqual(validated, original)
            self.assertEqual(self.protocol.view_hash(original), IM._hash(validated))
            view_hashes.append(self.protocol.view_hash(original))
            # Editing the returned copy must not reach back into the input.
            validated['assets'][0]['content_hash'] = 'f' * 64
            self.assertNotEqual(
                validated, original, 'Validation returned a mutable alias of its input'
            )
        self.assertNotEqual(*view_hashes)

    def test_ordering_changes_no_hash_but_source_authority_changes_it(self):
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

    # Shape ----------------------------------------------------------------------

    def test_runtime_flags_and_self_referential_identity_are_not_manifest_fields(self):
        for field in FORBIDDEN_TOP_LEVEL_FIELDS:
            with self.subTest(key=field):
                self.reject({**manifest(), field: True})

    def test_missing_fields_and_unsupported_versions_or_evidence_classes_reject(self):
        for field in manifest():
            incomplete = manifest()
            del incomplete[field]
            with self.subTest(key=field):
                self.reject(incomplete)
        unsupported = (
            ('version', True),
            ('version', 2),
            ('evidence_class', 'business'),
            ('variant', 'live'),
        )
        for field, value in unsupported:
            self.reject({**manifest(), field: value})

    def test_generations_policy_and_ordinal_are_bounded_integers(self):
        for field in ('context_generation', 'policy_version', 'arm_ordinal'):
            for value in (True, 1.0, -1, 2**63):
                with self.subTest(key=field, bad=value):
                    self.reject({**manifest(), field: value})
        self.reject({**manifest(), 'arm_ordinal': 4})
        self.reject(manifest_with('target', 'base_generation', True))

    def test_hashes_require_exact_lowercase_sha256(self):
        for value in ('A' * 64, 'a' * 63, '', None, True):
            self.reject({**manifest(), 'comparison_hash': value})
            self.reject(manifest_with('semantic', 'assessment_hash', value))

    def test_identifiers_are_bounded_and_never_paths(self):
        for value in ('../other', '', 'x' * 129, True):
            self.reject({**manifest(), 'candidate_id': value})
        self.reject({**manifest(), 'brain_id': 'x' * 1001})

    # Target and asset -----------------------------------------------------------

    def test_single_primary_body_cannot_expand_into_additional_assets(self):
        for assets in ([], [manifest()['assets'][0]] * 2):
            self.reject({**manifest(), 'assets': assets})
        self.reject(manifest_with('asset', 'content', 'Unpinned new instructions.'))

    def test_only_canonical_user_skill_paths_and_ownership_are_valid(self):
        for path in REFUSED_SKILL_PATHS:
            moved = manifest()
            moved['target']['canonical_ref'] = path
            moved['assets'][0]['canonical_ref'] = path
            with self.subTest(path=path):
                self.reject(moved)
        for ownership in ('system', 'pack_managed', True):
            self.reject(manifest_with('target', 'ownership', ownership))

    def test_variant_asset_and_original_target_must_match_exactly(self):
        for field, value in MISMATCHED_ASSET_FIELDS:
            with self.subTest(key=field):
                self.reject(manifest_with('asset', field, value))
        candidate = manifest('candidate')
        candidate['assets'][0]['id'] = candidate['target']['base_revision_id']
        self.reject(candidate)

    def test_semantic_owner_reference_is_data_not_an_approval_flag(self):
        reviewed = manifest_with('semantic', 'owner_event_key', 'owner-reviewed-exact-view')
        self.assertEqual(self.protocol.view_manifest(reviewed), reviewed)
        for value in (True, {}, '', 'x' * 7, 'x' * 161, 'x' * 201):
            reviewed['semantic']['owner_event_key'] = value
            self.reject(reviewed)


if __name__ == '__main__':
    unittest.main()
