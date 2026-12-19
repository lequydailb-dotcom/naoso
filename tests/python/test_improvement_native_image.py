"""Windows guards around the selected executable file, exercised on files this test owns.

Nothing here launches a CLI, a model or an account; only real NTFS handles are opened.
"""

from _paths import ROOT, SERVER  # noqa: F401

import ctypes
import hashlib
import os
from contextlib import contextmanager
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

INERT_BYTES = b'OWNED_INERT_BYTES'
WRITABLE = stat.S_IREAD | stat.S_IWRITE
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
STATUS_PENDING = 0x103
LARGEST_ALLOWED_IMAGE = 512 * 1024 * 1024
UNKNOWN_FIELDS = (
    'metadata_mutation_exclusion',
    'debug_event_origin',
    'loaded_image_identity',
    'comprehension',
)


@contextmanager
def read_only(path):
    """Flip the read-only bit, which changes file metadata, and always undo it."""
    path.chmod(stat.S_IREAD)
    try:
        yield
    finally:
        path.chmod(WRITABLE)


def _failing_win32_call(error_code, result):
    def fail(*_args):
        ctypes.set_last_error(error_code)
        return result

    return fail


class _OwnedExecutable:
    """Builds root/parent/selected.exe with known bytes; mixed into each test class."""

    def setUp(self):
        import improvement_native_image as image

        self.image = image
        workspace = tempfile.TemporaryDirectory(prefix='image-guard-')
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()
        self.path = self.root / 'parent' / 'selected.exe'
        self.path.parent.mkdir()
        self.path.write_bytes(INERT_BYTES)
        self.digest = hashlib.sha256(self.path.read_bytes()).hexdigest()

    def guard(self, digest=None):
        return self.image.ImageReadGuard(self.path, digest or self.digest)

    def refuse_raw_reads(self):
        return patch.object(
            self.image._kernel(), 'ReadFile', side_effect=AssertionError('unsafe read')
        )


