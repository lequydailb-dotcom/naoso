"""Source pins for a trial keep their private inputs apart from the context text the model sees."""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import hashlib
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

SCRATCH = Path(tempfile.mkdtemp(prefix='trial-semantics-'))

# Every location the server modules read must point inside the throwaway folder
# before they are imported, otherwise they would touch the real brain.
ISOLATED_DIRS = (
    ('NAOTA_STATE_DIR', 'state'),
    ('BRAIN_PATH', 'brain'),
    ('BRAINS_DIR', 'brains'),
    ('OBSIDIAN_VAULT_PATH', 'vault'),
    ('SOURCES_PATH', 'sources'),
)
for env_name, folder in ISOLATED_DIRS:
    os.environ[env_name] = str(SCRATCH / folder)

from improvement_store import _hash

if importlib.util.find_spec('improvement_trial_semantics'):
    import improvement_trial_semantics as S
else:
    S = None

OWNER_TEXT = ' Full owner rule\r\n' * 300
EMPTY_MEMBERSHIP = {'files': [], 'links': []}
FAKE_DIGEST = 'a' * 64


def with_projection(source, projection):
    """Copy a source pin, swap its payload and keep both hashes consistent with it."""
    changed = copy.deepcopy(source)
    changed['projection'] = projection
    changed['hash'] = changed['projection_hash'] = _hash(projection)
    return changed


def owner_profile_pin():
    return {
        'kind': 'file',
        'ref': 'owner-profile',
        'locator': {'root': str(SCRATCH), 'relative': 'profile.md'},
        'role': 'protected',
        'required': True,
        'present': True,
        'identity': _hash('owner-incarnation'),
        'hash': hashlib.sha256(OWNER_TEXT.encode()).hexdigest(),
        'projection': OWNER_TEXT,
        'projection_hash': _hash(OWNER_TEXT),
    }


def membership_pin():
    return {
        'kind': 'sql',
        'ref': 'session-membership',
        'locator': {'database': str(SCRATCH / 'sessions.sqlite3'), 'scope': 'session-1'},
        'role': 'authority',
        'required': True,
        'present': True,
        'identity': _hash('database-incarnation'),
        'hash': _hash(EMPTY_MEMBERSHIP),
        'projection': copy.deepcopy(EMPTY_MEMBERSHIP),
        'projection_hash': _hash(EMPTY_MEMBERSHIP),
    }


class SemanticTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(S, 'Typed host context source records are missing')
        self.surface = {'kind': 'synthetic-dashboard', 'session_id': 'session-1', 'language': 'en'}
        self.raw = OWNER_TEXT
        self.owner = owner_profile_pin()
        self.sql = membership_pin()

    def capture(self, sources=None, **overrides):
        """Capture with the two default pins unless the test hands in its own list."""
        content = overrides.pop('content', self.raw + 'Rendered source list.')
        complete_plan = overrides.pop('complete_plan', True)
        return S.capture_semantics(
            surface=self.surface,
            sources=sources or [self.owner, self.sql],
            content=content,
            complete_plan=complete_plan,
            **overrides,
        )

    def test_typed_pins_survive_and_owner_bytes_reach_the_context(self):
        snapshot = self.capture()
        self.assertEqual(snapshot['version'], 2)
        self.assertEqual(snapshot['sources'], [self.owner, self.sql])
        self.assertIn(self.raw, snapshot['baseline_context']['content'])
        self.assertEqual(S.validate_capture(snapshot), snapshot)
        self.assertEqual(snapshot['baseline_context']['coverage'], 'complete')

    def test_pin_payload_is_not_appended_to_the_rendered_text(self):
        hidden = with_projection(
            self.sql, {'internal_permission_projection': 'private evidence, not model input'}
        )
        snapshot = self.capture([self.owner, hidden])
        self.assertNotIn('private evidence', snapshot['baseline_context']['content'])
        self.assertIn('private evidence', str(snapshot['sources']))

    def test_adding_an_absent_optional_pin_moves_the_plan_only(self):
        optional = dict(self.owner)
        optional.update(
            ref='optional-rule',
            locator={'root': str(SCRATCH), 'relative': 'optional.md'},
            required=False,
            present=False,
            identity=None,
            hash=None,
            projection=None,
            projection_hash=None,
        )
        without_optional = self.capture()
        with_optional = self.capture([self.owner, self.sql, optional])
        self.assertNotEqual(without_optional['plan_hash'], with_optional['plan_hash'])
        self.assertEqual(without_optional['baseline_context'], with_optional['baseline_context'])
        # An absent pin may not claim to be required.
        optional['required'] = True
        with self.assertRaises(ValueError):
            self.capture([self.owner, optional])

    def test_new_observation_keeps_the_plan_but_not_the_capture(self):
        earlier = self.capture()
        grown = with_projection(self.sql, {'files': ['newly-pinned.md'], 'links': []})
        later = self.capture([self.owner, grown])
        self.assertEqual(earlier['plan_hash'], later['plan_hash'])
        self.assertNotEqual(earlier, later)

    def test_shortened_owner_text_cannot_reuse_the_full_text_hash(self):
        shortened = copy.deepcopy(self.owner)
        shortened['projection'] = shortened['projection'][:100]
        shortened['projection_hash'] = _hash(shortened['projection'])
        with self.assertRaises(ValueError):
            self.capture([shortened])
        with self.assertRaisesRegex(ValueError, 'protected_text_not_rendered'):
            self.capture(content='Owner text was silently omitted')

    def test_unknown_fields_bad_role_pairs_and_forged_plan_are_refused(self):
        bad_edits = (
            {'extra': True},
            {'role': 'volatile'},
            {'kind': 'unknown'},
            {'projection_hash': FAKE_DIGEST},
        )
        for edit in bad_edits:
            with self.subTest(change=edit), self.assertRaises(ValueError):
                self.capture([{**self.owner, **edit}])
        snapshot = self.capture()
        snapshot['plan_hash'] = FAKE_DIGEST
        with self.assertRaises(ValueError):
            S.validate_capture(snapshot)

    def test_file_paths_must_be_portable_and_refs_unique_ignoring_case(self):
        def pin_at(relative):
            return {**self.owner, 'locator': {'root': str(SCRATCH), 'relative': relative}}

        for relative in ('../out.md', 'C:drive.md', 'CON', 'a:stream'):
            with self.subTest(relative=relative), self.assertRaises(ValueError):
                self.capture([pin_at(relative)])
        same_ref_upper = {**self.owner, 'ref': 'OWNER-PROFILE'}
        with self.assertRaises(ValueError):
            self.capture([self.owner, same_ref_upper])
        same_file_upper = {**pin_at('PROFILE.md'), 'ref': 'alias'}
        with self.assertRaises(ValueError):
            self.capture([self.owner, same_file_upper])

    def test_partial_plan_stays_unknown_and_secrets_are_refused(self):
        snapshot = self.capture(complete_plan=False)
        self.assertEqual(snapshot['baseline_context']['coverage'], 'unknown')
        with self.assertRaises(ValueError):
            self.capture(content='api_key=sk-' + 'a' * 40)
        leaking = with_projection(self.sql, {'api_key': 'sensitive-value'})
        with self.assertRaises(ValueError):
            self.capture([leaking])

    def test_too_large_text_is_refused_rather_than_trimmed(self):
        one_mebibyte = 1024 * 1024
        with self.assertRaisesRegex(ValueError, 'large'):
            self.capture(content='x' * (one_mebibyte + 1))
        with self.assertRaises(ValueError):
            self.capture(complete_plan=1)

    def test_protected_sql_text_and_frozen_runtime_keep_their_own_roles(self):
        project_rules = ' Full project rules\r\n'
        rules_pin = with_projection(
            {**self.sql, 'ref': 'project-rules', 'role': 'protected'}, project_rules
        )
        frozen = {'clock': '2026-10-23T11:00:00+07:00', 'usage': {'in': 10, 'out': 5}}
        runtime_pin = with_projection(
            {
                **self.sql,
                'kind': 'runtime',
                'ref': 'clock-usage',
                'role': 'volatile',
                'locator': {'name': 'frozen_clock_and_usage'},
            },
            frozen,
        )
        rendered = self.raw + project_rules + 'Rendered frozen clock'
        snapshot = self.capture([self.owner, rules_pin, runtime_pin], content=rendered)
        self.assertEqual(S.validate_capture(snapshot), snapshot)
        snapshot['sources'][-1]['hash'] = FAKE_DIGEST
        with self.assertRaises(ValueError):
            S.validate_capture(snapshot)

    def test_discovery_pin_needs_metadata_not_the_file_text(self):
        discovery = {**self.owner, 'role': 'discovery'}
        with self.assertRaisesRegex(ValueError, 'discovery_metadata'):
            self.capture([discovery])


if __name__ == '__main__':
    unittest.main()
