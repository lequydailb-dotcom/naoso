"""Throwaway integration of real file and owner authority over immutable skill views."""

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

# OWNER | GROUP | DACL security information.
SECURITY_INFO_ALL = 7
SE_DACL_PROTECTED = 0x1000
PROTECTED_DACL = 0x80000000
UNPROTECTED_DACL = 0x20000000
DACL_INFO = 4
MAX_DESCRIPTOR_BYTES = 1048576

SOURCE_DRIFT_ERRORS = (IM.ConflictError, PermissionError, IA.SourceError)
OWNER_REPORT_HEADER = b'---\nname: Owner report\n'
CRLF_BOM_BODY = b'\xef\xbb\xbfOwner report description.\r\nRetain owner rules.\r\n'


def _declare(function, argtypes, restype):
    function.argtypes = argtypes
    function.restype = restype
    return function


def restore_native_dacl(path, original_hash):
    """Capture this owned temp file's DACL now; return a callable that puts it back.

    Only the DACL is touched, so no restore privilege is needed.
    """
    import ctypes
    from ctypes import wintypes

    advapi = ctypes.WinDLL('advapi32', use_last_error=True)
    dword_pointer = ctypes.POINTER(wintypes.DWORD)
    get_security = _declare(
        advapi.GetFileSecurityW,
        [wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, dword_pointer],
        wintypes.BOOL,
    )
    read_control = _declare(
        advapi.GetSecurityDescriptorControl,
        [wintypes.LPVOID, ctypes.POINTER(wintypes.WORD), dword_pointer],
        wintypes.BOOL,
    )
    set_security = _declare(
        advapi.SetFileSecurityW,
        [wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPVOID],
        wintypes.BOOL,
    )

    def fail_with_last_error():
        raise ctypes.WinError(ctypes.get_last_error())

    # First call only asks how big the descriptor is.
    needed = wintypes.DWORD()
    get_security(str(path), SECURITY_INFO_ALL, None, 0, ctypes.byref(needed))
    if not 1 <= needed.value <= MAX_DESCRIPTOR_BYTES:
        raise OSError('Cannot snapshot owned temporary DACL')
    descriptor = ctypes.create_string_buffer(needed.value)
    if not get_security(
        str(path), SECURITY_INFO_ALL, descriptor, needed.value, ctypes.byref(needed)
    ):
        fail_with_last_error()

    control = wintypes.WORD()
    revision = wintypes.DWORD()
    if not read_control(descriptor, ctypes.byref(control), ctypes.byref(revision)):
        fail_with_last_error()
    protection = PROTECTED_DACL if control.value & SE_DACL_PROTECTED else UNPROTECTED_DACL
    restore_flags = DACL_INFO | protection

    def restore():
        if not set_security(str(path), restore_flags, descriptor):
            fail_with_last_error()
        if _acl_hash(path) != original_hash:
            raise AssertionError('Owned temporary DACL did not restore exactly')

    return restore


def forbid_blob_reads(fixture, reason):
    return patch.object(fixture.assets.blobs, 'read', side_effect=AssertionError(reason))


def patch_initial_skill_bytes(rewrite):
    """While the fixture is built, pass the owner SKILL.md through ``rewrite``."""
    real_write = Path.write_bytes

    def write_bytes(path, raw):
        if path.name == 'SKILL.md' and raw.startswith(OWNER_REPORT_HEADER):
            raw = rewrite(raw)
        return real_write(path, raw)

    return patch.object(Path, 'write_bytes', write_bytes)


