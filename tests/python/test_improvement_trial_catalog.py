"""The trial catalog reads the real agent, skill, workflow and loop folders without
writing anything, and never claims it saw the whole main context."""

from _paths import ROOT, SERVER  # noqa: F401

import datetime
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRATCH = Path(tempfile.mkdtemp(prefix='trial-catalog-'))

# Point every server location into the scratch folder before any server import.
ISOLATED_DIRS = (
    ('NAOTA_STATE_DIR', 'state'),
    ('BRAIN_PATH', 'brain'),
    ('BRAINS_DIR', 'brains'),
    ('OBSIDIAN_VAULT_PATH', 'vault'),
    ('SOURCES_PATH', 'sources'),
)
for env_name, folder in ISOLATED_DIRS:
    os.environ[env_name] = str(SCRATCH / folder)

import skill_router

if importlib.util.find_spec('improvement_trial_catalog'):
    import improvement_trial_catalog as C
else:
    C = None

SKILL_SUMMARY_KEYS = ('slug', 'name', 'description', 'group', 'enabled')
LOOP_SUMMARY_KEYS = ('slug', 'name', 'enabled', 'mode', 'interval_min', 'goal')


def front_matter(body, *fields):
    """Build a markdown note: one YAML line per field, then the body."""
    header = ''.join(line + '\n' for line in fields)
    return '---\n' + header + '---\n' + body


