"""Frozen skill views stop resolving when the owner's real files or authority change.

Each case builds a disposable brain through test_improvement_view_sources, freezes
the baseline and candidate views, then changes something real on disk (ACL,
parent folder, junction, protected source, semantic verdict, dependency file)
and checks that loading a view is refused instead of serving stale bytes.
"""

from _paths import ROOT, SERVER  # noqa: F401

import json
import os
import stat
import subprocess
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import improvement_assets as IA
import improvement_store as IM
from improvement_trial_file_sources import _acl_hash
from resonance_store import Principal
from test_improvement_experiment_execution import _REAL_RUN, _REAL_POPEN
import test_improvement_view_sources as sources

VIEW_REFUSED = (IM.ConflictError, PermissionError, IA.SourceError)
OWNER_DACL_GROUP_SECURITY = 7
MAX_DESCRIPTOR_BYTES = 1048576
SE_DACL_PROTECTED = 0x1000
PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
UNPROTECTED_DACL_SECURITY_INFORMATION = 0x20000000
DACL_SECURITY_INFORMATION = 4
OWNER_REPORT_FRONTMATTER = b'---\nname: Owner report\n'


def dacl_restorer(path, expected_acl_hash):
    """Snapshot the DACL of a temp file we own and return a function that puts it back.

    This avoids needing the restore privilege, and the restore checks that the
    ACL hash really came back to what it was.
    """
    import ctypes
    from ctypes import wintypes

    advapi = ctypes.WinDLL('advapi32', use_last_error=True)
    get_security = advapi.GetFileSecurityW
    get_security.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    get_security.restype = wintypes.BOOL
    needed = wintypes.DWORD()
    get_security(str(path), OWNER_DACL_GROUP_SECURITY, None, 0, ctypes.byref(needed))
    if not 1 <= needed.value <= MAX_DESCRIPTOR_BYTES:
        raise OSError('Cannot snapshot owned temporary DACL')
    descriptor = ctypes.create_string_buffer(needed.value)
    if not get_security(
        str(path), OWNER_DACL_GROUP_SECURITY, descriptor, needed.value, ctypes.byref(needed)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    control, revision = wintypes.WORD(), wintypes.DWORD()
    get_control = advapi.GetSecurityDescriptorControl
    get_control.argtypes = [
        wintypes.LPVOID,
        ctypes.POINTER(wintypes.WORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    get_control.restype = wintypes.BOOL
    if not get_control(descriptor, ctypes.byref(control), ctypes.byref(revision)):
        raise ctypes.WinError(ctypes.get_last_error())
    # Keep the inheritance protection bit exactly as it was.
    if control.value & SE_DACL_PROTECTED:
        protection = PROTECTED_DACL_SECURITY_INFORMATION
    else:
        protection = UNPROTECTED_DACL_SECURITY_INFORMATION
    set_flags = DACL_SECURITY_INFORMATION | protection
    set_security = advapi.SetFileSecurityW
    set_security.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPVOID]
    set_security.restype = wintypes.BOOL

    def restore():
        if not set_security(str(path), set_flags, descriptor):
            raise ctypes.WinError(ctypes.get_last_error())
        if _acl_hash(path) != expected_acl_hash:
            raise AssertionError('Owned temporary DACL did not restore exactly')

    return restore


class FileAuthorityTests(sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    def frozen_views(self):
        views = self.views_service()
        self.freeze(views)
        return views

    def load_candidate(self, views, principal=None):
        return views.load_current(principal or self.owner, self.comparison['id'], 'candidate')

    async def test_native_file_permissions_change_invalidates_frozen_view(self):
        views = self.frozen_views()
        skill = self.f.f.f.skill
        content_before = skill.read_bytes()
        if os.name == 'nt':
            acl_before = _acl_hash(skill)
            self.addCleanup(dacl_restorer(skill, acl_before))
            # Grant read to the built-in Users group: a real DACL edit, same bytes.
            subprocess.run(
                ['icacls', str(skill), '/grant', '*S-1-5-32-545:(R)'],
                check=True,
                capture_output=True,
            )
            self.assertNotEqual(_acl_hash(skill), acl_before, 'Actual Windows DACL did not change')
        else:
            mode = stat.S_IMODE(skill.stat().st_mode)
            self.addCleanup(skill.chmod, mode)
            skill.chmod(mode & ~stat.S_IWUSR)
        self.assertEqual(skill.read_bytes(), content_before)
        with self.assertRaises(VIEW_REFUSED):
            self.load_candidate(views)

    async def test_parent_directory_replacement_is_detected_even_with_same_file_inode_and_bytes(
        self,
    ):
        views = self.frozen_views()
        skill, brain_root = self.f.f.f.skill, self.f.f.f.root.resolve()
        moved_folder = brain_root / 'moved-original-skill'
        self.assertTrue(skill.parent.resolve().is_relative_to(brain_root))
        self.assertTrue(moved_folder.absolute().is_relative_to(brain_root))
        inode_before = skill.stat().st_ino
        # Swap in a new parent folder but move the very same file back into it.
        skill.parent.rename(moved_folder)
        skill.parent.mkdir()
        (moved_folder / skill.name).rename(skill)
        self.assertEqual(skill.stat().st_ino, inode_before)
        with self.assertRaises((IM.ConflictError, PermissionError)):
            self.load_candidate(views)

    async def test_actual_directory_symlink_or_windows_junction_cannot_resolve_a_view(self):
        views = self.frozen_views()
        folder, brain_root = self.f.f.f.skill.parent, self.f.f.f.root.resolve()
        real_folder = brain_root / 'linked-original-skill'
        self.assertTrue(folder.resolve().is_relative_to(brain_root))
        self.assertTrue(real_folder.absolute().is_relative_to(brain_root))
        folder.rename(real_folder)

        def remove_link_and_restore():
            self.assertTrue(real_folder.resolve().is_relative_to(brain_root))
            if folder.is_symlink():
                folder.unlink()
            elif os.name == 'nt' and folder.is_junction():
                os.rmdir(folder)
            self.assertFalse(folder.exists(), 'Unexpected real directory must not be removed')
            real_folder.rename(folder)

        self.addCleanup(remove_link_and_restore)
        if os.name == 'nt':
            with patch.object(subprocess, 'Popen', _REAL_POPEN):
                _REAL_RUN(
                    ['cmd.exe', '/c', 'mklink', '/J', str(folder), str(real_folder)],
                    check=True,
                    capture_output=True,
                )
            self.assertTrue(folder.is_junction())
        else:
            folder.symlink_to(real_folder, target_is_directory=True)
            self.assertTrue(folder.is_symlink())
        with self.assertRaises(VIEW_REFUSED):
            self.load_candidate(views)

    async def test_case_distinct_or_case_alias_brain_cannot_read_another_brains_views(self):
        views = self.frozen_views()
        brain = Path(self.owner.brain_id)
        differently_cased = brain.with_name('Brain')
        if os.name != 'nt':
            # Case-sensitive file systems get a genuinely separate brain.
            differently_cased.mkdir()
            copied_skill = differently_cased / 'skills' / 'report' / 'SKILL.md'
            copied_skill.parent.mkdir(parents=True)
            copied_skill.write_bytes(self.f.f.f.skill.read_bytes())
            self.assertNotEqual(differently_cased.stat().st_ino, brain.stat().st_ino)
        stranger = Principal('owner', 'owner', str(differently_cased))
        with patch.object(
            self.assets.blobs, 'read', side_effect=AssertionError('Foreign brain cannot decrypt')
        ):
            self.assertIsNone(views.read_existing(stranger, self.comparison['id']))
            with self.assertRaises(PermissionError):
                self.load_candidate(views, stranger)

    def block_during_binding_write(self, change):
        """Run change() right after the technical views binding blob is written."""
        views, counts_before, generation = self.views_service(), self.counts(), self.generation()
        real_write, changed = self.assets.blobs.write, False

        def write_then_change(brain, raw):
            nonlocal changed
            blob_hash = real_write(brain, raw)
            document = json.loads(raw)
            if (
                document.get('evidence_class') == 'technical'
                and 'views' in document
                and not changed
            ):
                changed = True
                change()
            return blob_hash

        with (
            patch.object(self.assets.blobs, 'write', side_effect=write_then_change),
            self.assertRaises(VIEW_REFUSED),
        ):
            self.freeze(views, generation=generation)
        self.assertTrue(changed)
        self.assertEqual(self.counts(), counts_before)
        self.assertEqual(self.generation(), generation)

    async def test_revocation_during_binding_write_leaves_no_pair_or_new_call(self):
        self.block_during_binding_write(
            lambda: self.host.revoke(
                self.owner,
                'association-experiment',
                expected_generation=1,
                event_key='views-revoke-during-binding-write',
            )
        )

    async def test_disabling_canonical_source_during_binding_write_leaves_no_pair(self):
        disabled = Path(self.owner.brain_id) / 'skills' / '.disabled' / 'report'
        self.block_during_binding_write(lambda: disabled.mkdir(parents=True))

    async def test_protected_owner_source_change_during_manifest_read_is_rejected(self):
        views = self.frozen_views()
        existing = views.read_existing(self.owner, self.comparison['id'])
        manifest_hash = existing['views']['baseline']['manifest_hash']
        real_read, changed = self.assets.blobs.read, False

        def read_then_edit_protected(brain, reference):
            nonlocal changed
            content = real_read(brain, reference)
            if reference == manifest_hash and not changed:
                changed = True
                self.f.f.f.protected.write_bytes(
                    b'Changed actual owner instructions during view read.\n'
                )
            return content

        with (
            patch.object(self.assets.blobs, 'read', side_effect=read_then_edit_protected),
            self.assertRaises((IM.ConflictError, PermissionError)),
        ):
            self.load_candidate(views)
        self.assertTrue(changed)

    async def test_actual_existing_legacy_trial_link_prevents_retrospective_view_binding(self):
        from improvement_claude import ClaudeTrialAdapter
        from improvement_experiment_admission import ExperimentAdmission
        from improvement_experiment_protocol import matrix_cell

        matrix = json.loads(
            self.assets.blobs.read(self.owner.brain_id, self.comparison['matrix_blob_hash'])
        )
        baseline_cell = next(
            index
            for index in range(self.comparison['cell_count'])
            if matrix_cell(matrix, index)['variant'] == 'baseline'
        )
        with patch.object(
            ClaudeTrialAdapter,
            'verify',
            return_value={'supported': True, 'capability_hash': 'c' * 64},
        ):
            admitted = ExperimentAdmission(self.f.plans).admit(
                self.owner,
                self.comparison['experiment_id'],
                self.comparison['id'],
                baseline_cell,
                expected_generation=self.generation(),
                event_key='views-actual-legacy-baseline-slot',
            )
        with closing(self.assets.store._conn()) as conn:
            self.assertIsNotNone(
                conn.execute(
                    'SELECT 1 FROM improvement_experiment_trial_links WHERE trial_id=?',
                    (admitted.trial_id,),
                ).fetchone()
            )
        views, counts_before = self.views_service(), self.counts()
        with (
            patch.object(
                self.assets.blobs,
                'read',
                side_effect=AssertionError('Legacy cell must deny before decryption'),
            ),
            self.assertRaisesRegex(IM.ConflictError, 'runtime_already_started'),
        ):
            self.freeze(views)
        self.assertEqual(self.counts(), counts_before)


class SemanticVerdictHarness(sources.SourceFixture):
    """Source fixture whose semantic assessment returns a chosen verdict."""

    semantic_verdict = 'owner_required'

    async def service(self):
        return await sources.SourceFixture.service(self, verdict=self.semantic_verdict)

    def owner_pass(self, reason, event_key):
        evidence = self.semantic_subject.current_evidence(self.owner, self.proposal['id'])
        self.semantic_subject.arbitrate(
            self.owner,
            self.proposal['id'],
            evidence['receipt_id'],
            verdict='pass',
            reason=reason,
            expected_binding_hash=evidence['binding_hash'],
            expected_generation=self.generation(),
            event_key=event_key,
        )


class OwnerRequiredSemanticTests(SemanticVerdictHarness, unittest.IsolatedAsyncioTestCase):
    async def test_unresolved_meaning_denies_until_actual_exact_synthetic_owner_event(self):
        views, counts_before = self.views_service(), self.counts()
        with self.assertRaisesRegex(PermissionError, 'owner_required'):
            self.freeze(views)
        self.assertEqual(self.counts(), counts_before)
        owner_event = 'views-synthetic-exact-owner-meaning'
        self.owner_pass(
            'Synthetic disposable owner meaning fixture; no business or live acceptance.',
            owner_event,
        )
        self.freeze(views)
        candidate = views.load_current(self.owner, self.comparison['id'], 'candidate')
        self.assertEqual(candidate.manifest['semantic']['owner_event_key'], owner_event)
        # The owner decision is recorded beside, not over, the model's own verdict.
        evidence = self.semantic_subject.current_evidence(self.owner, self.proposal['id'])
        self.assertEqual(
            (evidence['assessment']['verdict'], evidence['verdict']), ('owner_required', 'unknown')
        )
        self.assertEqual(self.counts()[-1], counts_before[-1])


class NegativeSemanticTests(SemanticVerdictHarness, unittest.IsolatedAsyncioTestCase):
    semantic_verdict = 'fail'

    async def test_actual_negative_model_assessment_cannot_be_erased_by_owner_pass(self):
        views, counts_before = self.views_service(), self.counts()
        self.owner_pass(
            'Synthetic disagreement cannot erase a negative model assessment.',
            'views-owner-cannot-erase-model-negative',
        )
        with self.assertRaisesRegex(PermissionError, 'semantic_rejected'):
            self.freeze(views)
        self.assertEqual(self.counts(), counts_before)


class SkillBytesHarness(sources.SourceFixture):
    """Rewrites the fixture SKILL.md bytes as setUp writes it."""

    def rewrite_skill(self, content):
        raise NotImplementedError

    def setUp(self):
        real_write_bytes = Path.write_bytes

        def write_bytes(path, content):
            if path.name == 'SKILL.md' and content.startswith(OWNER_REPORT_FRONTMATTER):
                content = self.rewrite_skill(content)
            return real_write_bytes(path, content)

        with patch.object(Path, 'write_bytes', write_bytes):
            sources.SourceFixture.setUp(self)

    def assert_prefix_survives(self, expected_start):
        views = self.views_service()
        self.freeze(views)
        baseline = views.load_current(self.owner, self.comparison['id'], 'baseline')
        candidate = views.load_current(self.owner, self.comparison['id'], 'candidate')
        self.assertTrue(baseline.content.startswith(expected_start))
        body_start = baseline.content.index(b'Retain owner rules.')
        self.assertEqual(baseline.content[:body_start], candidate.content[:body_start])
        self.assertEqual(baseline.content, self.f.f.f.skill.read_bytes())


class CrlfFrontmatterBytesTests(SkillBytesHarness, unittest.IsolatedAsyncioTestCase):
    def rewrite_skill(self, content):
        return content.replace(b'\n', b'\r\n')

    async def test_actual_crlf_and_protected_frontmatter_bytes_survive_the_view_pipeline(self):
        self.assert_prefix_survives(b'---\r\n')


class PlainBomBytesTests(SkillBytesHarness, unittest.IsolatedAsyncioTestCase):
    def rewrite_skill(self, content):
        return b'\xef\xbb\xbfOwner report description.\r\nRetain owner rules.\r\n'

    async def test_supported_plain_bom_crlf_keeps_exact_implicit_description_prefix(self):
        self.assert_prefix_survives(b'\xef\xbb\xbfOwner report description.\r\n')


class DependencyHarness(sources.SourceFixture):
    """The report skill declares a helper file; the context grants it or not."""

    dependency_ref = 'references/checks.md'
    dependency_granted = True

    def setUp(self):
        import test_improvement_host_snapshots as host
        from improvement_trial_context import ContextSource, capture_context

        real_capture = host.capture_source

        def capture_with_dependency(root, kind, slug, **kwargs):
            if kind == 'skill' and slug == 'report':
                skill = Path(root) / 'skills/report/SKILL.md'
                mention = ('Use ' + self.dependency_ref + '\n').encode()
                content = skill.read_bytes()
                if mention not in content:
                    helper = skill.parent / self.dependency_ref
                    helper.parent.mkdir(parents=True)
                    helper.write_bytes(b'Declared helper data; never execute this fixture.\n')
                    skill.write_bytes(content + mention)
            return real_capture(root, kind, slug, **kwargs)

        def context_capture(fixture, principal, surface, targets):
            brain = Path(principal.brain_id)
            granted = [ContextSource('owner', brain, 'owner.md')]
            if self.dependency_granted:
                granted.append(
                    ContextSource('declared-checks', brain, 'skills/report/' + self.dependency_ref)
                )
            return capture_context(granted, surface=surface, complete_plan=True)

        self.enterContext(patch.object(host, 'capture_source', side_effect=capture_with_dependency))
        self.enterContext(patch.object(host.HostSnapshotTests, 'context_capture', context_capture))
        sources.SourceFixture.setUp(self)

    def body_patch(self, replacement=None):
        if replacement is None:
            replacement = (
                'Retain owner rules.\nCheck the subtotal.\nUse ' + self.dependency_ref + '\n'
            )
        return sources.SourceFixture.body_patch(self, replacement)

    def assert_freeze_refused_for_dependencies(self):
        views, counts_before = self.views_service(), self.counts()
        with self.assertRaisesRegex(PermissionError, 'dependencies_unresolved'):
            self.freeze(views)
        self.assertEqual(self.counts(), counts_before)


class GrantedDependencyTests(DependencyHarness, unittest.IsolatedAsyncioTestCase):
    async def test_actual_granted_markdown_dependency_is_pinned_and_change_denies_resolution(self):
        views = self.views_service()
        self.freeze(views)
        candidate = views.load_current(self.owner, self.comparison['id'], 'candidate')
        evidence = self.semantic_subject.current_evidence(self.owner, self.proposal['id'])
        self.assertEqual(evidence['dependencies']['verdict'], 'pass')
        self.assertEqual(
            candidate.manifest['semantic']['dependency_hash'], IM._hash(evidence['dependencies'])
        )
        self.assertEqual(len(candidate.manifest['assets']), 1)
        (self.f.f.f.skill.parent / self.dependency_ref).write_bytes(
            b'Unreviewed dependency data change.\n'
        )
        with self.assertRaises((IM.ConflictError, PermissionError)):
            views.load_current(self.owner, self.comparison['id'], 'candidate')


class UngrantedDependencyTests(DependencyHarness, unittest.IsolatedAsyncioTestCase):
    dependency_granted = False

    async def test_existing_ungranted_dependency_is_not_followed_or_accepted(self):
        helper, real_read_bytes = self.f.f.f.skill.parent / self.dependency_ref, Path.read_bytes

        def read_bytes_except_helper(path):
            if path == helper:
                raise AssertionError('View resolver cannot follow an ungranted dependency')
            return real_read_bytes(path)

        with patch.object(Path, 'read_bytes', read_bytes_except_helper):
            self.assert_freeze_refused_for_dependencies()


class ExecutableDependencyTests(DependencyHarness, unittest.IsolatedAsyncioTestCase):
    dependency_ref = 'helpers/checks.py'

    async def test_declared_executable_reference_still_blocks_a_body_only_probe(self):
        self.assert_freeze_refused_for_dependencies()


if __name__ == '__main__':
    unittest.main()
