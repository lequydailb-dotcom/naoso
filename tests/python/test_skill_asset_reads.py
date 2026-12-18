"""A skill read through the hub or the lazy source pins one stable file and needs no edit right.

Both readers go through skill_router.read_skill_asset. These tests swap, link, grow and disable
the file while it is being read and expect the reader to refuse rather than hand back bytes it
cannot vouch for.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

# The modules below read these at import time, so they point at a throwaway folder first.
_IMPORT_STATE = tempfile.TemporaryDirectory(prefix='skill-read-import-')
os.environ['NAOTA_STATE_DIR'] = _IMPORT_STATE.name
os.environ['BRAIN_PATH'] = str(Path(_IMPORT_STATE.name) / 'brain')
os.environ['BRAINS_DIR'] = str(Path(_IMPORT_STATE.name) / 'brains')

import skill_router
import skill_usage
import mcp_hub
from capability_registry import CapabilityRegistry
from lazy_skill_runtime import LazySkillSource

SLUG = 'reconcile'
DEFAULT_BODY = b'COUNT_ALL_ROWS'
SKILL_HEADER = b'---\r\nname: reconcile\r\ndescription: Reconcile authorized amount rows.\r\n'
MAX_SKILL_BYTES = 1024 * 1024
JUNCTION_ONLY = 'Windows directory junction fixture'


def make_junction(link, target):
    """Create a real NTFS directory junction; returns the finished cmd process."""
    return subprocess.run(
        ['cmd', '/c', 'mklink', '/J', str(link), str(target)],
        capture_output=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )


class _ReadHook:
    """Wraps a binary file handle and runs a callback right after the bytes are read."""

    def __init__(self, handle, after_read):
        self.handle = handle
        self.after_read = after_read

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return self.handle.__exit__(*exc)

    def fileno(self):
        return self.handle.fileno()

    def read(self, *args):
        data = self.handle.read(*args)
        self.after_read()
        return data


class SkillAssetReadTests(unittest.TestCase):
    def setUp(self):
        workdir = tempfile.TemporaryDirectory(prefix='skill-asset-read-')
        self.addCleanup(workdir.cleanup)
        self.root = Path(workdir.name)
        self.slug = SLUG

    # Fixture helpers

    def write(self, base='skills', body=DEFAULT_BODY, extra=b''):
        """Write SKILL.md (CRLF frontmatter) under `base` and return its path."""
        skill_file = self.root / base / self.slug / 'SKILL.md'
        skill_file.parent.mkdir(parents=True, exist_ok=True)
        skill_file.write_bytes(SKILL_HEADER + extra + b'---\r\n' + body)
        return skill_file

    def read_asset(self, slug=None):
        return skill_router.read_skill_asset(self.root, slug or self.slug)

    def lazy(self):
        registry = CapabilityRegistry(self.root / 'state')
        self.addCleanup(registry.close)
        return LazySkillSource(registry)

    def handler(self):
        _, routes = mcp_hub._builtin_tools('auto', str(self.root))
        return routes['naota_use_skill']['call']

    def use_skill(self, handler):
        return asyncio.run(handler({'name': self.slug}))

    def read_mutation(self, source, mutation):
        """Patch os.fdopen so `mutation` runs after the bytes are read, before the final stat."""
        real_fdopen = os.fdopen

        def hooked_fdopen(descriptor, *args, **kwargs):
            handle = real_fdopen(descriptor, *args, **kwargs)
            mode = args[0] if args else kwargs.get('mode', 'r')
            if mode == 'rb':
                return _ReadHook(handle, mutation)
            return handle

        return patch.object(os, 'fdopen', hooked_fdopen)

    def disable_skill(self):
        self.write('skills/.disabled', b'OWNER_DISABLED')

    # Precedence and receipts

    def test_precedence_and_raw_byte_receipt_preserve_crlf(self):
        # Each later folder outranks the earlier ones, so every write becomes the one read.
        layers = [('.agents', b'LEGACY'), ('.claude/skills', b'MIRROR'), ('skills', b'CANONICAL')]
        for base, body in layers:
            skill_file = self.write(base, body)
            on_disk = skill_file.read_bytes()
            asset = self.read_asset()
            self.assertEqual(asset.content, on_disk)
            self.assertEqual(asset.content_hash, hashlib.sha256(on_disk).hexdigest())
            self.assertEqual(asset.relative_path, skill_file.relative_to(self.root).as_posix())
            self.assertEqual(
                asset.frontmatter_hash, skill_router.read_frontmatter_only(skill_file)[1]
            )
            self.assertNotIn('\r', asset.text)
            # The receipt is a snapshot: later edits on disk do not leak into it.
            skill_file.write_bytes(b'OWNER_EDIT_AFTER_RETURN')
            self.assertEqual(asset.content, on_disk)

    def test_skill_with_its_own_files_names_its_folder(self):
        # A bare SKILL.md is returned as is. Once the folder carries scripts/ or rules/, the hub
        # prefixes the folder path, like Claude Code's loader, so relative script paths resolve.
        skill_file = self.write()
        call = self.handler()
        bare = self.use_skill(call)
        self.assertTrue(bare.startswith('---'), bare[:80])
        scripts = skill_file.parent / 'scripts'
        scripts.mkdir()
        (scripts / 'setup.sh').write_text('echo 1\n')
        with_folder = self.use_skill(call)
        expected_prefix = f'Base directory for this skill: {skill_file.parent.resolve()}\n\n'
        self.assertTrue(with_folder.startswith(expected_prefix), with_folder[:200])
        self.assertTrue(with_folder.endswith('COUNT_ALL_ROWS'))

    def test_ordinary_learning_locked_source_is_readable_without_edit_permission(self):
        self.write(extra=b'learn_lock: true\r\nmanaged_by: system\r\n')
        self.assertIn('COUNT_ALL_ROWS', self.read_asset().text)

    # Changes that land while the file is open

    def test_disabled_during_read_refuses_bytes_and_stale_mirror(self):
        canonical = self.write()
        self.write('.claude/skills', b'STALE_MIRROR')
        with self.read_mutation(canonical, self.disable_skill):
            self.assertIsNone(self.read_asset())

    def test_same_size_rewrite_during_read_is_refused(self):
        canonical = self.write(body=b'ORIGINAL_BODY')
        original_bytes = canonical.read_bytes()
        stat_before = canonical.stat()

        def rewrite_same_length():
            canonical.write_bytes(original_bytes.replace(b'ORIGINAL_BODY', b'MODIFIED_BODY'))
            bumped_mtime = stat_before.st_mtime_ns + 10_000_000
            os.utime(canonical, ns=(stat_before.st_atime_ns, bumped_mtime))

        with self.read_mutation(canonical, rewrite_same_length):
            self.assertIsNone(self.read_asset())

    def test_exact_bound_and_oversized_source_never_promotes_mirror(self):
        canonical = self.write()
        current = canonical.read_bytes()
        canonical.write_bytes(current + b'x' * (MAX_SKILL_BYTES - len(current)))
        self.assertEqual(len(self.read_asset().content), MAX_SKILL_BYTES)
        # One byte over the cap: the canonical file is refused and the mirror must not stand in.
        canonical.write_bytes(canonical.read_bytes() + b'x')
        self.write('.claude/skills', b'STALE_MIRROR')
        self.assertIsNone(self.read_asset())
        self.assertIsNone(self.read_asset('../reconcile'))

    # Links that lead in or out of the brain

    def test_linked_source_stays_inside_brain(self):
        skill_file = self.write()
        inside_copy = self.root / 'shared.md'
        inside_copy.write_bytes(skill_file.read_bytes())
        outside_file = self.root.parent / (self.root.name + '-outside.md')
        self.addCleanup(lambda: outside_file.unlink(missing_ok=True))
        outside_file.write_bytes(b'PRIVATE_OUTSIDE_MARKER')
        skill_file.unlink()
        try:
            skill_file.symlink_to(inside_copy)
        except OSError as error:
            self.skipTest('OS cannot create this symlink fixture: ' + str(error))
        self.assertIn('COUNT_ALL_ROWS', self.read_asset().text)
        skill_file.unlink()
        skill_file.symlink_to(outside_file)
        self.assertIsNone(self.read_asset())

    def test_warm_lazy_refuses_frontmatter_changed_after_scoring(self):
        skill_file = self.write()
        source = self.lazy()
        self.assertEqual(source.resolve(self.root, self.slug).action, 'load')
        # skill_finder ranks the skill; the description changes before the body is read.
        import lazy_skill_runtime

        real_suggest = lazy_skill_runtime.skill_finder.suggest

        def suggest_then_edit(*args, **kwargs):
            ranked = real_suggest(*args, **kwargs)
            edited = skill_file.read_bytes().replace(
                b'Reconcile authorized amount rows.', b'Create a document from a brief.'
            )
            skill_file.write_bytes(edited)
            return ranked

        with patch.object(lazy_skill_runtime.skill_finder, 'suggest', suggest_then_edit):
            result = source.resolve(self.root, self.slug)
        self.assertEqual(result.action, 'fallback')
        self.assertEqual(result.reason, 'source_manifest_changed')
        self.assertIsNone(result.context_item)

    def link_skill_folder_to(self, target):
        """Turn skills/<slug> into a junction pointing at `target`."""
        (self.root / 'skills').mkdir()
        link = self.root / 'skills' / self.slug
        made = make_junction(link, target)
        self.assertEqual(made.returncode, 0, made.stderr)
        self.addCleanup(link.rmdir)

    @unittest.skipUnless(os.name == 'nt', JUNCTION_ONLY)
    def test_windows_directory_junction_cannot_read_outside_brain(self):
        outside = tempfile.TemporaryDirectory(prefix='skill-outside-junction-')
        self.addCleanup(outside.cleanup)
        outside_dir = Path(outside.name)
        (outside_dir / 'SKILL.md').write_bytes(b'PRIVATE_OUTSIDE_MARKER')
        self.link_skill_folder_to(outside_dir)
        self.assertIsNone(self.read_asset())

    @unittest.skipUnless(os.name == 'nt', JUNCTION_ONLY)
    def test_windows_inside_directory_junction_remains_readable(self):
        shared_dir = self.root / 'shared'
        shared_dir.mkdir()
        (shared_dir / 'SKILL.md').write_bytes(b'AUTHORIZED_INSIDE_LINK')
        self.link_skill_folder_to(shared_dir)
        asset = self.read_asset()
        self.assertEqual(asset.content, b'AUTHORIZED_INSIDE_LINK')
        self.assertEqual(asset.relative_path, 'shared/SKILL.md')

    @unittest.skipUnless(os.name == 'nt', 'Windows handle verification')
    def test_failed_descriptor_verification_closes_before_buffered_read(self):
        import skill_asset_io

        self.write()
        seen_descriptors = []

        def path_query_fails(descriptor):
            seen_descriptors.append(descriptor)
            raise OSError('Synthetic handle path query unavailable')

        no_buffered_read = AssertionError('Unverified descriptor cannot read')
        with (
            patch.object(skill_asset_io, '_windows_descriptor_path', path_query_fails),
            patch.object(os, 'fdopen', side_effect=no_buffered_read),
        ):
            self.assertIsNone(self.read_asset())
        self.assertEqual(len(seen_descriptors), 1)
        # The descriptor must already be closed.
        with self.assertRaises(OSError):
            os.fstat(seen_descriptors[0])

    @unittest.skipUnless(os.name == 'posix', 'POSIX nonblocking FIFO fixture')
    def test_swapped_fifo_is_refused_before_read_without_hanging(self):
        # Runs in a child process with a timeout so a blocking open cannot hang the suite.
        probe = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), '--fifo-probe'],
            capture_output=True,
            text=True,
            timeout=8,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertIn('FIFO_REFUSED_BEFORE_READ', probe.stdout)

    def test_transient_parent_link_refuses_external_opened_descriptor(self):
        skill_file = self.write()
        outside = tempfile.TemporaryDirectory(prefix='transient-skill-outside-')
        self.addCleanup(outside.cleanup)
        outside_dir = Path(outside.name)
        (outside_dir / 'SKILL.md').write_bytes(b'PRIVATE_TRANSIENT_OUTSIDE_MARKER')
        parked = self.root / 'held'
        skill_dir = skill_file.parent
        real_resolve, real_stat = Path.resolve, Path.stat
        swap = {'active': False, 'swapped': False, 'stats': 0}

        def put_folder_back():
            if swap['active']:
                if os.name == 'nt':
                    os.rmdir(skill_dir)
                else:
                    skill_dir.unlink()
                parked.rename(skill_dir)
                swap['active'] = False

        self.addCleanup(put_folder_back)

        def resolve_then_swap(candidate, *args, **kwargs):
            # Right after the path resolves, the real folder is parked and a link to the
            # outside folder takes its name.
            resolved = real_resolve(candidate, *args, **kwargs)
            if candidate == skill_file and not swap['swapped']:
                skill_dir.rename(parked)
                if os.name == 'nt':
                    made = make_junction(skill_dir, outside_dir)
                    if made.returncode:
                        parked.rename(skill_dir)
                        self.fail('Could not create real transient junction fixture')
                else:
                    skill_dir.symlink_to(outside_dir, target_is_directory=True)
                swap.update(active=True, swapped=True)
            return resolved

        def stat_then_restore(candidate, *args, **kwargs):
            # On the second stat the folder comes back, so the path alone looks clean again.
            info = real_stat(candidate, *args, **kwargs)
            if candidate == skill_file and swap['active']:
                swap['stats'] += 1
                if swap['stats'] == 2:
                    put_folder_back()
            return info

        with (
            patch.object(Path, 'resolve', resolve_then_swap),
            patch.object(Path, 'stat', stat_then_restore),
        ):
            result = self.read_asset()
        self.assertTrue(swap['swapped'], 'The actual parent must change after initial resolve')
        self.assertIsNone(
            result, 'An opened external descriptor cannot become an inside skill receipt'
        )

    # Hub and lazy source together

    def test_hub_read_disabled_mid_load_does_not_count_a_use(self):
        skill_file = self.write()
        handler = self.handler()
        with self.read_mutation(skill_file, self.disable_skill):
            reply = self.use_skill(handler)
        self.assertTrue((self.root / 'skills/.disabled/reconcile/SKILL.md').is_file())
        self.assertTrue(reply.startswith('ERROR'), reply)
        self.assertNotIn('COUNT_ALL_ROWS', reply)
        self.assertEqual(skill_usage.read_usage(self.root), {})

    def test_real_hub_and_lazy_share_reader_and_exact_receipt(self):
        skill_file = self.write(body='Đối soát mọi dòng.'.encode())
        source = self.lazy()
        handler = self.handler()
        real_reader = skill_router.read_skill_asset
        with patch.object(skill_router, 'read_skill_asset', wraps=real_reader) as reader:
            lazy_result = source.resolve(self.root, self.slug)
            hub_reply = self.use_skill(handler)
        self.assertEqual(reader.call_count, 2)
        self.assertIn('Đối soát mọi dòng.', hub_reply)
        self.assertIn('Đối soát mọi dòng.', lazy_result.context_item.content)
        digest = hashlib.sha256(skill_file.read_bytes()).hexdigest()
        item = lazy_result.context_item
        self.assertEqual(item.source_ref, 'file:skills/reconcile/SKILL.md:' + digest)
        self.assertEqual(item.metadata['policy_version'], 'lazy-skill-source-v2')
        self.assertEqual(skill_usage.read_usage(self.root)[self.slug]['use_count'], 1)


def fifo_probe():
    """Child-process check: a FIFO swapped in after resolve is refused before any read."""
    with tempfile.TemporaryDirectory(prefix='skill-fifo-probe-') as name:
        root = Path(name).resolve()
        skill_file = root / 'skills/reconcile/SKILL.md'
        skill_file.parent.mkdir(parents=True)
        skill_file.write_bytes(b'AUTHORIZED_BEFORE_FIFO_SWAP')
        real_stat, real_resolve = Path.stat, Path.resolve
        progress = {'resolved': False, 'swapped': False}

        def note_resolve(path, *args, **kwargs):
            resolved = real_resolve(path, *args, **kwargs)
            if path == skill_file:
                progress['resolved'] = True
            return resolved

        def stat_then_swap_in_fifo(path, *args, **kwargs):
            info = real_stat(path, *args, **kwargs)
            if path == skill_file and progress['resolved'] and not progress['swapped']:
                skill_file.unlink()
                os.mkfifo(skill_file)
                progress['swapped'] = True
            return info

        no_buffered_read = AssertionError('FIFO cannot reach a buffered read')
        with (
            patch.object(Path, 'resolve', note_resolve),
            patch.object(Path, 'stat', stat_then_swap_in_fifo),
            patch.object(os, 'fdopen', side_effect=no_buffered_read),
        ):
            result = skill_router.read_skill_asset(root, 'reconcile')
        assert progress['swapped'] and result is None
        print('FIFO_REFUSED_BEFORE_READ')


if __name__ == '__main__':
    if sys.argv[1:] == ['--fifo-probe']:
        fifo_probe()
    else:
        unittest.main()
