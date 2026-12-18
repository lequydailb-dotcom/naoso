"""Typed source records for a trial's context snapshot.

Each source carries its own projection and hashes. The rendered context the
model sees must contain protected text verbatim, but private evidence from a
source must never leak into it just because the source is listed.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import hashlib
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

SCRATCH = Path(tempfile.mkdtemp(prefix='trial-semantics-'))
# Point state into scratch before any NAOTA module reads the environment.
SCRATCH_ENV_FOLDERS = {
    'NAOTA_STATE_DIR': 'state',
    'BRAIN_PATH': 'brain',
    'BRAINS_DIR': 'brains',
    'OBSIDIAN_VAULT_PATH': 'vault',
    'SOURCES_PATH': 'sources',
}
for variable, folder in SCRATCH_ENV_FOLDERS.items():
    os.environ[variable] = str(SCRATCH / folder)

from improvement_store import _hash

if importlib.util.find_spec('improvement_trial_semantics'):
    import improvement_trial_semantics as S
else:
    S = None

EMPTY_MEMBERSHIP = {'files': [], 'links': []}


def with_projection(source, projection):
    """Copy a source with a new projection and matching hashes."""
    changed = copy.deepcopy(source)
    changed['projection'] = projection
    changed['hash'] = changed['projection_hash'] = _hash(projection)
    return changed


class SemanticTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(S, 'Typed host context source records are missing')
        self.surface = {'kind': 'synthetic-dashboard', 'session_id': 'session-1', 'language': 'en'}
        self.raw = ' Full owner rule\r\n' * 300
        self.owner = {
            'kind': 'file',
            'ref': 'owner-profile',
            'locator': {'root': str(SCRATCH), 'relative': 'profile.md'},
            'role': 'protected',
            'required': True,
            'present': True,
            'identity': _hash('owner-incarnation'),
            'hash': hashlib.sha256(self.raw.encode()).hexdigest(),
            'projection': self.raw,
            'projection_hash': _hash(self.raw),
        }
        self.sql = {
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

    def capture(self, sources=None, **changes):
        return S.capture_semantics(
            surface=self.surface,
            sources=sources or [self.owner, self.sql],
            content=changes.pop('content', self.raw + 'Rendered source list.'),
            complete_plan=changes.pop('complete_plan', True),
            **changes,
        )

    def owner_at(self, relative, **fields):
        locator = {'root': str(SCRATCH), 'relative': relative}
        return {**self.owner, 'locator': locator, **fields}

    # What a valid capture keeps ----------------------------------------------

    def test_typed_sources_and_exact_protected_bytes_are_preserved(self):
        snapshot = self.capture()
        self.assertEqual(snapshot['version'], 2)
        self.assertEqual(snapshot['sources'], [self.owner, self.sql])
        self.assertIn(self.raw, snapshot['baseline_context']['content'])
        self.assertEqual(S.validate_capture(snapshot), snapshot)
        self.assertEqual(snapshot['baseline_context']['coverage'], 'complete')

    def test_rendered_metadata_does_not_implicitly_append_source_payloads(self):
        private_sql = with_projection(
            self.sql, {'internal_permission_projection': 'private evidence, not model input'}
        )
        snapshot = self.capture([self.owner, private_sql])
        self.assertNotIn('private evidence', snapshot['baseline_context']['content'])
        self.assertIn('private evidence', str(snapshot['sources']))

    def test_protected_sql_text_and_frozen_runtime_have_distinct_roles(self):
        project_rules = ' Full project rules\r\n'
        protected_sql = {
            **with_projection(self.sql, project_rules),
            'ref': 'project-rules',
            'role': 'protected',
        }
        clock_and_usage = {'clock': '2026-10-23T11:00:00+07:00', 'usage': {'in': 10, 'out': 5}}
        runtime = {
            **with_projection(self.sql, clock_and_usage),
            'kind': 'runtime',
            'ref': 'clock-usage',
            'role': 'volatile',
            'locator': {'name': 'frozen_clock_and_usage'},
        }
        snapshot = self.capture(
            [self.owner, protected_sql, runtime],
            content=self.raw + project_rules + 'Rendered frozen clock',
        )
        self.assertEqual(S.validate_capture(snapshot), snapshot)
        snapshot['sources'][-1]['hash'] = 'a' * 64
        with self.assertRaises(ValueError):
            S.validate_capture(snapshot)

    # Plan hash versus capture --------------------------------------------------

    def test_absent_optional_and_new_source_membership_change_the_snapshot(self):
        optional_missing = self.owner_at(
            'optional.md',
            ref='optional-rule',
            required=False,
            present=False,
            identity=None,
            hash=None,
            projection=None,
            projection_hash=None,
        )
        before = self.capture()
        after = self.capture([self.owner, self.sql, optional_missing])
        self.assertNotEqual(before['plan_hash'], after['plan_hash'])
        self.assertEqual(before['baseline_context'], after['baseline_context'])
        optional_missing['required'] = True
        with self.assertRaises(ValueError):
            self.capture([self.owner, optional_missing])

    def test_observation_change_preserves_plan_but_changes_capture(self):
        before = self.capture()
        pinned_sql = with_projection(self.sql, {**EMPTY_MEMBERSHIP, 'files': ['newly-pinned.md']})
        after = self.capture([self.owner, pinned_sql])
        self.assertEqual(before['plan_hash'], after['plan_hash'])
        self.assertNotEqual(before, after)

    # What is refused -----------------------------------------------------------

    def test_rehashed_or_truncated_protected_source_cannot_keep_old_raw_hash(self):
        truncated = copy.deepcopy(self.owner)
        truncated['projection'] = truncated['projection'][:100]
        truncated['projection_hash'] = _hash(truncated['projection'])
        with self.assertRaises(ValueError):
            self.capture([truncated])
        with self.assertRaisesRegex(ValueError, 'protected_text_not_rendered'):
            self.capture(content='Owner text was silently omitted')

    def test_closed_fields_role_pairings_and_plan_are_validated(self):
        invalid_edits = (
            {'extra': True},
            {'role': 'volatile'},
            {'kind': 'unknown'},
            {'projection_hash': 'a' * 64},
        )
        for edit in invalid_edits:
            with self.subTest(change=edit), self.assertRaises(ValueError):
                self.capture([{**self.owner, **edit}])
        snapshot = self.capture()
        snapshot['plan_hash'] = 'a' * 64
        with self.assertRaises(ValueError):
            S.validate_capture(snapshot)

    def test_file_locator_is_portable_and_duplicate_ref_or_alias_rejected(self):
        for relative in ('../out.md', 'C:drive.md', 'CON', 'a:stream'):
            with self.subTest(relative=relative), self.assertRaises(ValueError):
                self.capture([self.owner_at(relative)])
        with self.assertRaises(ValueError):
            self.capture([self.owner, {**self.owner, 'ref': 'OWNER-PROFILE'}])
        # Same file under a different ref, differing only by letter case.
        case_alias = self.owner_at('PROFILE.md', ref='alias')
        with self.assertRaises(ValueError):
            self.capture([self.owner, case_alias])

    def test_unknown_coverage_is_not_upgraded_and_credentials_reject(self):
        snapshot = self.capture(complete_plan=False)
        self.assertEqual(snapshot['baseline_context']['coverage'], 'unknown')
        with self.assertRaises(ValueError):
            self.capture(content='api_key=sk-' + 'a' * 40)
        secret_sql = with_projection(self.sql, {'api_key': 'sensitive-value'})
        with self.assertRaises(ValueError):
            self.capture([secret_sql])

    def test_oversize_prompt_or_source_is_rejected_instead_of_cut(self):
        with self.assertRaisesRegex(ValueError, 'large'):
            self.capture(content='x' * (1024 * 1024 + 1))
        with self.assertRaises(ValueError):
            self.capture(complete_plan=1)

    def test_file_discovery_requires_metadata_instead_of_raw_target_text(self):
        with self.assertRaisesRegex(ValueError, 'discovery_metadata'):
            self.capture([{**self.owner, 'role': 'discovery'}])


if __name__ == '__main__':
    unittest.main()
