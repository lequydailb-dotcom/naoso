"""Evidence about dependencies may only come from bytes that were captured and granted.

A path the model names is never opened just because it is on disk, and a captured script is
read as text, never executed.
"""

from _paths import ROOT, SERVER  # noqa: F401

import hashlib
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from improvement_store import ConflictError, _hash
from improvement_trial_context import ContextSource, capture_context

SKILL = 'skills/report/SKILL.md'
CHECKS = 'skills/report/references/checks.md'
CHILD = 'skills/report/references/child.md'
SCRIPT = 'skills/report/scripts/validate.py'
SURFACE = {'kind': 'dependency-test'}
BEFORE = b'Use references/checks.md\n'
AFTER = b'Use references/checks.md\nThen check totals.\n'


def capture(*sources):
    return capture_context(list(sources), surface=SURFACE, complete_plan=True)


def no_reads(why):
    return patch('improvement_trial_context._read', side_effect=AssertionError(why))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class DependencyTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.checks = self.root / CHECKS
        self.checks.parent.mkdir(parents=True)
        self.checks.write_text('Every authorized subtotal gets checked.\n', encoding='utf-8')
        self.captured = capture(self.grant('owner-checks', CHECKS))

    def grant(self, ref, relative):
        return ContextSource(ref, self.root, relative)

    def evidence(self, before=BEFORE, after=AFTER, captured=None):
        spec = importlib.util.find_spec('improvement_dependency_evidence')
        self.assertIsNotNone(spec, 'Actual dependency evidence is absent')
        from improvement_dependency_evidence import dependency_evidence

        used = self.captured if captured is None else captured
        return dependency_evidence(used, SKILL, before, after, candidate_root=self.root)

    def test_a_declared_document_reads_the_granted_bytes_and_says_nothing_of_runtime(self):
        found = self.evidence()
        self.assertEqual(found['verdict'], 'pass')
        self.assertEqual(found['coverage'], 'declared_reference_graph')
        node = found['nodes'][0]
        self.assertEqual(node['hash'], digest(self.checks))
        self.assertEqual(node['content'].encode(), self.checks.read_bytes())
        # Having read a reference proves nothing about how it behaves at runtime.
        self.assertNotEqual(found['runtime'], 'qualified')

    def test_a_file_on_disk_is_no_grant_and_a_new_reference_cannot_widen_scope(self):
        missing = b'Use references/ungranted.md\n'
        with no_reads('Ungrant cannot open any file'):
            found = self.evidence(before=missing, after=missing)
        self.assertEqual(found['verdict'], 'unknown')
        self.assertTrue(found['unresolved'])
        # A reference the edit adds cannot stretch what was captured.
        widened = b'Use references/checks.md and scripts/new.py\n'
        self.assertRaises(ValueError, self.evidence, after=widened)

    def test_a_dependency_changed_after_capture_has_no_stale_fallback(self):
        self.checks.write_text('The owner changed this dependency.\n', encoding='utf-8')
        self.assertRaises(ConflictError, self.evidence)

    def test_a_captured_script_is_content_and_never_runtime_qualification(self):
        tool = self.root / SCRIPT
        tool.parent.mkdir()
        tool.write_text(
            "raise AssertionError('Dependencies are never executed')\n", encoding='utf-8'
        )
        mention = b'Use scripts/validate.py\n'
        found = self.evidence(mention, mention, capture(self.grant('script', SCRIPT)))
        self.assertEqual(found['verdict'], 'unknown')
        self.assertEqual(found['runtime'], 'unsupported_executable_dependency')
        self.assertEqual(found['nodes'][0]['content'].encode(), tool.read_bytes())

    def test_nested_references_need_their_own_grant_and_a_loop_stays_unknown(self):
        nested = self.checks.with_name('child.md')
        self.checks.write_text('See [child](child.md).\n', encoding='utf-8')
        nested.write_text('The subtotal gets checked.\n', encoding='utf-8')
        granted = (self.grant('checks', CHECKS), self.grant('child', CHILD))
        found = self.evidence(captured=capture(*granted))
        self.assertEqual(found['verdict'], 'pass')
        self.assertEqual({n['ref'] for n in found['nodes']}, {'checks', 'child'})

        # Once the child links back to its parent, the loop cannot be resolved.
        nested.write_text('See [parent](checks.md).\n', encoding='utf-8')
        found = self.evidence(captured=capture(*granted))
        self.assertEqual(found['verdict'], 'unknown')
        reasons = [item['reason'] for item in found['unresolved']]
        self.assertTrue('dependency_cycle' in reasons)

    def test_a_metadata_projection_does_not_grant_the_body_of_the_file(self):
        from improvement_trial_semantics import capture_semantics

        first = self.captured['sources'][0]
        summary = {'description': 'Metadata only.'}
        source = dict(
            kind='file',
            ref='metadata-only',
            locator={'root': str(self.root), 'relative': first['relative']},
            role='authority',
            required=True,
            present=True,
            identity=first['identity'],
            hash=first['hash'],
            projection=summary,
            projection_hash=_hash(summary),
        )
        semantics = capture_semantics(
            surface=SURFACE, sources=[source], content='Known metadata only.', complete_plan=True
        )
        with no_reads('Metadata grant cannot read the whole file'):
            found = self.evidence(captured=semantics)
        self.assertEqual(found['verdict'], 'unknown')
        self.assertEqual(found['nodes'], [])


if __name__ == '__main__':
    unittest.main()