def slugs(items):
    return [item['slug'] for item in items]


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(C, 'Strict read-only production catalog observation is missing')
        self.root = Path(tempfile.mkdtemp(dir=SCRATCH))

    def write(self, relative, text):
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode('utf-8'))
        return target

    def capture(self, **options):
        return C.capture_catalog(self.root, **options)

    def present_files(self, catalog, present=True):
        return [entry for entry in catalog['files'] if bool(entry['present']) == present]

    def test_empty_brain_is_described_and_left_untouched(self):
        catalog = self.capture()
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(
            catalog['layout'], dict(agents='agents', workflows='workflows', skills='skills')
        )
        self.assertTrue(all(not folder['present'] for folder in catalog['directories']))
        self.assertEqual(
            catalog['capabilities'], dict(agents=[], skills=[], workflows=[], loops=[])
        )
        self.assertNotIn('complete', str(catalog))

    def test_skill_lookup_order_follows_the_production_router(self):
        self.write(
            'skills/.disabled/alpha/SKILL.md',
            front_matter('private body', 'name: Disabled', 'description: Canonical wins'),
        )
        self.write('.claude/skills/alpha/SKILL.md', front_matter('Fallback body', 'name: Wrong'))
        self.write(
            '.agents/beta/SKILL.md',
            front_matter('Legacy body', 'name_en: English', 'description_en: English trigger'),
        )
        catalog = self.capture(language='en')
        router_view = [
            {key: skill[key] for key in SKILL_SUMMARY_KEYS}
            for skill in skill_router.list_skills(self.root, 'en')
        ]
        self.assertEqual(catalog['capabilities']['skills'], router_view)
        self.assertEqual(len(self.present_files(catalog)), 3)
        self.assertEqual(
            [entry['relative'] for entry in self.present_files(catalog, present=False)],
            ['Naota/loop-state.json', 'Naota/skill-usage.json'],
        )
        self.assertNotIn('private body', str(catalog))
        self.assertNotIn('Fallback body', str(catalog))

    def test_moving_from_the_legacy_agent_folder_is_noticed(self):
        self.write('Naota/agents/old.md', front_matter('body', 'name: Legacy'))
        legacy = self.capture()
        self.assertEqual(legacy['layout']['agents'], 'Naota/agents')
        self.write('agents/new.md', front_matter('body', 'name: Canonical'))
        flat = self.capture()
        self.assertEqual(flat['layout']['agents'], 'agents')
        agent_names = [agent['name'] for agent in flat['capabilities']['agents']]
        self.assertEqual(agent_names, ['Canonical'])
        self.assertNotEqual(legacy, flat)

    def test_body_edit_shows_in_file_hashes_but_body_text_never_leaks(self):
        fields = ('name: A', 'role: Helper', 'tags: [One, Two]')
        agent_file = self.write('agents/a.md', front_matter('SECRET EVALUATOR ANSWER', *fields))
        before = self.capture()
        self.assertEqual(before['capabilities']['agents'][0]['tags'], ['One', 'Two'])
        self.assertNotIn('SECRET EVALUATOR ANSWER', str(before))
        agent_file.write_text(front_matter('changed body', *fields), encoding='utf-8')
        after = self.capture()
        self.assertEqual(before['capabilities'], after['capabilities'])
        self.assertNotEqual(before['files'], after['files'])

    def test_workflow_and_loop_summaries_are_normalized_like_production(self):
        self.write(
            'workflows/w.md',
            front_matter(
                'private', 'name: W', 'status: on', 'steps:', '  - agent: a', '  - task: x'
            ),
        )
        self.write(
            'Naota/loops/daily.md',
            front_matter(
                'private',
                'name: D',
                'enabled: false',
                'interval_min: 1',
                'mode: invalid',
                'goal: invalid',
            ),
        )
        self.write('Naota/loop-state.json', '{"daily":{"auto_paused_reason":"owner paused"}}')
        capabilities = self.capture()['capabilities']
        expected_workflow = dict(
            slug='w',
            name='W',
            status='active',
            description='',
            group='Chung',
            agents=['a', None],
            n_steps=2,
        )
        expected_loop = dict(
            slug='daily',
            name='D',
            enabled=False,
            mode='full',
            interval_min=5,
            goal='custom',
            paused=True,
        )
        self.assertEqual(capabilities['workflows'][0], expected_workflow)
        self.assertEqual(capabilities['loops'][0], expected_loop)

    def test_router_order_comes_from_the_captured_usage_file(self):
        for slug in ('a', 'b'):
            self.write(
                f'skills/{slug}/SKILL.md',
                front_matter('body', f'name: {slug}', 'description: trigger'),
            )
        self.write(
            'Naota/skill-usage.json', '{"b":{"pinned":true,"use_count":2,"last_used_at":10}}'
        )
        catalog = self.capture()
        router = catalog['router']
        self.assertEqual(slugs(router['visible']), ['b', 'a'])
        self.assertEqual(router['hidden_count'], 0)
        self.assertNotIn('read_usage', str(catalog))

    def test_broken_usage_json_fails_instead_of_reading_as_empty(self):
        for broken in ('{"a":1,"a":2}', '{bad', '{"a":NaN}', '[]'):
            with self.subTest(text=broken):
                self.write('Naota/skill-usage.json', broken)
                with self.assertRaises(ValueError):
                    self.capture()

    def test_secret_in_a_note_or_bad_yaml_fails_without_echoing_the_secret(self):
        token = 'sk-' + 'a' * 40
        agent_file = self.write('agents/a.md', front_matter('api_key=' + token, 'name: A'))
        with self.assertRaises(ValueError) as failure:
            self.capture()
        self.assertNotIn(token, str(failure.exception))
        agent_file.write_text(front_matter('body', 'name: [broken'), encoding='utf-8')
        with self.assertRaises(ValueError):
            self.capture()

    def test_replacing_a_file_with_identical_bytes_is_still_a_new_file(self):
        skill_file = self.write('skills/a/SKILL.md', front_matter('body', 'name: A'))
        before = self.capture()
        twin = skill_file.with_suffix('.new')
        twin.write_bytes(skill_file.read_bytes())
        twin.replace(skill_file)
        self.assertNotEqual(before['files'], self.capture()['files'])

    def test_a_file_added_during_the_scan_aborts_the_capture(self):
        self.write('agents/a.md', front_matter('body', 'name: A'))
        real_read = C._read
        already_added = []

        def read_then_add_agent(source):
            result = real_read(source)
            if not already_added:
                already_added.append(True)
                self.write('agents/b.md', front_matter('body', 'name: B'))
            return result

        with (
            patch.object(C, '_read', side_effect=read_then_add_agent),
            self.assertRaisesRegex(ValueError, 'changed'),
        ):
            self.capture()

    def test_too_many_files_fail_rather_than_being_cut(self):
        for name in ('a', 'b'):
            self.write(f'agents/{name}.md', front_matter('body', f'name: {name.upper()}'))
        with patch.object(C, 'MAX_CATALOG_FILES', 1), self.assertRaisesRegex(ValueError, 'large'):
            self.capture()

    def test_hard_link_to_a_file_outside_the_brain_is_refused(self):
        outside = self.root.parent / f'{self.root.name}-private.md'
        outside.write_text(front_matter('private', 'name: Private'), encoding='utf-8')
        (self.root / 'agents').mkdir()
        os.link(outside, self.root / 'agents/a.md')
        with self.assertRaisesRegex(ValueError, 'linked'):
            self.capture()

    def test_yaml_anchor_expansion_is_refused(self):
        self.write(
            'agents/a.md',
            front_matter('body', 'name: A', 'x: &base [a, b, c]', 'skills: [*base, *base]'),
        )
        with self.assertRaisesRegex(ValueError, 'frontmatter'):
            self.capture()

    def test_yaml_dates_in_a_loop_match_the_production_loop_reader(self):
        import self_improve

        self.write(
            'Naota/loops/daily.md',
            front_matter(
                'private',
                'name: Daily',
                'enabled: true',
                'updated: 2026-10-22',
                'created: 2026-10-22T12:00:00Z',
            ),
        )
        catalog = self.capture()
        parsed_meta = {'name': 'Daily', 'enabled': True, 'updated': datetime.date(2026, 10, 22)}
        production = self_improve.LoopFeature._norm_loop(None, parsed_meta, 'private', 'daily')
        expected = {key: production[key] for key in LOOP_SUMMARY_KEYS}
        expected['paused'] = False
        self.assertEqual(catalog['capabilities']['loops'][0], expected)
        loop_file = next(
            entry for entry in catalog['files'] if entry['relative'] == 'Naota/loops/daily.md'
        )
        self.assertEqual(loop_file['projection']['updated'], '2026-10-22')
        self.assertEqual(loop_file['projection']['created'], '2026-10-22T12:00:00+00:00')

    def test_file_name_case_follows_what_production_discovery_finds(self):
        self.write('agents/helper.MD', front_matter('private', 'name: Upper suffix'))
        self.write(
            'skills/demo/skill.md',
            front_matter('private', 'name: Lower file', 'description: Trigger'),
        )
        catalog = self.capture()
        on_disk_agents = [found.stem for found in sorted((self.root / 'agents').glob('*.md'))]
        self.assertEqual(slugs(catalog['capabilities']['agents']), on_disk_agents)
        self.assertEqual(
            slugs(catalog['capabilities']['skills']), slugs(skill_router.list_skills(self.root))
        )
        # Only a case-insensitive file system resolves the upper-case lookup.
        if (self.root / 'skills/demo/SKILL.md').is_file():
            self.assertTrue(
                any(entry['relative'] == 'skills/demo/skill.md' for entry in catalog['files'])
            )


if __name__ == '__main__':
    unittest.main()
