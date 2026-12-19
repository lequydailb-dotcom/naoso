"""A reference resolves only to the exact granted file its declaring document points at.

Same file names elsewhere, the proposal folder, foreign roots, external URLs and
'../' escapes must never stand in for the declared target.
"""

from _paths import ROOT, SERVER  # noqa: F401

import tempfile
import unittest
from pathlib import Path

from improvement_trial_context import ContextSource, capture_context
from improvement_dependency_evidence import dependency_evidence

SKILL_FILE = 'skills/report/SKILL.md'
CHECKS = 'skills/report/references/checks.md'
USES_CHECKS = b'Use references/checks.md\n'


def _place(root, relative, text):
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


def _capture(sources):
    return capture_context(
        sources, surface={'kind': 'synthetic-dependency-identity'}, complete_plan=True
    )


def node_refs(evidence):
    return [node['ref'] for node in evidence['nodes']]


class DependencyIdentityTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)

    def evidence(self, granted_files, skill_body=USES_CHECKS):
        """Write and grant each (ref, relative path, text), then resolve the skill body."""
        sources = []
        for ref, relative, text in granted_files:
            _place(self.root, relative, text)
            sources.append(ContextSource(ref, self.root, relative))
        return dependency_evidence(
            _capture(sources), SKILL_FILE, skill_body, skill_body, candidate_root=self.root
        )

    def test_absent_nested_sibling_cannot_bind_an_unrelated_root_file(self):
        evidence = self.evidence(
            [
                ('checks', CHECKS, '[child](child.md)\n'),
                ('unrelated-child', 'child.md', 'Unrelated granted root file.\n'),
            ]
        )
        self.assertEqual(evidence['verdict'], 'unknown')
        self.assertEqual(node_refs(evidence), ['checks'])
        self.assertEqual(evidence['unresolved'][0]['reference'], 'child.md')

    def test_absent_nested_sibling_cannot_fall_back_to_proposal_directory(self):
        evidence = self.evidence(
            [
                ('checks', CHECKS, '[child](child.md)\n'),
                ('candidate-child', 'skills/report/child.md', 'Not the declared sibling.\n'),
            ]
        )
        self.assertEqual(evidence['verdict'], 'unknown')
        self.assertNotIn('candidate-child', node_refs(evidence))

    def test_parent_relative_link_normalizes_to_its_actual_granted_file(self):
        evidence = self.evidence(
            [
                ('checks', CHECKS, '[notes](../notes.md)\n'),
                ('notes', 'skills/report/notes.md', 'The exact declared parent file.\n'),
            ]
        )
        self.assertEqual(evidence['verdict'], 'pass')
        self.assertEqual(node_refs(evidence), ['checks', 'notes'])
        self.assertEqual(evidence['unresolved'], [])

    def test_explicit_root_relative_plain_reference_keeps_its_identity(self):
        evidence = self.evidence(
            [('checks', CHECKS, 'Authorized checks.\n')],
            skill_body=b'Use skills/report/references/checks.md\n',
        )
        self.assertEqual(evidence['verdict'], 'pass')
        self.assertEqual(node_refs(evidence), ['checks'])

    def test_real_sibling_and_unrelated_same_name_are_not_ambiguous(self):
        evidence = self.evidence(
            [
                ('checks', CHECKS, '[child](child.md)\n'),
                ('sibling', 'skills/report/references/child.md', 'Declared sibling.\n'),
                ('root-child', 'child.md', 'Unrelated file.\n'),
            ]
        )
        self.assertEqual(evidence['verdict'], 'pass')
        self.assertEqual(node_refs(evidence), ['checks', 'sibling'])

    def test_plain_and_markdown_same_spelling_preserve_both_declared_identities(self):
        # The plain mention and the Markdown link name different files; only one is granted.
        markdown_target = (
            'markdown-target',
            'skills/report/skills/shared/checks.md',
            'Only the Markdown target is granted.\n',
        )
        evidence = self.evidence(
            [markdown_target],
            skill_body=b'Use skills/shared/checks.md.\nSee [other](skills/shared/checks.md).\n',
        )
        self.assertEqual(evidence['verdict'], 'unknown')
        self.assertTrue(evidence['unresolved'])

    def test_plain_external_uri_cannot_certify_a_local_granted_suffix(self):
        evidence = self.evidence(
            [('local-suffix', 'skills/shared/checks.md', 'Not the remote document.\n')],
            skill_body=b'See https://example.invalid/skills/shared/checks.md\n',
        )
        self.assertEqual(evidence['verdict'], 'unknown')
        self.assertEqual(evidence['nodes'], [])

    def test_markdown_external_uri_cannot_certify_a_local_granted_suffix(self):
        evidence = self.evidence(
            [
                ('checks', CHECKS, '[child](https://example.invalid/skills/shared/checks.md)\n'),
                ('local-suffix', 'skills/shared/checks.md', 'Not the remote document.\n'),
            ]
        )
        self.assertEqual(evidence['verdict'], 'unknown')
        self.assertEqual(node_refs(evidence), ['checks'])

    def test_encoded_markdown_name_resolves_the_actual_granted_file(self):
        evidence = self.evidence(
            [
                ('checks', CHECKS, '[child](child%20notes.md)\n'),
                ('child', 'skills/report/references/child notes.md', 'The exact decoded target.\n'),
            ]
        )
        self.assertEqual(evidence['verdict'], 'pass')
        self.assertEqual(node_refs(evidence), ['checks', 'child'])

    def test_a_relative_reference_cannot_adopt_the_same_file_path_from_a_foreign_root(self):
        with tempfile.TemporaryDirectory() as foreign_folder:
            foreign_root = Path(foreign_folder)
            foreign_checks = foreign_root / CHECKS
            foreign_checks.parent.mkdir(parents=True)
            foreign_checks.write_text('Granted context, but not the candidate root.\n')
            capture = _capture([ContextSource('foreign', foreign_root, CHECKS)])
            evidence = dependency_evidence(
                capture, SKILL_FILE, USES_CHECKS, USES_CHECKS, candidate_root=self.root
            )
            self.assertEqual(evidence['verdict'], 'unknown')
            self.assertEqual(evidence['nodes'], [])

    def test_relative_traversal_cannot_escape_its_declaring_root(self):
        brain = self.root / 'brain'
        declaring = brain / CHECKS
        declaring.parent.mkdir(parents=True)
        declaring.write_text('[outside](../../../../outside.md)\n')
        # The target is granted too, but under a different root than the declaring file.
        (self.root / 'outside.md').write_text('An explicitly granted separate context root.\n')
        capture = _capture(
            [
                ContextSource('checks', brain, CHECKS),
                ContextSource('outside', self.root, 'outside.md'),
            ]
        )
        evidence = dependency_evidence(
            capture, SKILL_FILE, USES_CHECKS, USES_CHECKS, candidate_root=brain
        )
        self.assertEqual(evidence['verdict'], 'unknown')
        self.assertEqual(node_refs(evidence), ['checks'])


if __name__ == '__main__':
    unittest.main()