@unittest.skipUnless(os.name == 'nt', 'Windows native file sharing')
class NativeImageGuardTests(_OwnedExecutable, unittest.TestCase):
    def junction(self, link, target):
        # Junctions are only ever made inside the temporary root.
        self.assertTrue(link.is_relative_to(self.root) and target.is_relative_to(self.root))
        made = subprocess.run(
            ['cmd.exe', '/c', 'mklink', '/J', str(link), str(target)],
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
            timeout=10,
        )
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertTrue(link.is_junction())

    def test_exact_bytes_are_held_until_close_then_writer_can_succeed(self):
        with self.guard() as guard:
            self.assertEqual(guard.snapshot()['sha256'], self.digest)
            self.assertEqual(guard.snapshot()['filesystem'], 'NTFS')
            with self.assertRaises(PermissionError):
                self.path.write_bytes(b'CHANGED')
        self.path.write_bytes(b'CHANGED')
        guard.close()
        with self.assertRaisesRegex(ValueError, 'closed'):
            guard.snapshot()

    def test_replacement_and_ancestor_rename_are_denied_then_released(self):
        substitute = self.root / 'replacement.exe'
        substitute.write_bytes(b'REPLACEMENT')
        moved_parent = self.root / 'renamed'
        with self.guard():
            with self.assertRaises(PermissionError):
                os.replace(substitute, self.path)
            with self.assertRaises(PermissionError):
                self.path.parent.rename(moved_parent)
        # Once released, both moves go through.
        self.path.parent.rename(moved_parent)
        os.replace(substitute, moved_parent / self.path.name)

    def test_hash_mismatch_closes_every_guard_before_returning_error(self):
        with self.assertRaisesRegex(ValueError, 'hash'):
            self.guard('0' * 64)
        # Renaming the parent and the root proves no ancestor handle was leaked.
        self.path.parent.rename(self.root / 'released')
        moved_root = self.root.with_name(self.root.name + '-released')
        self.root.rename(moved_root)
        moved_root.rename(self.root)

    def test_preexisting_file_writer_refuses_guard_without_leaking_ancestors(self):
        with self.path.open('r+b'):
            with self.assertRaises(OSError):
                self.guard()
        self.path.parent.rename(self.root / 'released')

    def test_existing_junction_ancestor_is_declined_even_for_exact_bytes(self):
        real_parent = self.root / 'real'
        self.path.parent.rename(real_parent)
        self.junction(self.path.parent, real_parent)
        try:
            with self.assertRaisesRegex(ValueError, 'reparse'):
                self.guard()
        finally:
            os.rmdir(self.path.parent)
            real_parent.rename(self.path.parent)

    def test_ancestor_guards_block_a_swap_during_later_component_acquisition(self):
        real_open = self.image._open
        parent = self.path.parent
        aside = self.root / 'held'
        swap = {'attempted': False, 'blocked': False}

        def open_then_try_swap(path):
            # When the guard reaches the parent, the root is already held open, so
            # moving the parent away must fail.
            if Path(path) == parent and not swap['attempted']:
                swap['attempted'] = True
                try:
                    parent.rename(aside)
                except PermissionError:
                    swap['blocked'] = True
                else:
                    aside.rename(parent)
            return real_open(path)

        with patch.object(self.image, '_open', side_effect=open_then_try_swap), self.guard():
            self.assertEqual(swap, {'attempted': True, 'blocked': True})
        parent.rename(aside)
        aside.rename(parent)

    def test_swap_before_first_handle_is_detected_on_actual_reparse_handle(self):
        real_open = self.image._open
        parent = self.path.parent
        aside = self.root / 'held'
        swap = {'swapped': False}

        def swap_then_open(path):
            # Before any handle exists, replace the parent with a junction to itself.
            if not swap['swapped']:
                parent.rename(aside)
                self.junction(parent, aside)
                swap['swapped'] = True
            return real_open(path)

        try:
            with (
                patch.object(self.image, '_open', side_effect=swap_then_open),
                self.assertRaisesRegex(ValueError, 'reparse'),
            ):
                self.guard()
        finally:
            if swap['swapped']:
                os.rmdir(parent)
                aside.rename(parent)

    def test_hash_reads_the_retained_handle_instead_of_reopening_a_file_path(self):
        no_path_reads = AssertionError('Path hash is not retained-handle proof')
        with patch.object(Path, 'read_bytes', side_effect=no_path_reads):
            with self.guard() as guard:
                self.assertEqual(guard.snapshot()['sha256'], self.digest)

    def test_failed_close_retains_ownership_for_a_successful_retry(self):
        guard = self.guard()
        with patch.object(self.image, '_close', side_effect=OSError('controlled_close_failure')):
            with self.assertRaisesRegex(OSError, 'controlled_close_failure'):
                guard.close()
        # Still open and still protecting the file.
        self.assertFalse(guard._closed)
        self.assertTrue(guard._handles)
        with self.assertRaises(PermissionError):
            self.path.write_bytes(b'CHANGED')
        guard.close()
        self.path.write_bytes(b'CHANGED')

    def test_partial_close_cannot_return_a_guarded_snapshot(self):
        guard = self.guard()
        real_close = self.image._close
        closed_handles = []

        def second_close_fails(handle):
            closed_handles.append(handle)
            if len(closed_handles) == 2:
                raise OSError('controlled_partial_close')
            return real_close(handle)

        try:
            with patch.object(self.image, '_close', side_effect=second_close_fails):
                with self.assertRaisesRegex(OSError, 'controlled_partial_close'):
                    guard.close()
            # The file handle is gone, so the bytes can change under a half-closed guard.
            self.path.write_bytes(b'NO_LONGER_GUARDED')
            with self.assertRaisesRegex(ValueError, 'closed|closing'):
                guard.snapshot()
        finally:
            guard.close()

    def test_closed_guard_cannot_be_reentered_as_an_owned_context(self):
        guard = self.guard()
        guard.close()
        with self.assertRaisesRegex(ValueError, 'closed'):
            with guard:
                self.fail('A closed guard cannot claim an active ownership scope')

    def test_entry_failure_releases_handles_without_requiring_an_exit_call(self):
        guard = self.guard()
        try:
            with read_only(self.path):
                with self.assertRaisesRegex(ValueError, 'identity'):
                    with guard:
                        self.fail('Drift must refuse entry')
            self.path.write_bytes(b'RELEASED')
        finally:
            guard.close()

    def test_entry_tidy_failure_retains_guard_on_exception_for_retry(self):
        guard = self.guard()
        try:
            with (
                read_only(self.path),
                patch.object(self.image, '_close', side_effect=OSError('entry_cleanup_failed')),
            ):
                with self.assertRaisesRegex(OSError, 'entry_cleanup_failed') as caught:
                    with guard:
                        self.fail('Drift must refuse entry')
            self.assertIs(caught.exception.guard, guard)
        finally:
            guard.close()

    def test_exit_tidy_failure_retains_guard_on_exception_for_retry(self):
        guard = self.guard()
        try:
            with patch.object(self.image, '_close', side_effect=OSError('exit_cleanup_failed')):
                with self.assertRaisesRegex(OSError, 'exit_cleanup_failed') as caught:
                    with guard:
                        pass
            self.assertIs(caught.exception.guard, guard)
        finally:
            guard.close()

    def test_snapshot_detects_metadata_drift_but_does_not_claim_mutation_exclusion(self):
        with self.guard() as guard:
            with read_only(self.path):
                with self.assertRaisesRegex(ValueError, 'identity'):
                    guard.snapshot()
            # Attribute changes are detected, never prevented, and the snapshot says so.
            self.assertEqual(guard.snapshot()['metadata_mutation_exclusion'], 'unknown')
            self.assertEqual(guard.snapshot()['loaded_image_identity'], 'unknown')

    def test_other_child_file_writes_still_work_during_guard(self):
        sibling = self.path.parent / 'other.bin'
        with self.guard():
            sibling.write_bytes(b'UNRELATED')
            sibling.unlink()
            self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), self.digest)

    def test_leaf_junction_or_directory_cannot_masquerade_as_executable(self):
        self.path.unlink()
        self.path.mkdir()
        with self.assertRaisesRegex(ValueError, 'kind'):
            self.guard()


