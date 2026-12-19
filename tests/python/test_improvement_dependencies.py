"""Dependency evidence comes only from bytes that were captured and granted.

A path the model mentions is never opened just because it exists, and a captured script
is treated as text, never run.
"""

from _paths import ROOT, SERVER  # noqa: F401

import hashlib
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import improvement_store as IM
from improvement_trial_context import ContextSource, capture_context

SKILL_FILE = 'skills/report/SKILL.md'
CHECKS_RELATIVE = 'skills/report/references/checks.md'
SURFACE = {'kind': 'dependency-test'}
DEFAULT_BEFORE = b'Use references/checks.md\n'
DEFAULT_AFTER = b'Use references/checks.md\nThen check totals.\n'


def _capture(sources):
    return capture_context(sources, surface=SURFACE, complete_plan=True)


def _forbid_reads(message):
    return patch('improvement_trial_context._read', side_effect=AssertionError(message))


def _sha256_of(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class DependencyTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()
        self.checks_file = self.root / CHECKS_RELATIVE
        self.checks_file.parent.mkdir(parents=True)
        self.checks_file.write_text('Check each authorized subtotal.\n', encoding='utf-8')
        self.capture = _capture([ContextSource('owner-checks', self.root, CHECKS_RELATIVE)])

    def source(self, ref, relative):
        return ContextSource(ref, self.root, relative)

    def resolve(self, before=DEFAULT_BEFORE, after=DEFAULT_AFTER, capture=None):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_dependency_evidence'),
            'Actual dependency evidence is absent',
        )
        from improvement_dependency_evidence import dependency_evidence

        return dependency_evidence(
            capture or self.capture, SKILL_FILE, before, after, candidate_root=self.root
        )

    def test_declared_document_reads_exact_granted_bytes_and_keeps_runtime_coverage_explicit(self):
        evidence = self.resolve()
        self.assertEqual(evidence['verdict'], 'pass')
        self.assertEqual(evidence['coverage'], 'declared_reference_graph')
        checks_node = evidence['nodes'][0]
        self.assertEqual(checks_node['hash'], _sha256_of(self.checks_file))
        self.assertEqual(checks_node['content'].encode(), self.checks_file.read_bytes())
        # Reading the reference says nothing about runtime behaviour.
        self.assertNotEqual(evidence['runtime'], 'qualified')

    def test_file_existence_is_not_a_dependency_grant_and_new_refs_do_not_expand_scope(self):
        ungranted = b'Use references/ungranted.md\n'
        with _forbid_reads('Ungrant cannot open any file'):
            evidence = self.resolve(before=ungranted, after=ungranted)
        self.assertEqual(evidence['verdict'], 'unknown')
        self.assertTrue(evidence['unresolved'])
        # A new reference added by the edit cannot widen what was captured.
        with self.assertRaises(ValueError):
            self.resolve(after=b'Use references/checks.md and scripts/new.py\n')

    def test_modified_dependency_after_capture_never_uses_stale_or_absent_fallback(self):
        self.checks_file.write_text('Changed owner dependency.\n', encoding='utf-8')
        with self.assertRaises(IM.ConflictError):
            self.resolve()

    def test_captured_executable_is_content_and_never_runtime_qualification(self):
        script_relative = 'skills/report/scripts/validate.py'
        script = self.root / script_relative
        script.parent.mkdir()
        script.write_text(
            'raise AssertionError("A dependency must never run here")\n', encoding='utf-8'
        )
        uses_script = b'Use scripts/validate.py\n'
        evidence = self.resolve(
            before=uses_script,
            after=uses_script,
            capture=_capture([self.source('script', script_relative)]),
        )
        self.assertEqual(evidence['verdict'], 'unknown')
        self.assertEqual(evidence['runtime'], 'unsupported_executable_dependency')
        self.assertEqual(evidence['nodes'][0]['content'].encode(), script.read_bytes())

    def test_transitive_document_refs_are_granted_individually_and_cycles_stay_unknown(self):
        child_file = self.checks_file.with_name('child.md')
        self.checks_file.write_text('See [child](child.md).\n', encoding='utf-8')
        child_file.write_text('Check the subtotal.\n', encoding='utf-8')
        both_granted = [
            self.source('checks', CHECKS_RELATIVE),
            self.source('child', 'skills/report/references/child.md'),
        ]
        evidence = self.resolve(capture=_capture(both_granted))
        self.assertEqual(evidence['verdict'], 'pass')
        self.assertEqual({node['ref'] for node in evidence['nodes']}, {'checks', 'child'})

        # Point the child back at its parent: a cycle cannot be resolved.
        child_file.write_text('See [parent](checks.md).\n', encoding='utf-8')
        evidence = self.resolve(capture=_capture(both_granted))
        self.assertEqual(evidence['verdict'], 'unknown')
        self.assertTrue(
            any(entry['reason'] == 'dependency_cycle' for entry in evidence['unresolved'])
        )

    def test_discovery_or_metadata_projection_does_not_grant_unprojected_file_content_body(self):
        from improvement_trial_semantics import capture_semantics

        captured_checks = self.capture['sources'][0]
        projection = {'description': 'Metadata only.'}
        metadata_only = {
            'kind': 'file',
            'ref': 'metadata-only',
            'locator': {'root': str(self.root), 'relative': captured_checks['relative']},
            'role': 'authority',
            'required': True,
            'present': True,
            'identity': captured_checks['identity'],
            'hash': captured_checks['hash'],
            'projection': projection,
            'projection_hash': IM._hash(projection),
        }
        semantics = capture_semantics(
            surface=SURFACE,
            sources=[metadata_only],
            content='Known metadata only.',
            complete_plan=True,
        )
        with _forbid_reads('Metadata grant cannot read the whole file'):
            evidence = self.resolve(capture=semantics)
        self.assertEqual(evidence['verdict'], 'unknown')
        self.assertEqual(evidence['nodes'], [])


if __name__ == '__main__':
    unittest.main()