class FileAuthorityTests(sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    def frozen_views(self):
        views = self.views_service()
        self.freeze(views)
        return views

    def load_candidate(self, views, principal=None):
        return views.load_current(principal or self.owner, self.comparison['id'], 'candidate')

    async def test_permission_only_change_on_the_skill_file_breaks_the_frozen_view(self):
        views = self.frozen_views()
        skill = self.f.f.f.skill
        bytes_before = skill.read_bytes()
        if os.name == 'nt':
            acl_before = _acl_hash(skill)
            self.addCleanup(restore_native_dacl(skill, acl_before))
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
        # Only the permissions moved; the bytes are identical.
        self.assertEqual(skill.read_bytes(), bytes_before)
        with self.assertRaises(SOURCE_DRIFT_ERRORS):
            self.load_candidate(views)

    async def test_swapped_parent_directory_is_caught_even_when_file_inode_and_bytes_match(
        self,
    ):
        views = self.frozen_views()
        skill = self.f.f.f.skill
        root = self.f.f.f.root.resolve()
        parked = root / 'moved-original-skill'
        self.assertTrue(skill.parent.resolve().is_relative_to(root))
        self.assertTrue(parked.absolute().is_relative_to(root))
        inode_before = skill.stat().st_ino
        # Swap in a brand new parent directory but move the very same file back into it.
        skill.parent.rename(parked)
        skill.parent.mkdir()
        (parked / skill.name).rename(skill)
        self.assertEqual(skill.stat().st_ino, inode_before)
        with self.assertRaises((IM.ConflictError, PermissionError)):
            self.load_candidate(views)

    async def test_skill_directory_behind_a_symlink_or_junction_never_resolves(self):
        views = self.frozen_views()
        skill_dir = self.f.f.f.skill.parent
        root = self.f.f.f.root.resolve()
        parked = root / 'linked-original-skill'
        self.assertTrue(skill_dir.resolve().is_relative_to(root))
        self.assertTrue(parked.absolute().is_relative_to(root))
        skill_dir.rename(parked)

        def put_directory_back():
            self.assertTrue(parked.resolve().is_relative_to(root))
            if skill_dir.is_symlink():
                skill_dir.unlink()
            elif os.name == 'nt' and skill_dir.is_junction():
                os.rmdir(skill_dir)
            self.assertFalse(skill_dir.exists(), 'Unexpected real directory must not be removed')
            parked.rename(skill_dir)

        self.addCleanup(put_directory_back)
        if os.name == 'nt':
            junction = ['cmd.exe', '/c', 'mklink', '/J', str(skill_dir), str(parked)]
            with patch.object(subprocess, 'Popen', _REAL_POPEN):
                _REAL_RUN(junction, check=True, capture_output=True)
            self.assertTrue(skill_dir.is_junction())
        else:
            skill_dir.symlink_to(parked, target_is_directory=True)
            self.assertTrue(skill_dir.is_symlink())
        with self.assertRaises(SOURCE_DRIFT_ERRORS):
            self.load_candidate(views)

    async def test_brain_differing_only_by_letter_case_sees_none_of_the_views(self):
        views = self.frozen_views()
        own_brain = Path(self.owner.brain_id)
        lookalike = own_brain.with_name('Brain')
        if os.name != 'nt':
            # Case-sensitive file systems get a real second brain with the same skill bytes.
            lookalike.mkdir()
            copied_skill = lookalike / 'skills' / 'report' / 'SKILL.md'
            copied_skill.parent.mkdir(parents=True)
            copied_skill.write_bytes(self.f.f.f.skill.read_bytes())
            self.assertNotEqual(lookalike.stat().st_ino, own_brain.stat().st_ino)
        intruder = Principal('owner', 'owner', str(lookalike))
        with forbid_blob_reads(self, 'Foreign brain cannot decrypt'):
            self.assertIsNone(views.read_existing(intruder, self.comparison['id']))
            with self.assertRaises(PermissionError):
                self.load_candidate(views, intruder)

    def deny_during_binding_write(self, interfere):
        """Run ``interfere`` right after the binding blob is written; the freeze must fail."""
        views = self.views_service()
        snapshot = self.counts()
        generation = self.generation()
        real_write = self.assets.blobs.write
        interfered = False

        def write_then_interfere(brain, raw):
            nonlocal interfered
            digest = real_write(brain, raw)
            written = json.loads(raw)
            is_binding = written.get('evidence_class') == 'technical' and 'views' in written
            if is_binding and not interfered:
                interfered = True
                interfere()
            return digest

        with (
            patch.object(self.assets.blobs, 'write', side_effect=write_then_interfere),
            self.assertRaises(SOURCE_DRIFT_ERRORS),
        ):
            self.freeze(views, generation=generation)
        self.assertTrue(interfered)
        self.assertEqual(self.counts(), snapshot)
        self.assertEqual(self.generation(), generation)

    async def test_revoking_while_the_binding_is_written_leaves_no_pair_and_no_call(self):
        def revoke():
            self.host.revoke(
                self.owner,
                'association-experiment',
                expected_generation=1,
                event_key='views-revoke-during-binding-write',
            )

        self.deny_during_binding_write(revoke)

    async def test_disabling_the_skill_while_the_binding_is_written_leaves_no_pair(self):
        disabled_marker = Path(self.owner.brain_id) / 'skills' / '.disabled' / 'report'
        self.deny_during_binding_write(lambda: disabled_marker.mkdir(parents=True))

    async def test_editing_protected_owner_text_mid_manifest_read_is_refused(self):
        views = self.frozen_views()
        stored = views.read_existing(self.owner, self.comparison['id'])
        baseline_manifest = stored['views']['baseline']['manifest_hash']
        real_read = self.assets.blobs.read
        edited = False

        def read_then_edit_protected(brain, reference):
            nonlocal edited
            raw = real_read(brain, reference)
            if reference == baseline_manifest and not edited:
                edited = True
                self.f.f.f.protected.write_bytes(
                    b'Changed actual owner instructions during view read.\n'
                )
            return raw

        with (
            patch.object(self.assets.blobs, 'read', side_effect=read_then_edit_protected),
            self.assertRaises((IM.ConflictError, PermissionError)),
        ):
            self.load_candidate(views)
        self.assertTrue(edited)

    async def test_an_existing_legacy_trial_link_blocks_binding_views_afterwards(self):
        from improvement_claude import ClaudeTrialAdapter
        from improvement_experiment_admission import ExperimentAdmission
        from improvement_experiment_protocol import matrix_cell

        matrix = json.loads(
            self.assets.blobs.read(self.owner.brain_id, self.comparison['matrix_blob_hash'])
        )
        baseline_positions = (
            index
            for index in range(self.comparison['cell_count'])
            if matrix_cell(matrix, index)['variant'] == 'baseline'
        )
        position = next(baseline_positions)
        supported = {'supported': True, 'capability_hash': 'c' * 64}
        with patch.object(ClaudeTrialAdapter, 'verify', return_value=supported):
            admitted = ExperimentAdmission(self.f.plans).admit(
                self.owner,
                self.comparison['experiment_id'],
                self.comparison['id'],
                position,
                expected_generation=self.generation(),
                event_key='views-actual-legacy-baseline-slot',
            )
        with closing(self.assets.store._conn()) as connection:
            link = connection.execute(
                'SELECT 1 FROM improvement_experiment_trial_links WHERE trial_id=?',
                (admitted.trial_id,),
            ).fetchone()
            self.assertIsNotNone(link)
        views = self.views_service()
        snapshot = self.counts()
        with (
            forbid_blob_reads(self, 'Legacy cell must deny before decryption'),
            self.assertRaisesRegex(IM.ConflictError, 'runtime_already_started'),
        ):
            self.freeze(views)
        self.assertEqual(self.counts(), snapshot)


class MeaningFixture(sources.SourceFixture):
    """Build the semantic assessment with a chosen model verdict."""

    assessment_verdict = 'owner_required'

    async def service(self):
        return await sources.SourceFixture.service(self, verdict=self.assessment_verdict)

    def owner_passes(self, reason, event_key):
        semantic_evidence = self.semantic_subject.current_evidence(self.owner, self.proposal['id'])
        self.semantic_subject.arbitrate(
            self.owner,
            self.proposal['id'],
            semantic_evidence['receipt_id'],
            verdict='pass',
            reason=reason,
            expected_binding_hash=semantic_evidence['binding_hash'],
            expected_generation=self.generation(),
            event_key=event_key,
        )


class OwnerMeaningTests(MeaningFixture, unittest.IsolatedAsyncioTestCase):
    async def test_open_meaning_question_blocks_freeze_until_the_owner_decides(self):
        views = self.views_service()
        snapshot = self.counts()
        with self.assertRaisesRegex(PermissionError, 'owner_required'):
            self.freeze(views)
        self.assertEqual(self.counts(), snapshot)
        owner_event_key = 'views-synthetic-exact-owner-meaning'
        self.owner_passes(
            'Synthetic disposable owner meaning fixture; no business or live acceptance.',
            owner_event_key,
        )
        self.freeze(views)
        resolved_view = views.load_current(self.owner, self.comparison['id'], 'candidate')
        self.assertEqual(resolved_view.manifest['semantic']['owner_event_key'], owner_event_key)
        # The owner's decision unlocks the view but does not rewrite the model assessment.
        live = self.semantic_subject.current_evidence(self.owner, self.proposal['id'])
        self.assertEqual(
            (live['assessment']['verdict'], live['verdict']), ('owner_required', 'unknown')
        )
        self.assertEqual(self.counts()[-1], snapshot[-1])


class NegativeMeaningTests(MeaningFixture, unittest.IsolatedAsyncioTestCase):
    assessment_verdict = 'fail'

    async def test_owner_pass_cannot_override_a_failing_model_assessment(self):
        views = self.views_service()
        snapshot = self.counts()
        self.owner_passes(
            'Synthetic disagreement cannot erase a negative model assessment.',
            'views-owner-cannot-erase-model-negative',
        )
        with self.assertRaisesRegex(PermissionError, 'semantic_rejected'):
            self.freeze(views)
        self.assertEqual(self.counts(), snapshot)


class ByteFidelityFixture(sources.SourceFixture):
    """Both variants must carry the owner's exact leading bytes through the pipeline."""

    def rewrite_skill(self, raw):
        return raw

    def setUp(self):
        with patch_initial_skill_bytes(self.rewrite_skill):
            sources.SourceFixture.setUp(self)

    def load_both(self):
        views = self.views_service()
        self.freeze(views)
        baseline_view = views.load_current(self.owner, self.comparison['id'], 'baseline')
        candidate_view = views.load_current(self.owner, self.comparison['id'], 'candidate')
        return baseline_view, candidate_view


class ExactBytesTests(ByteFidelityFixture, unittest.IsolatedAsyncioTestCase):
    def rewrite_skill(self, raw):
        return raw.replace(b'\n', b'\r\n')

    async def test_crlf_frontmatter_bytes_reach_the_view_unchanged(self):
        baseline_view, candidate_view = self.load_both()
        self.assertTrue(baseline_view.content.startswith(b'---\r\n'))
        body_start = baseline_view.content.index(b'Retain owner rules.')
        self.assertEqual(baseline_view.content[:body_start], candidate_view.content[:body_start])
        self.assertEqual(baseline_view.content, self.f.f.f.skill.read_bytes())


class PlainBomBytesTests(ByteFidelityFixture, unittest.IsolatedAsyncioTestCase):
    def rewrite_skill(self, raw):
        return CRLF_BOM_BODY

    async def test_bom_plain_skill_keeps_its_implicit_description_prefix(self):
        baseline_view, candidate_view = self.load_both()
        self.assertTrue(
            baseline_view.content.startswith(b'\xef\xbb\xbfOwner report description.\r\n')
        )
        body_start = baseline_view.content.index(b'Retain owner rules.')
        self.assertEqual(baseline_view.content[:body_start], candidate_view.content[:body_start])
        self.assertEqual(baseline_view.content, self.f.f.f.skill.read_bytes())


class DependencyFixture(sources.SourceFixture):
    """The report skill names a helper file; the context may or may not grant it."""

    helper_ref = 'references/checks.md'
    helper_granted = True

    def setUp(self):
        import test_improvement_host_snapshots as host
        from improvement_trial_context import ContextSource, capture_context

        real_capture = host.capture_source

        def capture_with_helper(root, kind, slug, **kwargs):
            if kind == 'skill' and slug == 'report':
                skill = Path(root) / 'skills/report/SKILL.md'
                mention = ('Use ' + self.helper_ref + '\n').encode()
                current = skill.read_bytes()
                if mention not in current:
                    helper = skill.parent / self.helper_ref
                    helper.parent.mkdir(parents=True)
                    helper.write_bytes(b'Declared helper data; never execute this fixture.\n')
                    skill.write_bytes(current + mention)
            return real_capture(root, kind, slug, **kwargs)

        def granted_context(fixture, principal, surface, targets):
            brain = Path(principal.brain_id)
            granted = [ContextSource('owner', brain, 'owner.md')]
            if self.helper_granted:
                granted.append(
                    ContextSource('declared-checks', brain, 'skills/report/' + self.helper_ref)
                )
            return capture_context(granted, surface=surface, complete_plan=True)

        self.enterContext(patch.object(host, 'capture_source', side_effect=capture_with_helper))
        self.enterContext(patch.object(host.HostSnapshotTests, 'context_capture', granted_context))
        sources.SourceFixture.setUp(self)

    def body_patch(self, replacement=None):
        if replacement is None:
            replacement = f'Retain owner rules.\nCheck the subtotal.\nUse {self.helper_ref}\n'
        return sources.SourceFixture.body_patch(self, replacement)

    def helper_path(self):
        return self.f.f.f.skill.parent / self.helper_ref


class GrantedDependencyTests(DependencyFixture, unittest.IsolatedAsyncioTestCase):
    async def test_granted_markdown_helper_is_pinned_and_editing_it_breaks_resolution(self):
        views = self.views_service()
        self.freeze(views)
        resolved_view = views.load_current(self.owner, self.comparison['id'], 'candidate')
        semantic_evidence = self.semantic_subject.current_evidence(self.owner, self.proposal['id'])
        dependencies = semantic_evidence['dependencies']
        self.assertEqual(dependencies['verdict'], 'pass')
        self.assertEqual(
            resolved_view.manifest['semantic']['dependency_hash'], IM._hash(dependencies)
        )
        self.assertEqual(len(resolved_view.manifest['assets']), 1)
        # Editing the granted helper after the freeze must break resolution.
        self.helper_path().write_bytes(b'Unreviewed dependency data change.\n')
        with self.assertRaises((IM.ConflictError, PermissionError)):
            views.load_current(self.owner, self.comparison['id'], 'candidate')


class UngrantedDependencyTests(DependencyFixture, unittest.IsolatedAsyncioTestCase):
    helper_granted = False

    async def test_helper_outside_the_grant_is_never_read_or_accepted(self):
        views = self.views_service()
        snapshot = self.counts()
        helper = self.helper_path()
        real_read = Path.read_bytes

        def read_bytes_except_helper(path):
            if path == helper:
                raise AssertionError('View resolver cannot follow an ungranted dependency')
            return real_read(path)

        with (
            patch.object(Path, 'read_bytes', read_bytes_except_helper),
            self.assertRaisesRegex(PermissionError, 'dependencies_unresolved'),
        ):
            self.freeze(views)
        self.assertEqual(self.counts(), snapshot)


class ExecutableDependencyTests(DependencyFixture, unittest.IsolatedAsyncioTestCase):
    helper_ref = 'helpers/checks.py'

    async def test_named_python_helper_blocks_even_a_body_only_change(self):
        views = self.views_service()
        snapshot = self.counts()
        with self.assertRaisesRegex(PermissionError, 'dependencies_unresolved'):
            self.freeze(views)
        self.assertEqual(self.counts(), snapshot)


if __name__ == '__main__':
    unittest.main()