@unittest.skipUnless(os.name == 'nt', 'Windows borrowed file objects')
class NativeBorrowedFileComparisonTests(_OwnedExecutable, unittest.TestCase):
    def compare(self, guard, handle):
        self.assertTrue(
            callable(getattr(guard, 'compare_file_handle', None)),
            'public borrowed-handle comparison missing',
        )
        return guard.compare_file_handle(handle)

    def borrowed(self, path=None):
        """Open a file the way a caller would and return (stream, raw OS handle)."""
        import msvcrt

        stream = open(path or self.path, 'rb', buffering=0)
        self.addCleanup(stream.close)
        return stream, msvcrt.get_osfhandle(stream.fileno())

    def foreign_file(self, content=INERT_BYTES):
        other = self.root / 'foreign.exe'
        other.write_bytes(content)
        return other

    def test_matching_real_handle_has_closed_defensive_metadata_and_preserves_cursor(self):
        stream, handle = self.borrowed()
        stream.seek(7)
        no_reopen = AssertionError('comparison must not reopen bytes')
        with self.guard() as guard:
            with patch.object(Path, 'read_bytes', side_effect=no_reopen):
                result = self.compare(guard, handle)
            self.assertEqual(
                set(result), {'matches', 'selected', 'actual', 'proof_basis'} | set(UNKNOWN_FIELDS)
            )
            self.assertIs(result['matches'], True)
            for side in (result['selected'], result['actual']):
                self.assertEqual(set(side), {'volume_serial_64', 'file_id_128', 'sha256', 'size'})
                self.assertIs(type(side['volume_serial_64']), int)
                self.assertRegex(side['file_id_128'], '^[0-9a-f]{32}$')
                self.assertEqual(side['sha256'], self.digest)
                self.assertEqual(side['size'], 17)
            self.assertEqual(
                result['proof_basis'], 'observed_borrowed_file_identity_and_reopened_sha256'
            )
            for field in UNKNOWN_FIELDS:
                self.assertEqual(result[field], 'unknown')
            # The result is the caller's copy; editing it cannot affect the next comparison.
            result['selected']['sha256'] = 'changed'
            result['actual']['file_id_128'] = 'changed'
            self.assertTrue(self.compare(guard, handle)['matches'])
        self.assertEqual(stream.tell(), 7)
        self.assertEqual(stream.read(), b'NERT_BYTES')

    def test_identical_bytes_in_foreign_file_do_not_match(self):
        _, handle = self.borrowed(self.foreign_file())
        with self.guard() as guard:
            result = self.compare(guard, handle)
        self.assertFalse(result['matches'])
        self.assertEqual(result['actual']['sha256'], self.digest)
        self.assertNotEqual(result['actual']['file_id_128'], result['selected']['file_id_128'])

    def test_different_bytes_do_not_match(self):
        _, handle = self.borrowed(self.foreign_file(b'DIFFERENT'))
        with self.guard() as guard:
            result = self.compare(guard, handle)
        self.assertFalse(result['matches'])
        self.assertEqual(result['actual']['sha256'], hashlib.sha256(b'DIFFERENT').hexdigest())
        self.assertEqual(result['actual']['size'], 9)

    def test_closed_and_partially_closed_guards_refuse_comparison(self):
        _, handle = self.borrowed()
        fully_closed = self.guard()
        fully_closed.close()
        with self.assertRaisesRegex(ValueError, 'closed'):
            self.compare(fully_closed, handle)

        half_closed = self.guard()
        try:
            with patch.object(self.image, '_close', side_effect=OSError('close failed')):
                with self.assertRaises(OSError):
                    half_closed.close()
            with self.assertRaisesRegex(ValueError, 'closed'):
                self.compare(half_closed, handle)
        finally:
            half_closed.close()

    def test_invalid_numeric_and_closed_handles_refuse_before_read(self):
        stream, stale_handle = self.borrowed()
        stream.close()
        bad_handles = (
            True,
            False,
            0,
            -1,
            None,
            '123',
            1 << 100,
            ctypes.c_void_p(-1).value,
            stale_handle,
        )
        with self.guard() as guard, self.refuse_raw_reads():
            for handle in bad_handles:
                with self.subTest(handle=handle), self.assertRaises((ValueError, OSError)):
                    self.compare(guard, handle)

    def test_pipe_and_character_handles_refuse_before_read(self):
        import msvcrt

        pipe_read, pipe_write = os.pipe()
        self.addCleanup(os.close, pipe_write)
        self.addCleanup(os.close, pipe_read)
        null_device = open('NUL', 'rb', buffering=0)
        self.addCleanup(null_device.close)
        not_disk_files = (
            msvcrt.get_osfhandle(pipe_read),
            msvcrt.get_osfhandle(null_device.fileno()),
        )
        with self.guard() as guard, self.refuse_raw_reads():
            for handle in not_disk_files:
                with self.subTest(handle=handle), self.assertRaisesRegex(ValueError, 'kind'):
                    self.compare(guard, handle)

    def test_directory_and_reparse_metadata_refuse_before_read(self):
        directory_handle = self.image._open(self.path.parent)
        self.addCleanup(self.image._close, directory_handle)
        with self.guard() as guard, self.refuse_raw_reads():
            with self.assertRaisesRegex(ValueError, 'kind'):
                self.compare(guard, directory_handle)

        _, handle = self.borrowed()
        real_info = self.image._info

        def report_reparse_point(queried):
            info = real_info(queried)
            if queried == handle:
                info.attributes |= FILE_ATTRIBUTE_REPARSE_POINT
            return info

        with (
            self.guard() as guard,
            patch.object(self.image, '_info', side_effect=report_reparse_point),
            self.refuse_raw_reads(),
        ):
            with self.assertRaisesRegex(ValueError, 'reparse|kind'):
                self.compare(guard, handle)

    def test_metadata_only_disk_handle_refuses_before_read(self):
        kernel = self.image._kernel()
        with self.guard() as guard:
            # FILE_READ_ATTRIBUTES only, so the handle cannot read content.
            handle = kernel.CreateFileW(str(self.path), 0x80, 1, None, 3, 0x02200000, None)
            self.addCleanup(self.image._close, handle)
            no_reopen = AssertionError('must refuse before reopening')
            with (
                self.refuse_raw_reads(),
                patch.object(kernel, 'ReOpenFile', side_effect=no_reopen),
            ):
                with self.assertRaisesRegex((ValueError, OSError), 'read'):
                    self.compare(guard, handle)

    def test_async_borrowed_handle_is_never_used_for_read(self):
        kernel = self.image._kernel()
        with self.guard() as guard:
            # GENERIC_READ with FILE_FLAG_OVERLAPPED: a synchronous read on it is unsafe.
            handle = kernel.CreateFileW(str(self.path), 0x80000000, 1, None, 3, 0x42200000, None)
            self.addCleanup(self.image._close, handle)
            real_read = kernel.ReadFile

            def read_except_borrowed(target, *args):
                if target == handle:
                    raise AssertionError('async borrowed read is unsafe')
                return real_read(target, *args)

            with patch.object(kernel, 'ReadFile', side_effect=read_except_borrowed):
                self.assertTrue(self.compare(guard, handle)['matches'])

    def test_empty_and_oversize_disk_files_refuse_before_read(self):
        for size in (0, LARGEST_ALLOWED_IMAGE + 1):
            sized = self.root / ('size-%d.bin' % size)
            with sized.open('wb') as stream:
                stream.truncate(size)
            _, handle = self.borrowed(sized)
            with self.guard() as guard, self.refuse_raw_reads():
                with self.subTest(size=size), self.assertRaisesRegex(ValueError, 'size'):
                    self.compare(guard, handle)

    def test_read_failure_restores_cursor_and_keeps_caller_handle(self):
        stream, handle = self.borrowed()
        stream.seek(4)
        access_denied = _failing_win32_call(5, 0)
        with (
            self.guard() as guard,
            patch.object(self.image._kernel(), 'ReadFile', side_effect=access_denied),
        ):
            with self.assertRaises(OSError):
                self.compare(guard, handle)
        self.assertEqual(stream.tell(), 4)
        self.assertEqual(stream.read(), b'D_INERT_BYTES')

    def test_private_reader_seek_failure_cannot_return_attestation_or_move_borrowed_cursor(self):
        stream, handle = self.borrowed()
        stream.seek(7)
        with self.guard() as guard:
            kernel = self.image._kernel()

            def seek_fails(target, *args):
                self.assertNotEqual(
                    target, handle, 'borrowed cursor must never be queried or changed'
                )
                ctypes.set_last_error(1)
                return 0

            with (
                patch.object(kernel, 'SetFilePointerEx', side_effect=seek_fails),
                self.refuse_raw_reads(),
            ):
                with self.assertRaises(OSError):
                    self.compare(guard, handle)
        self.assertFalse(stream.closed)
        self.assertEqual(stream.tell(), 7)

    def test_actual_metadata_drift_during_read_refuses_and_restores_cursor(self):
        other = self.foreign_file()
        stream, handle = self.borrowed(other)
        stream.seek(3)
        kernel = self.image._kernel()
        real_read = kernel.ReadFile

        def read_then_touch_borrowed(*args):
            result = real_read(*args)
            other.chmod(stat.S_IREAD)
            return result

        try:
            with (
                self.guard() as guard,
                patch.object(kernel, 'ReadFile', side_effect=read_then_touch_borrowed),
            ):
                with self.assertRaisesRegex(ValueError, 'changed'):
                    self.compare(guard, handle)
            self.assertEqual(stream.tell(), 3)
        finally:
            other.chmod(WRITABLE)

    def test_guard_metadata_drift_before_or_during_comparison_refuses(self):
        _, handle = self.borrowed(self.foreign_file())
        kernel = self.image._kernel()
        real_read = kernel.ReadFile

        def read_then_touch_selected(*args):
            result = real_read(*args)
            self.path.chmod(stat.S_IREAD)
            return result

        with self.guard() as guard:
            # Drift already present when the comparison starts.
            with read_only(self.path):
                with self.assertRaisesRegex(ValueError, 'changed'):
                    self.compare(guard, handle)
            # Drift that appears while the borrowed file is being read.
            try:
                with patch.object(kernel, 'ReadFile', side_effect=read_then_touch_selected):
                    with self.assertRaisesRegex(ValueError, 'changed'):
                        self.compare(guard, handle)
            finally:
                self.path.chmod(WRITABLE)

    def test_private_reader_failed_close_retains_retryable_guard_ownership(self):
        stream, handle = self.borrowed()
        guard = self.guard()
        close_attempts = []

        def close_fails(target):
            close_attempts.append(target)
            raise OSError('private_reader_close_failed')

        try:
            with patch.object(self.image, '_close', side_effect=close_fails):
                with self.assertRaisesRegex(OSError, 'private_reader_close_failed') as caught:
                    self.compare(guard, handle)
            self.assertIs(caught.exception.guard, guard)
            # Only the guard's private reader was closed, never the caller's handle.
            self.assertEqual(len(close_attempts), 1)
            self.assertNotEqual(close_attempts[0], handle)
            with self.assertRaisesRegex(ValueError, 'closed|closing'):
                self.compare(guard, handle)
            guard.close()
            self.assertEqual(stream.read(), b'OWNED_INERT_BYTES')
        finally:
            guard.close()

    def test_granted_access_query_failure_refuses_without_reopening(self):
        _, handle = self.borrowed()
        with (
            self.guard() as guard,
            patch.object(self.image._objects(), 'NtQueryObject', return_value=STATUS_PENDING),
            patch.object(
                self.image._kernel(), 'ReOpenFile', side_effect=AssertionError('unsafe reopen')
            ),
        ):
            with self.assertRaises(OSError):
                self.compare(guard, handle)

    def test_reopen_failure_preserves_caller_and_guard(self):
        stream, handle = self.borrowed()
        invalid_handle = _failing_win32_call(5, ctypes.c_void_p(-1).value)
        with self.guard() as guard:
            with patch.object(self.image._kernel(), 'ReOpenFile', side_effect=invalid_handle):
                with self.assertRaises(OSError):
                    self.compare(guard, handle)
            # A failed reopen leaves the guard usable.
            self.assertTrue(self.compare(guard, handle)['matches'])
        self.assertEqual(stream.read(), b'OWNED_INERT_BYTES')

    def test_file_id_and_post_read_metadata_failures_cannot_attest(self):
        stream, handle = self.borrowed()
        stream.seek(5)
        kernel = self.image._kernel()
        with self.guard() as guard:
            with patch.object(kernel, 'GetFileInformationByHandleEx', return_value=0):
                with self.assertRaises(OSError):
                    self.compare(guard, handle)

            real_read = kernel.ReadFile
            real_info = self.image._info
            progress = {'read': False}

            def note_read(*args):
                progress['read'] = True
                return real_read(*args)

            def info_fails_after_read(target):
                if target == handle and progress['read']:
                    raise OSError('post_read_metadata_failed')
                return real_info(target)

            with (
                patch.object(kernel, 'ReadFile', side_effect=note_read),
                patch.object(self.image, '_info', side_effect=info_fails_after_read),
            ):
                with self.assertRaisesRegex(OSError, 'post_read_metadata_failed'):
                    self.compare(guard, handle)
        self.assertEqual(stream.tell(), 5)


if __name__ == '__main__':
    unittest.main()
