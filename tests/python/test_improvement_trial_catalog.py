"""The agent/skill/workflow/loop catalog captured from a real scratch brain.

The capture is read-only metadata: it must match what production discovery
would list, never quote file bodies, and never pass itself off as the complete
main-chat context.
"""

from _paths import ROOT, SERVER  # noqa: F401

import datetime
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRATCH = Path(tempfile.mkdtemp(prefix='trial-catalog-'))
# Point state into scratch before skill_router or the catalog module are imported.
SCRATCH_ENV_FOLDERS = {
    'NAOTA_STATE_DIR': 'state',
    'BRAIN_PATH': 'brain',
    'BRAINS_DIR': 'brains',
    'OBSIDIAN_VAULT_PATH': 'vault',
    'SOURCES_PATH': 'sources',
}
for variable, folder in SCRATCH_ENV_FOLDERS.items():
    os.environ[variable] = str(SCRATCH / folder)

import skill_router

if importlib.util.find_spec('improvement_trial_catalog'):
    import improvement_trial_catalog as C
else:
    C = None


def note(frontmatter, body='body'):
    """A markdown file with the given frontmatter lines and body."""
    return '---\n' + frontmatter + '\n---\n' + body


SKILL_FIELDS = ('slug', 'name', 'description', 'group', 'enabled')
LOOP_FIELDS = ('slug', 'name', 'enabled', 'mode', 'interval_min', 'goal')


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(C, 'Strict read-only production catalog observation is missing')
        self.root = Path(tempfile.mkdtemp(dir=SCRATCH))

    def write(self, relative, text):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode('utf-8'))
        return path

    def capture(self, **kwargs):
        return C.capture_catalog(self.root, **kwargs)

    # Agreement with production discovery ---------------------------------------

    def test_absent_layout_is_recorded_without_creating_directories(self):
        catalog = self.capture()
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(
            catalog['layout'], {'agents': 'agents', 'workflows': 'workflows', 'skills': 'skills'}
        )
        self.assertTrue(all(not entry['present'] for entry in catalog['directories']))
        self.assertEqual(
            catalog['capabilities'], {'agents': [], 'skills': [], 'workflows': [], 'loops': []}
        )
        self.assertNotIn('complete', str(catalog))

    def test_canonical_disabled_and_mirror_precedence_match_production(self):
        self.write(
            'skills/.disabled/alpha/SKILL.md',
            note('name: Disabled\ndescription: Canonical wins', 'private body'),
        )
        self.write('.claude/skills/alpha/SKILL.md', note('name: Wrong', 'Fallback body'))
        self.write(
            '.agents/beta/SKILL.md',
            note('name_en: English\ndescription_en: English trigger', 'Legacy body'),
        )
        catalog = self.capture(language='en')
        production = [
            {key: skill[key] for key in SKILL_FIELDS}
            for skill in skill_router.list_skills(self.root, 'en')
        ]
        self.assertEqual(catalog['capabilities']['skills'], production)
        self.assertEqual(len([entry for entry in catalog['files'] if entry['present']]), 3)
        self.assertEqual(
            [entry['relative'] for entry in catalog['files'] if not entry['present']],
            ['Naota/loop-state.json', 'Naota/skill-usage.json'],
        )
        self.assertNotIn('private body', str(catalog))
        self.assertNotIn('Fallback body', str(catalog))

    def test_new_membership_and_legacy_to_canonical_layout_are_observed(self):
        self.write('Naota/agents/old.md', note('name: Legacy'))
        legacy_layout = self.capture()
        self.assertEqual(legacy_layout['layout']['agents'], 'Naota/agents')
        self.write('agents/new.md', note('name: Canonical'))
        canonical_layout = self.capture()
        self.assertEqual(canonical_layout['layout']['agents'], 'agents')
        self.assertEqual(
            [agent['name'] for agent in canonical_layout['capabilities']['agents']], ['Canonical']
        )
        self.assertNotEqual(legacy_layout, canonical_layout)

    def test_workflow_and_loop_projection_match_current_normalization(self):
        self.write(
            'workflows/w.md',
            note('name: W\nstatus: on\nsteps:\n  - agent: a\n  - task: x', 'private'),
        )
        self.write(
            'Naota/loops/daily.md',
            note(
                'name: D\nenabled: false\ninterval_min: 1\nmode: invalid\ngoal: invalid', 'private'
            ),
        )
        self.write('Naota/loop-state.json', '{"daily":{"auto_paused_reason":"owner paused"}}')
        catalog = self.capture()
        self.assertEqual(
            catalog['capabilities']['workflows'][0],
            {
                'slug': 'w',
                'name': 'W',
                'status': 'active',
                'description': '',
                'group': 'Chung',
                'agents': ['a', None],
                'n_steps': 2,
            },
        )
        # Invalid values are normalized the way production does, not echoed back.
        self.assertEqual(
            catalog['capabilities']['loops'][0],
            {
                'slug': 'daily',
                'name': 'D',
                'enabled': False,
                'mode': 'full',
                'interval_min': 5,
                'goal': 'custom',
                'paused': True,
            },
        )

    def test_ordinary_yaml_dates_match_production_loop_normalization(self):
        import self_improve

        self.write(
            'Naota/loops/daily.md',
            note(
                'name: Daily\nenabled: true\nupdated: 2026-10-22\ncreated: 2026-10-22T12:00:00Z',
                'private',
            ),
        )
        catalog = self.capture()
        normalized = self_improve.LoopFeature._norm_loop(
            None,
            {'name': 'Daily', 'enabled': True, 'updated': datetime.date(2026, 10, 22)},
            'private',
            'daily',
        )
        expected = {key: normalized[key] for key in LOOP_FIELDS}
        expected['paused'] = False
        self.assertEqual(catalog['capabilities']['loops'][0], expected)
        loop_file = next(
            entry for entry in catalog['files'] if entry['relative'] == 'Naota/loops/daily.md'
        )
        self.assertEqual(loop_file['projection']['updated'], '2026-10-22')
        self.assertEqual(loop_file['projection']['created'], '2026-10-22T12:00:00+00:00')

    def test_native_filename_case_lookup_matches_real_production_discovery(self):
        self.write('agents/helper.MD', note('name: Upper suffix', 'private'))
        self.write(
            'skills/demo/skill.md', note('name: Lower file\ndescription: Trigger', 'private')
        )
        catalog = self.capture()
        self.assertEqual(
            [agent['slug'] for agent in catalog['capabilities']['agents']],
            [path.stem for path in sorted((self.root / 'agents').glob('*.md'))],
        )
        self.assertEqual(
            [skill['slug'] for skill in catalog['capabilities']['skills']],
            [skill['slug'] for skill in skill_router.list_skills(self.root)],
        )
        # On a case-insensitive file system the lower-case file also answers to SKILL.md.
        if (self.root / 'skills/demo/SKILL.md').is_file():
            self.assertTrue(
                any(entry['relative'] == 'skills/demo/skill.md' for entry in catalog['files'])
            )

    def test_router_priority_uses_captured_sidecar_without_live_reads(self):
        for slug in ('a', 'b'):
            self.write(f'skills/{slug}/SKILL.md', note(f'name: {slug}\ndescription: trigger'))
        self.write(
            'Naota/skill-usage.json', '{"b":{"pinned":true,"use_count":2,"last_used_at":10}}'
        )
        catalog = self.capture()
        self.assertEqual([skill['slug'] for skill in catalog['router']['visible']], ['b', 'a'])
        self.assertEqual(catalog['router']['hidden_count'], 0)
        self.assertNotIn('read_usage', str(catalog))

    # Bodies and file identity ----------------------------------------------------

    def test_metadata_and_body_hash_drift_are_both_retained_without_body_injection(self):
        frontmatter = 'name: A\nrole: Helper\ntags: [One, Two]'
        agent = self.write('agents/a.md', note(frontmatter, 'SECRET EVALUATOR ANSWER'))
        before = self.capture()
        self.assertEqual(before['capabilities']['agents'][0]['tags'], ['One', 'Two'])
        self.assertNotIn('SECRET EVALUATOR ANSWER', str(before))
        agent.write_text(note(frontmatter, 'changed body'), encoding='utf-8')
        after = self.capture()
        self.assertEqual(before['capabilities'], after['capabilities'])
        self.assertNotEqual(before['files'], after['files'])

    def test_same_bytes_replacement_changes_file_identity(self):
        skill = self.write('skills/a/SKILL.md', note('name: A'))
        before = self.capture()
        replacement = skill.with_suffix('.new')
        replacement.write_bytes(skill.read_bytes())
        replacement.replace(skill)
        self.assertNotEqual(before['files'], self.capture()['files'])

    def test_mid_scan_membership_change_cannot_return_a_mixed_catalog(self):
        self.write('agents/a.md', note('name: A'))
        real_read = C._read
        added = []

        def read_then_add_agent(source):
            content = real_read(source)
            if not added:
                added.append(True)
                self.write('agents/b.md', note('name: B'))
            return content

        with (
            patch.object(C, '_read', side_effect=read_then_add_agent),
            self.assertRaisesRegex(ValueError, 'changed'),
        ):
            self.capture()

    # Refusals --------------------------------------------------------------------

    def test_malformed_or_duplicate_json_is_rejected_instead_of_empty_fallback(self):
        for text in ('{"a":1,"a":2}', '{bad', '{"a":NaN}', '[]'):
            with self.subTest(text=text):
                self.write('Naota/skill-usage.json', text)
                with self.assertRaises(ValueError):
                    self.capture()

    def test_credential_source_and_invalid_frontmatter_fail_without_secret_in_error(self):
        secret = 'sk-' + 'a' * 40
        agent = self.write('agents/a.md', note('name: A', 'api_key=' + secret))
        with self.assertRaises(ValueError) as caught:
            self.capture()
        self.assertNotIn(secret, str(caught.exception))
        agent.write_text(note('name: [broken'), encoding='utf-8')
        with self.assertRaises(ValueError):
            self.capture()

    def test_resource_limits_reject_instead_of_truncating(self):
        self.write('agents/a.md', note('name: A'))
        self.write('agents/b.md', note('name: B'))
        with patch.object(C, 'MAX_CATALOG_FILES', 1), self.assertRaisesRegex(ValueError, 'large'):
            self.capture()

    def test_hard_linked_catalog_file_is_not_an_authorized_brain_source(self):
        outside = self.root.parent / (self.root.name + '-private.md')
        outside.write_text(note('name: Private', 'private'), encoding='utf-8')
        (self.root / 'agents').mkdir()
        os.link(outside, self.root / 'agents/a.md')
        with self.assertRaisesRegex(ValueError, 'linked'):
            self.capture()

    def test_yaml_aliases_are_rejected_before_expanding_projection(self):
        self.write('agents/a.md', note('name: A\nx: &base [a, b, c]\nskills: [*base, *base]'))
        with self.assertRaisesRegex(ValueError, 'frontmatter'):
            self.capture()


if __name__ == '__main__':
    unittest.main()
